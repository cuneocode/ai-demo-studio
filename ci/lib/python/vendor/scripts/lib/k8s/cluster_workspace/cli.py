"""Resolve workspace command inputs and invoke the shared operation owners.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from types import MappingProxyType

from scripts.lib.project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    IMMUTABLE_IMAGE,
    REGISTRY_SECRET,
    TOOLBOX_IMAGE,
    WORKSPACE_STORAGE_CLASS,
    ci_key,
    project_name,
    required_env,
    required_positive_integer,
)
from scripts.lib.smoke.smoke_contract import EVIDENCE_SCAN_TIMEOUT
from scripts.lib.toolbox.toolbox_openshift import _scan, resolve_run_identity
from scripts.lib.toolbox.toolbox_output import configure_logging
from scripts.lib.toolbox.toolbox_promotion import project_api
from scripts.lib.toolbox.toolbox_signals import recoverable_signals

from .configuration import _object, read_documents
from .contracts import RUN_ID, Operation, WorkerRole, WorkspaceConfig, WorkspaceError
from .lifecycle import WorkspaceSession, execute_workspace
from .worker import worker


def _parser() -> argparse.ArgumentParser:
    """Describe every accepted workspace command input and output mode.

    :returns: An argument parser whose help needs no credentials or live calls.
    """
    parser = argparse.ArgumentParser(
        description="Summary: Reconcile retained CI storage and qualify descriptor locking.",
        epilog="Examples:\n  Preview approved inputs without live access:\n    python3 scripts/ci/cluster_workspace.py --operation probe --workspace platforms/component/ci/workspace.yaml --runner-values platforms/component/ci/runner-values.yaml --dry-run\n  Reconcile the exact confirmed CI source:\n    python3 scripts/ci/cluster_workspace.py --operation reconcile --workspace platforms/component/ci/workspace.yaml --runner-values platforms/component/ci/runner-values.yaml --release RELEASE --namespace NAMESPACE --chart CHART --chart-repository URL --chart-version VERSION --output reports/workspace-reconcile --apply --confirm-commit SHA\nOutput modes:\n  json: plan/result on stdout; controlled diagnostics on stderr.\nUsage: cluster_workspace.py --operation reconcile|probe|worker [options]",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--operation",
        choices=tuple(item.value for item in Operation),
        help="Workspace action; defaults to a non-mutating plan.",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        help="Approved native PVC; its sibling workspace-probe.yaml supplies Jobs.",
    )
    parser.add_argument(
        "--runner-values", type=Path, help="Approved runner mount fragment."
    )
    parser.add_argument("--release", help="Existing Helm-owned project runner release.")
    parser.add_argument(
        "--namespace", help="Existing project CI namespace; must match its CI variable."
    )
    parser.add_argument(
        "--chart", help="Existing runner chart name for reconciliation."
    )
    parser.add_argument(
        "--chart-repository",
        help="Existing runner chart repository for reconciliation.",
    )
    parser.add_argument(
        "--chart-version",
        help="Existing exact runner chart version for reconciliation.",
    )
    parser.add_argument(
        "--output", type=Path, help="Owned sanitized diagnostics directory."
    )
    parser.add_argument(
        "--run-id",
        default=uuid.uuid4().hex,
        help="Unique DNS-safe invocation identity; CI passes pipeline-job.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="Total operation budget in seconds, including cleanup (default 600).",
    )
    parser.add_argument(
        "--worker-role",
        choices=tuple(item.value for item in WorkerRole),
        help="Native probe worker behavior.",
    )
    parser.add_argument(
        "--workspace-root",
        type=Path,
        help="Already mounted retained filesystem for a worker.",
    )
    parser.add_argument(
        "--deadline-epoch",
        type=float,
        help="Absolute Unix deadline supplied to a native worker.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Execute the explicitly confirmed operation.",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Read native input files only; perform no external operations.",
    )
    parser.add_argument(
        "--confirm-commit",
        help="Exact CI source SHA; workers consume the orchestrator-bound SHA.",
    )
    parser.add_argument(
        "--log-format",
        choices=("text", "json"),
        default="text",
        help="Diagnostic format (default text).",
    )
    parser.add_argument(
        "--log-level",
        choices=("debug", "info", "warning", "error"),
        default="info",
        help="Diagnostic verbosity (default info).",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        help="Optional caller-owned controlled diagnostic file.",
    )
    parser.add_argument(
        "--describe",
        action="store_true",
        help="Print the machine-readable accepted command interface and exit.",
    )
    return parser


def main(
    arguments: Sequence[str] | None = None,
    *,
    environment: Mapping[str, str] | None = None,
) -> int:
    """Resolve inputs once, plan by default and call the reusable workspace core.

    :param arguments: Explicit CLI arguments, or the process argument vector.
    :param environment: Explicit invocation environment; process environment is the boundary default.
    :returns: Zero for accepted plans/results; nonzero for rejected or failed work.
    """
    parser = _parser()
    args = parser.parse_args(arguments)
    if args.describe:
        print(
            json.dumps(
                {
                    "summary": "Reconcile retained CI storage and qualify descriptor locking",
                    "description": "Audience: HOTT team and automation. Default dry-run performs no external I/O.",
                    "examples": [
                        "--operation probe --workspace PVC --runner-values VALUES --dry-run"
                    ],
                    "options": [
                        {"flags": action.option_strings, "description": action.help}
                        for action in parser._actions
                        if action.option_strings
                    ],
                    "output_modes": ["json"],
                    "usage": parser.format_usage().strip(),
                },
                sort_keys=True,
            )
        )
        return 0
    if (
        args.operation is None
        or args.timeout <= 0
        or RUN_ID.fullmatch(args.run_id) is None
    ):
        parser.error(
            "a supported operation, positive timeout and DNS-safe run ID are required"
        )
    inputs = MappingProxyType(dict(os.environ if environment is None else environment))
    if args.apply:
        if args.operation == Operation.WORKER:
            confirmed = (
                isinstance(args.confirm_commit, str)
                and re.fullmatch(r"[0-9a-f]{40}", args.confirm_commit) is not None
            )
        else:
            confirmed = bool(args.confirm_commit) and args.confirm_commit == inputs.get(
                "CI_COMMIT_SHA"
            )
        if not confirmed:
            parser.error(
                "--apply requires the exact --confirm-commit for this execution"
            )
    try:
        if args.operation == Operation.WORKER:
            if (
                args.worker_role is None
                or args.workspace_root is None
                or args.deadline_epoch is None
            ):
                parser.error(
                    "worker requires role, workspace root and absolute deadline"
                )
            if not args.apply:
                print(
                    json.dumps(
                        {
                            "status": "planned",
                            "operation": args.operation,
                            "role": args.worker_role,
                            "run_id": args.run_id,
                        },
                        sort_keys=True,
                    )
                )
                return 0
            with recoverable_signals():
                return worker(
                    args.worker_role,
                    args.workspace_root,
                    args.run_id,
                    args.deadline_epoch,
                    pod_uid=inputs.get("PROBE_POD_UID", ""),
                    node_name=inputs.get("PROBE_NODE_NAME", ""),
                )
        if args.workspace is None or args.runner_values is None:
            parser.error(
                "reconcile and probe require approved workspace and runner-values inputs"
            )
        root = Path(__file__).resolve().parents[4]
        project = project_name(root)
        documents = read_documents(
            args.workspace,
            args.runner_values,
            args.workspace.parent / "workspace-probe.yaml",
            storage_class=required_env(
                inputs, ci_key(project, WORKSPACE_STORAGE_CLASS)
            ),
        )
        if not args.apply:
            print(
                json.dumps(
                    {
                        "status": "planned",
                        "operation": args.operation,
                        "run_id": args.run_id,
                        "claim": _object(
                            documents.workspace.get("metadata"), "workspace metadata"
                        ).get("name"),
                        "external_mutations": 0,
                    },
                    sort_keys=True,
                )
            )
            return 0
        if not args.release or not args.namespace or args.output is None:
            parser.error(
                "apply requires the existing release, namespace and output directory"
            )
        configure_logging(args.log_format, args.log_level, args.run_id, args.log_file)
        scan_timeout = required_positive_integer(
            inputs, ci_key(project, EVIDENCE_SCAN_TIMEOUT)
        )
        if args.namespace != required_env(inputs, ci_key(project, CI_NAMESPACE)):
            raise WorkspaceError("namespace differs from the project CI variable")
        kubeconfig = Path(required_env(inputs, ci_key(project, BOOTSTRAP_KUBECONFIG)))
        image = required_env(inputs, TOOLBOX_IMAGE)
        if IMMUTABLE_IMAGE.fullmatch(image) is None:
            raise WorkspaceError(
                "an immutable already-verified candidate image is required"
            )
        started = time.time()
        identity, pod_uid = resolve_run_identity(
            root, inputs, project, kubeconfig, args.namespace, image
        )
        job_id = required_env(inputs, "CI_JOB_ID")
        if args.run_id != required_env(inputs, "CI_PIPELINE_ID") + "-" + job_id:
            raise WorkspaceError(
                "workspace run ID must match its exact pipeline and job"
            )
        secrets = tuple(
            value
            for key, value in inputs.items()
            if key in ("CI_JOB_TOKEN", "GITLAB_TOKEN") and value
        )
        auth_file = inputs.get("STATE_WRITE_AUTH_FILE")
        if auth_file:
            secrets += (Path(auth_file).read_text(encoding="utf-8").strip(),)
        config = WorkspaceConfig(
            root=root,
            kubeconfig=kubeconfig,
            namespace=args.namespace,
            release=args.release,
            image=image,
            registry_secret=required_env(inputs, ci_key(project, REGISTRY_SECRET)),
            project_path=required_env(inputs, "CI_PROJECT_PATH"),
            ref=inputs.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME")
            or required_env(inputs, "CI_COMMIT_REF_NAME"),
            pod_name=inputs.get("POD_NAME")
            or inputs.get("HOSTNAME")
            or socket.gethostname(),
            pod_uid=pod_uid,
            runner_id=identity.runner_id,
            run_id=args.run_id,
            output=args.output,
            deadline_epoch=started + args.timeout,
            chart=args.chart or "",
            chart_repository=args.chart_repository or "",
            chart_version=args.chart_version or "",
            secrets=secrets,
        )
        session = WorkspaceSession(config, documents, identity, project_api(inputs))
        record = execute_workspace(
            session, args.operation, scanner=partial(_scan, timeout=scan_timeout)
        )
        print(
            json.dumps(
                {
                    "status": record["status"],
                    "operation": args.operation,
                    "reused": session.reused,
                    "remaining_resources": record["remaining_resources"],
                },
                sort_keys=True,
            )
        )
        return 0 if record["status"] == "passed" else 1
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        detail = (
            str(error) if isinstance(error, WorkspaceError) else type(error).__name__
        )
        print(
            "BLOCKER: workspace operation failed: "
            + detail
            + "; SAFE_NEXT_STEP: inspect the exact job's sanitized workspace evidence",
            file=sys.stderr,
        )
        return 78
