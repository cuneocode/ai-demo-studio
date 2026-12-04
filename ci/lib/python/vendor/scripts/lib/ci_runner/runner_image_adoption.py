"""Consume verified image mappings through the existing runner Helm release.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from enum import Enum
from pathlib import Path
from typing import Literal, TypedDict

from scripts.lib.http_api import decode_json
from scripts.lib.image_mirror import (
    ImageMapping,
    registry_authentication,
    registry_secret_identity,
)
from scripts.lib.project_config import KUBERNETES_HOST
from scripts.lib.registry_account import verify_registry_accounts
from scripts.lib.toolbox.toolbox_output import NativeRunner
from scripts.lib.toolbox.toolbox_process import run_command
from scripts.lib.toolbox.toolbox_promotion import project_api

from .runner_image_controller import validate_registry_secret_proof
from .runner_image_values import runner_values


class RunnerDrainStatus(Enum):
    """Describe what the complete running-job collection proves about one runner."""

    IDLE = "idle"
    BUSY = "busy"
    UNKNOWN = "unknown"


class RunnerAdoptionResult(TypedDict):
    """Evidence published after the paused runner has adopted the selected images."""

    status: Literal["passed"]
    changed: bool
    release: str
    chart: str
    previous_revision: str
    manager_image: str
    helper_image: str
    deployment_uid: str
    manager_pod_uids: list[str]
    duration_seconds: float
    runner_remains_paused: Literal[True]
    atomic_upgrade_flag: str
    unregister_runners: bool | None
    registry_secret_proof: Mapping[str, object]


def runner_drain_status(
    active_jobs: Sequence[Mapping[str, object]], runner_id: int
) -> RunnerDrainStatus:
    """Identify whether the selected runner still owns a running job.

    :param active_jobs: Complete running-job collection for the project.
    :param runner_id: Native ID of the paused runner under inspection.
    :returns: Busy for a match, unknown for incomplete ownership, or idle when all jobs are accounted for.
    """
    status = RunnerDrainStatus.IDLE
    for job in active_jobs:
        runner = job.get("runner")
        identity = runner.get("id") if isinstance(runner, Mapping) else None
        if type(identity) is not int or identity < 1:
            status = RunnerDrainStatus.UNKNOWN
        elif identity == runner_id:
            return RunnerDrainStatus.BUSY
    return status


def atomic_upgrade_flags(help_text: str) -> tuple[str, str]:
    """Select atomic rollback and readiness flags advertised by installed Helm.

    :param help_text: Native installed client's upgrade help, without network access.
    :returns: Supported atomic rollback flag and readiness wait argument.
    :raises ValueError: Installed client exposes no atomic upgrade capability.
    """
    if "--atomic" in help_text:
        atomic = "--atomic"
    elif "--rollback-on-failure" in help_text:
        atomic = "--rollback-on-failure"
    else:
        raise ValueError("installed Helm does not advertise atomic upgrade rollback")
    return atomic, "--wait=legacy" if "legacy" in help_text else "--wait"


def adopt_runner_images(
    mappings: Sequence[ImageMapping],
    *,
    release: str,
    namespace: str,
    runner_id: int,
    chart: str,
    chart_repository: str,
    chart_version: str,
    registry_secret: str,
    account: str,
    environment: Mapping[str, str],
    timeout: int,
    kubeconfig: Path | None = None,
    execute: NativeRunner = run_command,
    render_before_upgrade: bool = True,
    collection: Callable[[str], Sequence[Mapping[str, object]]] | None = None,
    registry_proof: Mapping[str, object] | None = None,
    expected_password: str | None = None,
) -> RunnerAdoptionResult:
    """Reconcile one paused, drained runner without changing other Helm settings.

    :param mappings: Independently verified complete immutable image mappings.
    :param release: Existing project-owned Helm release.
    :param namespace: Existing namespace owning that release and pull Secret.
    :param runner_id: Existing GitLab project runner, already paused and drained.
    :param chart: Existing Helm chart name.
    :param chart_repository: Caller-selected repository for that same chart.
    :param chart_version: Exact already-installed chart version.
    :param registry_secret: Existing Harbor registry Secret.
    :param account: Configured account that the actual adoption Secret must prove.
    :param environment: Existing project API inputs and File credential.
    :param timeout: Shared remaining operation deadline in seconds.
    :param kubeconfig: Explicit credential, or native service account when omitted.
    :param execute: Shared bounded native executor.
    :param render_before_upgrade: Render natively, or consume prior native render evidence.
    :param collection: Existing project-bound collection reader; default uses native API inputs.
    :param registry_proof: Native actual-Secret evidence for controller-only dispatch.
    :param expected_password: Existing CI password for native actual-Secret verification.
    :returns: Sanitized release and running manager identity evidence.
    :raises ValueError: Quiescence, ownership, unchanged settings or read-back fails.
    :raises RuntimeError: Native Helm or Kubernetes operation fails.
    """
    started = time.monotonic()
    deadline = started + timeout
    if registry_proof is None:
        if not os.environ.get(KUBERNETES_HOST):
            raise ValueError(
                "controller adoption requires native selected-Secret proof"
            )
        identity = {}
        with registry_authentication(
            kubeconfig, namespace, registry_secret, execute=execute, identity=identity
        ) as authentication:
            accounts = verify_registry_accounts(
                authentication,
                tuple(item.destination for item in mappings),
                account,
                timeout=int(deadline - time.monotonic()),
                expected_password=expected_password,
            )
        registry_proof = {
            "identity": identity,
            "account_preflight": accounts,
            "expected_password_checked": expected_password is not None,
        }
    proven_identity = validate_registry_secret_proof(
        registry_proof, mappings, account, namespace, registry_secret
    )
    if (
        registry_secret_identity(
            kubeconfig, namespace, registry_secret, execute=execute
        )
        != proven_identity
    ):
        raise ValueError("adoption registry Secret differs from its native proof")
    read_collection = (
        project_api(environment).collection if collection is None else collection
    )
    records = [
        item for item in read_collection("/runners") if item.get("id") == runner_id
    ]
    if len(records) != 1 or records[0].get("paused") is not True:
        raise ValueError(
            "pause the selected runner and drain its jobs before image adoption"
        )
    active = read_collection("/jobs?scope[]=running")
    drain = runner_drain_status(active, runner_id)
    if drain is RunnerDrainStatus.UNKNOWN:
        raise ValueError(
            "cannot verify runner drain: a running job has no verified runner ID"
        )
    if drain is RunnerDrainStatus.BUSY:
        raise ValueError("selected runner still has active jobs; wait for quiescence")
    native = (
        "oc",
        *(("--kubeconfig", str(kubeconfig)) if kubeconfig else ()),
        "-n",
        namespace,
    )

    def remaining() -> int:
        """Spend the original adoption deadline without resetting stage budgets."""
        seconds = int(deadline - time.monotonic())
        if seconds < 1:
            raise ValueError("runner image adoption deadline expired")
        return seconds

    with tempfile.TemporaryDirectory(prefix="runner-image-adoption-") as directory:
        helm = (
            "env",
            "HELM_CACHE_HOME=" + directory,
            "HELM_REPOSITORY_CACHE=" + directory,
            "HELM_REPOSITORY_CONFIG=" + directory + "/repositories.yaml",
            "helm",
            *(("--kubeconfig", str(kubeconfig)) if kubeconfig else ()),
            "--namespace",
            namespace,
        )

        def command(arguments: Sequence[str]) -> str:
            """Execute a native command without publishing private Helm values."""
            return execute(arguments, timeout=remaining()).stdout

        help_text = command((*helm, "upgrade", "--help"))
        atomic, wait = atomic_upgrade_flags(help_text)

        releases = decode_json(
            command(
                (
                    *helm,
                    "list",
                    "--filter",
                    "^" + re.escape(release) + "$",
                    "-o",
                    "json",
                )
            ).encode()
        )
        if not isinstance(releases, list) or len(releases) != 1:
            raise ValueError("one existing runner release is required")
        before = releases[0]
        if (
            before.get("status") != "deployed"
            or before.get("chart") != chart + "-" + chart_version
        ):
            raise ValueError("runner chart identity differs from the installed release")
        current = decode_json(
            command((*native, "get", "deployments", "-o", "json")).encode()
        )
        existing = [
            item
            for item in current["items"]
            if item.get("metadata", {})
            .get("annotations", {})
            .get("meta.helm.sh/release-name")
            == release
        ]
        if (
            len(existing) != 1
            or existing[0]["metadata"]
            .get("annotations", {})
            .get("meta.helm.sh/release-namespace")
            != namespace
        ):
            raise ValueError("the existing Helm release must own one runner Deployment")
        deployment_name = existing[0]["metadata"]["name"]
        deployment_uid = existing[0]["metadata"]["uid"]
        values = decode_json(
            command((*helm, "get", "values", release, "--all", "-o", "json")).encode()
        )
        merged, manager, helper = runner_values(
            values,
            mappings,
            registry_secret,
        )
        path = Path(directory) / "values.json"
        path.touch(mode=0o600, exist_ok=False)
        path.write_text(json.dumps(merged))
        if render_before_upgrade:
            import yaml

            rendered = tuple(
                yaml.safe_load_all(
                    command(
                        (
                            *helm,
                            "template",
                            release,
                            chart,
                            "--repo",
                            chart_repository,
                            "--version",
                            chart_version,
                            "--is-upgrade",
                            "--values",
                            str(path),
                        )
                    )
                )
            )
            deployments = [
                item
                for item in rendered
                if isinstance(item, dict) and item.get("kind") == "Deployment"
            ]
            if len(deployments) != 1 or not any(
                container.get("image") == manager
                for container in deployments[0]["spec"]["template"]["spec"][
                    "containers"
                ]
            ):
                raise ValueError("rendered runner manager image differs")
        changed = merged != values
        upgrade_attempted = False
        try:
            if changed:
                if (
                    registry_secret_identity(
                        kubeconfig, namespace, registry_secret, execute=execute
                    )
                    != proven_identity
                ):
                    raise ValueError(
                        "adoption registry Secret changed before Helm dispatch"
                    )
                upgrade_attempted = True
                command(
                    (
                        *helm,
                        "upgrade",
                        release,
                        chart,
                        "--repo",
                        chart_repository,
                        "--version",
                        chart_version,
                        "--reuse-values",
                        "--values",
                        str(path),
                        atomic,
                        wait,
                        "--timeout",
                        str(remaining()) + "s",
                    )
                )
                observed = decode_json(
                    command(
                        (*helm, "get", "values", release, "--all", "-o", "json")
                    ).encode()
                )
                if observed != merged:
                    raise ValueError(
                        "runner image adoption changed unrelated Helm values"
                    )
            observed = decode_json(
                command(
                    (
                        *native,
                        "get",
                        "deployment",
                        deployment_name,
                        "-o",
                        "json",
                    )
                ).encode()
            )
            metadata = observed["metadata"]
            if metadata.get("uid") != deployment_uid:
                raise ValueError(
                    "runner Deployment identity changed during image adoption"
                )
            if (
                metadata.get("annotations", {}).get("meta.helm.sh/release-name")
                != release
            ):
                raise ValueError("runner Deployment Helm ownership differs")
            pod_spec = observed["spec"]["template"]["spec"]
            if not any(
                item.get("image") == manager for item in pod_spec["containers"]
            ) or {"name": registry_secret} not in pod_spec.get("imagePullSecrets", []):
                raise ValueError(
                    "runner Deployment did not adopt the verified manager and pull Secret"
                )
            selector = ",".join(
                key + "=" + value
                for key, value in observed["spec"]["selector"]["matchLabels"].items()
            )
            pods = decode_json(
                command((*native, "get", "pods", "-l", selector, "-o", "json")).encode()
            )["items"]
            manager_pods = [
                pod for pod in pods if not pod["metadata"].get("deletionTimestamp")
            ]
            if not manager_pods or any(
                not any(
                    container.get("image") == manager
                    for container in pod.get("spec", {}).get("containers", [])
                )
                or not any(
                    status.get("ready") is True
                    and status.get("imageID", "").endswith(manager.rsplit("@", 1)[1])
                    for status in pod.get("status", {}).get("containerStatuses", [])
                )
                for pod in manager_pods
            ):
                raise ValueError(
                    "running manager Pod imageID does not match the verified digest"
                )
            if (
                registry_secret_identity(
                    kubeconfig, namespace, registry_secret, execute=execute
                )
                != proven_identity
            ):
                raise ValueError("adoption registry Secret changed during rollout")
            return {
                "status": "passed",
                "changed": changed,
                "release": release,
                "chart": before["chart"],
                "previous_revision": before["revision"],
                "manager_image": manager,
                "helper_image": helper,
                "deployment_uid": metadata["uid"],
                "manager_pod_uids": [pod["metadata"]["uid"] for pod in manager_pods],
                "duration_seconds": time.monotonic() - started,
                "runner_remains_paused": True,
                "atomic_upgrade_flag": atomic,
                "unregister_runners": values.get("unregisterRunners"),
                "registry_secret_proof": registry_proof,
            }
        except (OSError, RuntimeError, ValueError, TypeError, KeyError):
            if upgrade_attempted:
                execute(
                    (
                        *helm,
                        "rollback",
                        release,
                        str(before["revision"]),
                        wait,
                        "--timeout=120s",
                    ),
                    timeout=150,
                )
                restored = decode_json(
                    execute(
                        (*helm, "get", "values", release, "--all", "-o", "json"),
                        timeout=30,
                    ).stdout.encode()
                )
                if restored != values:
                    raise ValueError(
                        "runner image rollback read-back differs"
                    ) from None
            raise
