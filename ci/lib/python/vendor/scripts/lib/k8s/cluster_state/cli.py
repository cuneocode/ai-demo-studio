"""Adapt explicit CI inputs to original-state checkpoint, verification and smoke.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from scripts.lib.gitlab_api import decode_json
from scripts.lib.native_job import registered_timeout
from scripts.lib.project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    IMMUTABLE_IMAGE,
    REGISTRY_SECRET,
    STATE_REF_VARIABLE,
    TOOLBOX_IMAGE,
    OperationLimits,
    ci_key,
    positive_integer,
    project_name,
    required_env,
    required_positive_integer,
)
from scripts.lib.toolbox.toolbox_openshift import resolve_run_identity
from scripts.lib.toolbox.toolbox_output import configure_logging
from scripts.lib.toolbox.toolbox_process import run_command
from scripts.lib.toolbox.toolbox_signals import recoverable_signals

from .contracts import (
    STATE_JOB,
    OperationAllocation,
    OperationBudget,
    StateError,
    StateManifest,
)
from .lifecycle import (
    PhaseAccounting,
    StateQualification,
    StateRun,
    checkpoint_operation_budget,
    qualify_state,
    restore_operation_budget,
    state_repository,
    synthetic_worker,
)
from .workspace import (
    _directory,
    capture_manifest,
    operation_lock,
    restored_readback_proofs,
    verify_workspace,
)

if TYPE_CHECKING:
    from .backend import StateRepository


def _parser() -> argparse.ArgumentParser:
    """Describe every supported action, input and machine-readable output mode."""
    parser = argparse.ArgumentParser(
        description="Summary: Checkpoint and verify the complete original installer directory.",
        epilog="Examples:\n  Preview qualification without access:\n    cluster_state.py --operation qualify --dry-run\n  Qualify recovery for the exact CI candidate:\n    cluster_state.py --operation qualify --state-project-id PROJECT --workspace PVC --namespace NAMESPACE --output reports/cluster-state --run-id PIPELINE-JOB --apply --confirm-commit SHA\nOutput modes:\n  json: sanitized plan, manifest or observation on stdout.\nUsage: cluster_state.py --operation checkpoint|verify|qualify|worker [options]",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--operation",
        choices=("checkpoint", "verify", "qualify", "worker"),
        default="verify",
        help="Required state behavior; defaults to a read-only plan.",
    )
    parser.add_argument(
        "--state-project-id",
        type=int,
        help="Explicit existing state project from the accepted binding.",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        help="Existing approved PVC document; sibling runner/probe definitions are reused.",
    )
    parser.add_argument(
        "--namespace", help="Existing namespace supplied by the project CI variable."
    )
    parser.add_argument(
        "--workspace-root",
        type=Path,
        help="Actual retained mount, for selected original-directory operations.",
    )
    parser.add_argument(
        "--directory",
        help="Original installer directory relative to the retained mount.",
    )
    parser.add_argument(
        "--operation-result",
        choices=("prepared", "creating", "created", "failed"),
        default="created",
        help="Observed lifecycle result to checkpoint (default created).",
    )
    parser.add_argument(
        "--output", type=Path, help="Sanitized state qualification evidence directory."
    )
    parser.add_argument(
        "--run-id", help="Existing pipeline-job identity, fixed throughout retries."
    )
    parser.add_argument(
        "--timeout",
        type=lambda value: positive_integer(value, "--timeout"),
        help="Operation cap within the configured lifecycle API budget.",
    )
    parser.add_argument(
        "--deadline-epoch",
        type=float,
        help="Original lifecycle deadline, also passed to synthetic qualification workers.",
    )
    parser.add_argument(
        "--worker-role",
        choices=("writer", "reader"),
        help="Internal synthetic qualification worker; writer exits137 after checkpoint.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print a non-mutating plan without credentials or API access.",
    )
    parser.add_argument(
        "--apply", action="store_true", help="Execute the selected approved operation."
    )
    parser.add_argument(
        "--confirm-commit", help="Exact current source SHA required for execution."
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
        help="Diagnostic level (default info).",
    )
    parser.add_argument(
        "--log-file", type=Path, help="Optional sanitized diagnostic file."
    )
    parser.add_argument(
        "--help-json",
        action="store_true",
        help="Print supported options and output modes without dependencies.",
    )
    return parser


def _newer_generation(repository: StateRepository, fqdn: str, generation: int) -> bool:
    """Report whether the state repository holds a generation newer than generation.

    :param repository: State backend of the original.
    :param fqdn: Original cluster FQDN.
    :param generation: Generation verified before the health read.
    :returns: True when a later checkpoint already records the current proofs.
    """
    latest = repository.read(fqdn)
    return latest is not None and latest.manifest.generation > generation


def main(
    arguments: Sequence[str] | None = None,
    *,
    environment: Mapping[str, str] | None = None,
    execute: Callable = run_command,
    observe_health: Callable[[StateManifest, float], None] | None = None,
) -> int:
    """Resolve explicit inputs once and call the shared state owners.

    :param arguments: Command arguments; absent reads process arguments.
    :param environment: Supplied CI inputs; absent uses the process environment.
    :param execute: Existing bounded native runtime, injectable for fixture integration.
    :param observe_health: Verify the live target under the original lock and deadline,
        then checkpoint the resulting workspace with this job's existing budget.
    :returns: Zero for a complete plan/operation; nonzero for invalid or failed work.
    """
    parser = _parser()
    args = parser.parse_args(arguments)
    inputs = os.environ if environment is None else environment
    if args.help_json:
        print(
            json.dumps(
                {
                    "summary": "Checkpoint and verify original installer state",
                    "options": [
                        flag
                        for action in parser._actions
                        for flag in action.option_strings
                    ],
                    "output_modes": ["json"],
                    "usage": parser.format_usage().strip(),
                }
            )
        )
        return 0
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run are mutually exclusive")
    if not args.apply:
        print(
            json.dumps(
                {
                    "status": "planned",
                    "operation": args.operation,
                    "external_mutations": 0,
                }
            )
        )
        return 0
    step = "resolve state inputs"
    try:
        configure_logging(
            args.log_format, args.log_level, args.run_id or "", args.log_file
        )
        if args.operation == "worker":
            payload = decode_json(sys.stdin.buffer.read(1024 * 1024 + 1))
            if (
                not isinstance(payload, dict)
                or args.workspace_root is None
                or not args.worker_role
            ):
                raise StateError("state worker inputs are incomplete")
            if (
                args.confirm_commit != payload["identity"]["sourceCommit"]
                or args.run_id != payload["runID"]
                or args.deadline_epoch != payload["deadlineEpoch"]
            ):
                raise StateError("state worker source or run identity differs")

            def crash(manifest: object) -> None:
                """Print sanitized checkpoint bytes before deliberately losing the worker.

                :param manifest: Verified synthetic checkpoint whose lock remains held.
                """
                sys.stdout.write(manifest.content.decode("utf-8"))
                sys.stdout.flush()
                os._exit(137)

            manifest = synthetic_worker(
                args.worker_role,
                args.workspace_root,
                payload,
                checkpoint_exit=crash if args.worker_role == "writer" else None,
            )
            sys.stdout.write(manifest.content.decode("utf-8"))
            sys.stdout.flush()
            if args.worker_role == "writer":
                raise StateError("synthetic writer crash adapter unexpectedly returned")
            return 0
        root = Path(__file__).resolve().parents[4]
        project = project_name(root)
        limits = OperationLimits.from_environment(inputs, project)
        api_timeout = required_positive_integer(
            inputs, ci_key(project, "LIFECYCLE_API_TIMEOUT_SECONDS")
        )
        args.timeout = api_timeout if args.timeout is None else args.timeout
        if args.timeout <= 60 or args.timeout > api_timeout:
            raise StateError(
                "timeout must leave cleanup time within the configured lifecycle API budget"
            )
        commit = required_env(inputs, "CI_COMMIT_SHA")
        current_run_id = (
            required_env(inputs, "CI_PIPELINE_ID")
            + "-"
            + required_env(inputs, "CI_JOB_ID")
        )
        if (
            args.confirm_commit != commit
            or not args.run_id
            or (args.operation == "qualify" and args.run_id != current_run_id)
        ):
            raise StateError(
                "state execution requires its exact source and run confirmation"
            )
        run_id = args.run_id
        if (
            args.workspace is None
            or args.output is None
            or not args.namespace
            or not args.state_project_id
            or args.state_project_id <= 0
        ):
            raise StateError("state execution inputs are incomplete")
        if args.namespace != required_env(inputs, ci_key(project, CI_NAMESPACE)):
            raise StateError("state namespace differs from its project CI input")
        kubeconfig = Path(required_env(inputs, ci_key(project, BOOTSTRAP_KUBECONFIG)))
        image = required_env(inputs, TOOLBOX_IMAGE)
        if IMMUTABLE_IMAGE.fullmatch(image) is None:
            raise StateError("state execution requires its verified immutable toolbox")
        token = Path(required_env(inputs, "STATE_WRITE_AUTH_FILE")).read_text().strip()
        started = time.monotonic()
        budget = None
        if args.operation == "qualify":
            native_deadline = started + args.timeout - 60
            deadline_epoch = time.time() + args.timeout - 60
        else:
            if (
                args.deadline_epoch is None
                or not math.isfinite(args.deadline_epoch)
                or not args.deadline_epoch.is_integer()
            ):
                raise StateError("original operation deadline must be an integer epoch")
            deadline_epoch = int(args.deadline_epoch)
            budget = OperationBudget(deadline_epoch, limits=limits)
            budget.start()
            native_deadline = min(
                budget.deadline,
                started
                + min(args.timeout, budget.remaining(OperationAllocation.COMBINED)),
            )
        config = StateRun(
            root,
            args.workspace,
            args.namespace,
            kubeconfig,
            args.output,
            run_id,
            image,
            required_env(inputs, ci_key(project, REGISTRY_SECRET)),
            inputs.get("POD_NAME") or inputs.get("HOSTNAME") or "",
            args.state_project_id,
            required_env(inputs, STATE_REF_VARIABLE),
            required_env(inputs, "CI_API_V4_URL"),
            token,
            native_deadline,
            deadline_epoch,
            inputs,
            limits=limits,
        )
        with recoverable_signals():
            if args.operation == "qualify":
                registered_timeout(root, inputs, STATE_JOB, deadline=config.deadline)
                observations = qualify_state(config, execute)
                print(json.dumps(observations, sort_keys=True))
                return 0
            if args.workspace_root is None or not args.directory:
                raise StateError("original retained mount and directory are required")
            directory = _directory(args.workspace_root, args.directory)
            repository = state_repository(config)
            with operation_lock(directory), contextlib.ExitStack() as readback:
                retained = decode_json(
                    (directory / "selected-infrastructure.json").read_bytes()
                )
                fqdn = retained["clusterFQDN"]
                previous = repository.read(fqdn)
                if args.operation == "verify" and previous is None:
                    raise StateError("original state generation is missing")
                if previous is not None and (
                    args.operation == "verify"
                    or previous.manifest.document["run"]["runID"] == run_id
                ):
                    step = "restore the previous writer's remaining budget"
                    budget = restore_operation_budget(
                        previous,
                        inputs,
                        run_id=run_id,
                        deadline_epoch=deadline_epoch,
                        started=started,
                        deadline=config.deadline,
                        limits=limits,
                    )
                else:
                    budget.combined_used += time.monotonic() - started
                phase = PhaseAccounting(budget, time.monotonic(), budget.combined_used)
                native_deadline = min(
                    config.deadline,
                    budget.deadline,
                    time.monotonic() + budget.remaining(OperationAllocation.COMBINED),
                )
                repository.deadline = native_deadline
                config = replace(config, deadline=native_deadline)
                identity, _uid = resolve_run_identity(
                    root,
                    inputs,
                    project,
                    kubeconfig,
                    args.namespace,
                    image,
                    deadline=native_deadline,
                )
                run = {
                    "runID": run_id,
                    "pipelineID": identity.pipeline_id,
                    "jobID": required_env(inputs, "CI_JOB_ID"),
                    "standardsRevision": identity.standards_revision,
                    "runnerDigest": identity.runner_digest,
                }
                phase.refresh()
                if args.operation == "verify":
                    step = "checkpoint the current verifier's budget"
                    previous = checkpoint_operation_budget(
                        repository, previous, budget, run, source_commit=commit
                    )
                step = "read the original storage identity"
                session = StateQualification(config, execute)
                storage = session.observe_storage()
                if args.operation == "verify":
                    step = "verify retained files against the original manifest"
                    verify_workspace(args.workspace_root, previous.manifest, storage)
                    phase.refresh()
                    budget.remaining(OperationAllocation.COMBINED)
                    if observe_health is None:
                        print(previous.manifest.content.decode("utf-8"), end="")
                        return 0
                    # A failed health read or checkpoint leaves the proofs as
                    # checkpointed, so delete and a later readback verify them.
                    readback.enter_context(
                        restored_readback_proofs(
                            directory,
                            recorded=partial(
                                _newer_generation,
                                repository,
                                fqdn,
                                previous.manifest.generation,
                            ),
                        )
                    )
                    step = "verify the live cluster using its stored access"
                    observe_health(previous.manifest, native_deadline)
                    step = "verify storage after the health read"
                    if session.observe_storage() != storage:
                        raise StateError(
                            "original storage changed during health verification"
                        )
                step = "checkpoint and read back the original workspace"
                phase.refresh()
                budget.remaining(OperationAllocation.COMBINED)
                operation = budget.checkpoint(
                    commit, active_allocation=OperationAllocation.COMBINED
                )
                operation_result = args.operation_result
                # Preserve the same generation for a byte-identical repeated request.
                if previous is not None:
                    before = previous.manifest.document
                    repeated = capture_manifest(
                        args.workspace_root,
                        args.directory,
                        retained,
                        storage,
                        run,
                        generation=previous.manifest.generation,
                        previous_generation=before["previousGeneration"],
                        previous_commit=before["previousCommit"],
                        dependencies=before["dependencies"],
                        operation_result=operation_result,
                        operation=operation,
                        schema=repository.schema,
                        spec_schema=repository.spec_schema,
                    )
                    if repeated == previous.manifest:
                        receipt = repository.checkpoint(repeated, previous)
                        print(receipt.snapshot.manifest.content.decode("utf-8"), end="")
                        return 0
                manifest = capture_manifest(
                    args.workspace_root,
                    args.directory,
                    retained,
                    storage,
                    run,
                    generation=1
                    if previous is None
                    else previous.manifest.generation + 1,
                    previous_generation=0
                    if previous is None
                    else previous.manifest.generation,
                    previous_commit=None if previous is None else previous.commit,
                    dependencies=()
                    if previous is None
                    else previous.manifest.document["dependencies"],
                    operation_result=operation_result,
                    operation=operation,
                    schema=repository.schema,
                    spec_schema=repository.spec_schema,
                )
                receipt = repository.checkpoint(manifest, previous)
                observed = repository.read(fqdn)
                if observed != receipt.snapshot:
                    raise StateError(
                        "operation checkpoint independent read-back differs"
                    )
                phase.refresh()
                budget.remaining(OperationAllocation.COMBINED)
                print(receipt.snapshot.manifest.content.decode("utf-8"), end="")
                return 0
    except (
        StateError,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        StopIteration,
    ) as error:
        print(
            "BLOCKER: state operation failed: "
            + type(error).__name__
            # StateError messages are fixed refusal texts; other errors print their type only.
            + (": " + str(error) if isinstance(error, StateError) else "")
            + " during step: "
            + step
            + ". Safe next step: retain original state and inspect the sanitized run evidence.",
            file=sys.stderr,
        )
        return 1
