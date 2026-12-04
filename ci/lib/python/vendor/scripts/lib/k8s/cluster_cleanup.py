"""Supervise a confirmed create independently of its native installer job.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Final, NotRequired, TypedDict
from urllib.parse import quote

import yaml
from jsonschema import Draft202012Validator, FormatChecker

from scripts.lib.bookkeeper import BookEntry, K8sDeployerBookKeeper, Operation, Result
from scripts.lib.deployment_spec import load_schema
from scripts.lib.dhcp.dhcp_cleanup import LeaseCapture
from scripts.lib.dns.dns_pipeline import (
    JOB_STARTED_AT_FIELD,
    NON_RETRIED_JOBS_QUERY,
    DnsInputField,
    DnsRequest,
    PipelineStatus,
    PipelineTarget,
    _dns_targets,
    _expected_variables_match,
    _identity_matches,
    dns_record_bridge_name,
    native_request_variables,
)
from scripts.lib.gitlab_api import (
    GitLabApiError,
    GitLabProjectApi,
    decode_json,
    protected_branch_commit,
    verify_native_job,
)
from scripts.lib.ipam.models import AllocationReceipt, PoolConfig
from scripts.lib.ipam.resolution import accepted_allocation_receipt
from scripts.lib.k8s.cluster_cli import preview
from scripts.lib.k8s.cluster_dispatch import (
    DELETION_RECEIPT,
    LIFECYCLE_JOB,
    LIFECYCLE_RESULT,
    DispatchTarget,
    PipelineVariable,
    RequestBinding,
    RequestDocument,
    VariableType,
    _source_revision,
    _validated_document,
    submit_request,
)
from scripts.lib.k8s.cluster_state.backend import StateRepository
from scripts.lib.k8s.cluster_state.contracts import (
    NOOP,
    OWNER,
    STATE_FAILURES,
    InventoryKind,
    StateConflict,
    StateError,
    StateSnapshot,
    StorageIdentity,
)
from scripts.lib.k8s.cluster_state.credentials import attempt_access_directory
from scripts.lib.k8s.cluster_state.lifecycle import (
    StateQualification,
    project_state_repository,
)
from scripts.lib.k8s.cluster_state.workspace import (
    INSTALLER_METADATA_FILE,
    RETAINED_IDENTITY_FILE,
    InventoryDiffers,
    appended_inventory_refusal,
    installer_metadata_identity,
    inventory_differences,
    inventory_differs_text,
    inventory_directory,
    operation_lock,
    retained_directory,
    verify_workspace,
)
from scripts.lib.k8s.cluster_workspace import WorkspaceSession, render_probe
from scripts.lib.k8s.kubernetes_jobs import (
    CLEANUP_RESERVE_SECONDS,
    OWNER_LABEL,
    RUN_LABEL,
    OwnedJob,
    OwnedJobs,
)
from scripts.lib.ocp.installer_observation import (
    COLLECTOR_PHASES,
    COLLECTOR_SMOKE_DIRECTORY,
    COUNTED_INSTALLER_WARNINGS,
    CREATE_CLUSTER_ARGUMENTS,
    MAX_EVIDENCE_BYTES,
    OPERATION_RECEIPT,
    REPEAT_REQUEST,
    InstallerEvidenceContext,
    ProcessReceiptField,
    _artifact_records,
    _time,
    validate_operation_receipt,
)
from scripts.lib.project_config import (
    STATE_REF_VARIABLE,
    OperationLimits,
    ci_key,
    project_name,
    required_env,
    required_positive_integer,
)
from scripts.lib.smoke.cluster_smoke import INSTALLER_SHELL_LIBRARY, PrismInstallPhase
from scripts.lib.smoke.smoke_contract import (
    ALLOCATION_JOB,
    ALLOCATION_RECEIPT,
    CLEANUP_ARM_JOB,
    CLEANUP_RESULT,
    COMMIT_REF_PROTECTED,
    DEPLOYMENT_PIPELINE_SOURCES,
    DESTROY_JOB,
    DNS_JOB,
    INSTALL_JOB,
    PIPELINE_SOURCE,
    REQUEST_ENV_KEYS,
    Action,
    PipelineSource,
)
from scripts.lib.smoke.toolbox_smoke import smoke_record_accepted, validate_smoke_record
from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_openshift import _contains
from scripts.lib.toolbox.toolbox_signals import (
    defer_recoverable_signals,
    recoverable_signals,
)

POLL_SECONDS: Final = 2
# openshift_nutanix.sh function that binds the retained identity file from
# metadata.json, and the bash -c script bind_installer_infrastructure runs.
INFRASTRUCTURE_BIND_FUNCTION: Final = "ocp_nutanix_record_metadata_identity"
INFRASTRUCTURE_BIND_SCRIPT: Final = (
    'source "$1"; ' + INFRASTRUCTURE_BIND_FUNCTION + ' "$2"'
)
BIND_DEADLINE_EXHAUSTED: Final = "infrastructure binding deadline exhausted"
# openshift_nutanix.sh function that lists the Prism VMs the original owns.
OWNED_VM_READ_FUNCTION: Final = "ocp_nutanix_read_owned_vms"
ARM_OPERATION: Final = "arm-cleanup"
CLEANUP_OPERATION: Final = "cleanup"
NETBOX_RETIREMENT_PROVIDER: Final = "netbox"
SUPERVISOR_OWNER: Final = "cluster-cleanup"
SUPERVISOR_DIRECTORY: Final = ".cluster-cleanup"
ARMED_FILE: Final = "armed.json"
OUTCOME_FILE: Final = "outcome.json"
# Collector result written by collect_supervisor and read back by recovery.
COLLECTED_RESULT_FILE: Final = PurePosixPath(CLEANUP_RESULT).name
ARM_RECEIPT_FILE: Final = "cleanup-arm.json"
CLEANUP_SOURCE_FILES: Final = (
    "automation/lib/core/exit_codes.bash",
    "inventory/ci/installer-operation.schema.json",
    "inventory/ci/cluster-created.schema.json",
)
INPUT_MOUNT: Final = "/run/cluster-cleanup"
SUPERVISOR_CPU: Final = "100m"
SUPERVISOR_MEMORY: Final = "128Mi"
DHCP_CAPTURE_FILE: Final = "evidence/dhcp-cleanup-capture.json"
INPUT_NAMES: Final = (
    "project",
    "api_origin",
    "project_id",
    "project_path",
    "project_url",
    "ref",
    "source_sha",
    "pipeline_id",
    "submitted_document",
    "submitted_sha256",
    "fqdn",
    "supervisor_uid",
    "token",
    "create_deadline_epoch",
    "workspace_root",
    "dns_ttl",
    "preexisting_state_commit",
    "source_digest",
    "state_project_id",
    "state_ref",
    "shutdown_grace_seconds",
)
PARENT_PIPELINE_SUFFIX: Final = "CLEANUP_PARENT_PIPELINE_ID"
PARENT_SOURCE_SUFFIX: Final = "CLEANUP_PARENT_SOURCE_SHA"
SUPERVISOR_UID_SUFFIX: Final = "CLEANUP_SUPERVISOR_UID"
CLEANUP_DEADLINE_SUFFIX: Final = "CLEANUP_DEADLINE_EPOCH"
RESUME_PIPELINE_SUFFIX: Final = "CLEANUP_RESUME_PIPELINE_ID"
RESUME_PIPELINE_INPUT: Final = "resume_pipeline_id"
RESUME_PIPELINE_FLAG: Final = "--resume-pipeline-id"
STATE_READBACK_JOB: Final = "cluster.state.readback"
PREPARE_JOB: Final = "cluster.prepare"
CLEANUP_JOB: Final = "cluster.cleanup"
MUTATING_PRODUCERS: Final = frozenset(
    (
        ALLOCATION_JOB,
        PREPARE_JOB,
        DNS_JOB,
        INSTALL_JOB,
        STATE_READBACK_JOB,
    )
)
ACTIVE_STATES: Final = frozenset(
    status.value for status in PipelineStatus if not status.terminal
)
TERMINAL_STATES: Final = frozenset(
    status.value for status in PipelineStatus if status.terminal
)
FAILED_STATES: Final = frozenset(("failed", "canceled"))
UNSUCCESSFUL_TERMINAL_STATES: Final = TERMINAL_STATES - {PipelineStatus.SUCCESS.value}
WORKER_FAILURES: Final = (*STATE_FAILURES, SystemExit, KeyboardInterrupt)
DELETE_PRODUCERS: Final = frozenset(
    (
        PREPARE_JOB,
        DESTROY_JOB,
        "dns.delete",
        "vip.retire",
        "cluster.lifecycle",
    )
)


class CleanupOutcome(StrEnum):
    """Distinguish retained health from verified cleanup and incomplete cleanup."""

    HEALTHY = "healthy-retained"
    UNMUTATED = "unmutated"
    CLEANED = "cleaned"
    FAILED = "failed"


class SupervisorReceipt(TypedDict):
    """Keep the supervisor's evidence separate from the failed create result."""

    status: str
    outcome: str
    cluster: str
    source_sha: str
    submitted_sha256: str
    original_pipeline_id: int
    supervisor_uid: str
    cleanup_pipeline_id: int | None
    cleanup_source_sha: str | None
    original_failure: str | None
    remaining_resources: list[str]
    interruption: NotRequired[str]
    resume_pipeline_id: NotRequired[int]


@dataclass(frozen=True, slots=True)
class _OriginalPreparation:
    """Bind original input to its exact request and observed workspace."""

    workspace_root: Path
    fqdn: str
    source_sha: str
    submitted_sha256: str
    pipeline_id: int


@dataclass(frozen=True, slots=True)
class ScheduledOriginalSource(_OriginalPreparation):
    """Bind scheduled reads to the original project, ref, inputs and DNS request."""

    api_origin: str
    project_id: int
    project: str
    ref: str
    dns_ttl: int
    token: str = field(repr=False)
    submitted_document: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class SupervisorInput:
    """Carry immutable request inputs, never allocation or reservation state.

    :param root: Exact source projected from the original native checkout.
    :param project: Canonical project name used by the existing CI-key owner.
    :param api_origin: Original authenticated GitLab API origin.
    :param project_id: Independently checked native project identifier.
    :param project_path: Original native project path.
    :param project_url: Original native project URL.
    :param ref: Caller-selected protected ref, unchanged during cleanup dispatch.
    :param source_sha: Source of the original create, distinct from a later delete.
    :param pipeline_id: Original create pipeline identifier.
    :param submitted_document: Original caller bytes, retained privately.
    :param submitted_sha256: Original caller digest independently checked at arm.
    :param fqdn: Original caller's complete cluster identity.
    :param supervisor_uid: Native UID captured when this supervisor Job was created.
    :param token: Existing API credential, mounted through an owned temporary Secret.
    :param create_deadline_epoch: Original absolute creation deadline.
    :param output: Private run-owned evidence directory on the existing workspace.
    :param workspace_root: Independently verified original shared workspace mount.
    :param dns_ttl: Original provider TTL selected by the native lifecycle command.
    :param preexisting_state_commit: Original native state locator or proven absence.
    :param source_digest: Digest of the exact arm-created source projection.
    :param state_project_id: Existing caller-selected original-state project.
    :param state_ref: Existing caller-selected original-state ref.
    :param shutdown_grace_seconds: Actual admitted worker termination grace.
    :param resume_pipeline_id: Failed delete selected by this recovery worker.
    :param limits: Original explicitly selected operation and reserve limits.
    :param preview_timeout_seconds: Original configured caller-preview cap.
    """

    root: Path
    project: str
    api_origin: str
    project_id: int
    project_path: str
    project_url: str
    ref: str
    source_sha: str
    pipeline_id: int
    submitted_document: bytes = field(repr=False)
    submitted_sha256: str
    fqdn: str
    supervisor_uid: str
    token: str = field(repr=False)
    create_deadline_epoch: int
    output: Path
    workspace_root: Path
    dns_ttl: int
    preexisting_state_commit: str
    source_digest: str
    state_project_id: int
    state_ref: str
    shutdown_grace_seconds: int
    resume_pipeline_id: int | None = None
    limits: OperationLimits = field(kw_only=True)
    preview_timeout_seconds: int = field(kw_only=True)


def supervisor_name(project_path: str, pipeline_id: str) -> str:
    """Derive one stable native worker name from the original caller run.

    :param project_path: Authenticated native project path.
    :param pipeline_id: Original native pipeline identifier.
    :returns: Stable DNS-safe Job name shared by arm, worker and collector.
    """
    return (
        "cleanup-"
        + hashlib.sha256((project_path + ":" + pipeline_id).encode()).hexdigest()[:16]
    )


def verify_supervisor_job(actual, desired) -> None:
    """Read back bounded native lifetime and exact source, image and mounts.

    :param actual: Independently read admitted Job.
    :param desired: Original render from verified caller infrastructure.
    :raises StateError: Native lifetime, execution, identity or storage differs.
    """
    for key in ("activeDeadlineSeconds", "ttlSecondsAfterFinished", "backoffLimit"):
        if actual["spec"].get(key) != desired["spec"][key]:
            raise StateError("cleanup worker native lifecycle differs")
    observed = actual["spec"]["template"]["spec"]
    selected = desired["spec"]["template"]["spec"]
    required_fields = (
        "restartPolicy",
        "serviceAccountName",
        "imagePullSecrets",
        "terminationGracePeriodSeconds",
    )
    if observed.get("nodeSelector", {}) != selected.get("nodeSelector", {}) or any(
        observed.get(key) != selected[key] for key in required_fields
    ):
        raise StateError("cleanup worker native placement or identity differs")
    for key in ("containers", "volumes"):
        left, right = observed.get(key, []), selected[key]
        if len(left) != len(right):
            raise StateError("cleanup worker native execution set differs")
        for actual_item, desired_item in zip(left, right, strict=True):
            atomic = {
                name: value
                for name, value in desired_item.items()
                if name not in ("env", "volumeMounts")
            }
            if not _contains(actual_item, atomic):
                raise StateError("cleanup worker native execution inputs differ")
            for nested in ("env", "volumeMounts"):
                expected, current = (
                    desired_item.get(nested, []),
                    actual_item.get(nested, []),
                )
                if len(current) != len(expected) or any(
                    not _contains(a, b) for a, b in zip(current, expected, strict=True)
                ):
                    raise StateError(
                        "cleanup worker native private mounts or environment differ"
                    )
    WorkspaceSession._validate_probe_pod(actual["spec"]["template"])


def arm_supervisor(
    arguments: argparse.Namespace, environment: Mapping[str, str]
) -> None:
    """Keep native arm acquisition and teardown inside recoverable signal handling.

    :param arguments: Existing lifecycle command and native observation fields.
    :param environment: Original verified GitLab request environment.
    """
    with recoverable_signals():
        _arm_supervisor(arguments, environment)


def _arm_supervisor(
    arguments: argparse.Namespace, environment: Mapping[str, str]
) -> None:
    """Arm one independent worker before the selected request allocates anything.

    :param arguments: Existing lifecycle adapter options and native observation fields.
    :param environment: Original verified GitLab request environment.
    :raises StateError: Source, storage, worker admission or arming cannot be verified.
    """
    from scripts.lib.dhcp.dhcp_access import DHCP_LEASE_FILE, access_from_environment
    from scripts.lib.dhcp.dhcp_cleanup import check_release_tool

    from .cluster_lifecycle import caller, configuration, write_json
    from .cluster_state.lifecycle import state_repository
    from .cluster_state.workspace import operation_lock

    project = project_name(arguments.root)
    limits = OperationLimits.from_environment(environment, project)
    preview_key = ci_key(project, "PREVIEW_TIMEOUT_SECONDS")
    preview_timeout = required_positive_integer(environment, preview_key)
    request, submitted = caller(arguments.root, environment)
    resume = resume_pipeline_id(arguments.root, environment)
    if resume is not None and request.action != "delete":
        raise StateError("cleanup recovery requires confirmed deletion")
    fqdn = submitted["cluster"]["name"] + "." + submitted["cluster"]["baseDomain"]
    native = GitLabProjectApi(
        required_env(environment, "CI_API_V4_URL"),
        int(required_env(environment, "CI_PROJECT_ID")),
        Path(required_env(environment, "STATE_WRITE_AUTH_FILE")).read_text().strip(),
    )
    parent_id = int(required_env(environment, "CI_PIPELINE_ID"))
    parent = native.request(
        "GET", "/pipelines/" + str(parent_id), deadline=time.monotonic() + 30
    ).data
    if (
        parent.get("id") != parent_id
        or parent.get("project_id") != native.project_id
        or parent.get("sha") != request.source_sha
        or parent.get("ref") != required_env(environment, "CI_COMMIT_REF_NAME")
    ):
        raise StateError("cleanup arm parent native identity differs")
    created = datetime.fromisoformat(parent["created_at"])
    if created.tzinfo is None:
        raise StateError("cleanup parent native creation timestamp is not absolute")
    context = {
        "cluster": fqdn,
        "source_sha": request.source_sha,
        "submitted_sha256": request.submitted_sha256,
        "pipeline_id": int(required_env(environment, "CI_PIPELINE_ID")),
        "run_id": required_env(environment, "CI_PIPELINE_ID"),
        "deadline_epoch": int(created.timestamp()) + limits.total_seconds,
        "action": request.action,
    }
    if resume is not None:
        context[RESUME_PIPELINE_INPUT] = resume
    config, _identity, _pod_uid, _storage, mount = configuration(
        arguments.root, arguments, environment, context
    )
    slots = required_env(
        environment, ci_key(project_name(arguments.root), "RUNNER_CONCURRENCY")
    )
    if not slots.isdecimal() or int(slots) < 2:
        raise StateError("cleanup requires a runner slot outside the collector")
    if resume is not None:
        original_create_authority(
            arguments, environment, mount=mount, deadline=config.deadline, arming=True
        )
    check_release_tool(
        access_from_environment(environment, project_name(arguments.root)),
        lease_file=required_env(
            environment, ci_key(project_name(arguments.root), DHCP_LEASE_FILE)
        ),
        timeout=min(60, max(1, int(config.deadline - time.monotonic()))),
    )
    (mount / "clusters").mkdir(mode=0o700, exist_ok=True)
    with operation_lock(mount / "clusters" / fqdn):
        original = state_repository(config).read(fqdn)
        if resume is not None and original is not None:
            raise StateError("cleanup recovery found retained installer state")
        original_commit = original.commit if original is not None else "absent"
    session = arguments.workspace_session
    name = supervisor_name(
        required_env(environment, "CI_PROJECT_PATH"), context["run_id"]
    )
    labels = {RUN_LABEL: context["run_id"], OWNER_LABEL: SUPERVISOR_OWNER}
    owned = OwnedJobs(
        config.namespace,
        labels,
        session,
        error_type=StateError,
        validate_pod=WorkspaceSession._validate_probe_pod,
    )
    run_directory = mount / SUPERVISOR_DIRECTORY / context["run_id"]
    projected = StateQualification(replace(config, run_id=name))
    secret_name = name + "-input"
    job = None
    secret_uid = None
    secret_attempted = False
    run_owned = False
    ready = False
    armed = False
    try:
        if run_directory.is_symlink() or run_directory.exists():
            raise StateError("cleanup run directory already exists")
        with defer_recoverable_signals():
            run_directory.mkdir(mode=0o700, parents=True)
            run_owned = True
        source = projected._source_snapshot(mount, extra_files=CLEANUP_SOURCE_FILES)
        source_digest = projected._source_digest(source)
        parent = session.get("pod", config.pod_name)
        parent_spec = parent["spec"]
        parameters = {
            "PROBE_JOB_NAME": name,
            "PROBE_NAMESPACE": config.namespace,
            "PROBE_RUN_ID": context["run_id"],
            "PROBE_SERVICE_ACCOUNT": parent_spec["serviceAccountName"],
            "PROBE_REGISTRY_SECRET": config.registry_secret,
            "PROBE_IMAGE": config.image,
            "PROBE_ROLE": SUPERVISOR_OWNER,
            "PROBE_DEADLINE_EPOCH": str(context["deadline_epoch"]),
            "PROBE_SOURCE_COMMIT": request.source_sha,
            "PROBE_CPU_REQUEST": SUPERVISOR_CPU,
            "PROBE_MEMORY_REQUEST": SUPERVISOR_MEMORY,
            "WORKSPACE_MOUNT": str(mount),
            "WORKSPACE_CLAIM": projected.documents.workspace["metadata"]["name"],
        }
        desired = render_probe(projected.documents.probe_template, parameters)
        desired["metadata"]["labels"] = dict(labels)
        desired["spec"]["template"]["metadata"]["labels"] = dict(labels)
        desired["spec"]["activeDeadlineSeconds"] = (
            limits.total_seconds if resume is not None else 2 * limits.total_seconds
        )
        pod_spec = desired["spec"]["template"]["spec"]
        container = pod_spec["containers"][0]
        container["workingDir"] = str(source)
        container["command"] = ["python3", "-m", "scripts.lib.k8s.cluster_cleanup"]
        container["args"] = [
            "--operation",
            "supervise",
            "--input-directory",
            INPUT_MOUNT,
            "--root",
            str(source),
            "--output",
            str(run_directory),
        ]
        if resume is not None:
            container["args"].extend((RESUME_PIPELINE_FLAG, str(resume)))
        container["env"].append({"name": "PYTHONDONTWRITEBYTECODE", "value": "1"})
        container["volumeMounts"].append(
            {"name": "cleanup-input", "mountPath": INPUT_MOUNT, "readOnly": True}
        )
        pod_spec["volumes"].append(
            {
                "name": "cleanup-input",
                "secret": {"secretName": secret_name, "defaultMode": 0o440},
            }
        )
        job = owned.create(desired, SUPERVISOR_OWNER, verify=verify_supervisor_job)
        values = {
            **limits.as_environment(project),
            preview_key: str(preview_timeout),
            "project": project_name(arguments.root),
            "api_origin": config.api_origin,
            "project_id": str(required_env(environment, "CI_PROJECT_ID")),
            "project_path": required_env(environment, "CI_PROJECT_PATH"),
            "project_url": required_env(environment, "CI_PROJECT_URL"),
            "ref": required_env(environment, "CI_COMMIT_REF_NAME"),
            "source_sha": request.source_sha,
            "pipeline_id": context["run_id"],
            "submitted_document": request.submitted_document.decode("utf-8"),
            "submitted_sha256": request.submitted_sha256,
            "fqdn": fqdn,
            "supervisor_uid": job.uid,
            "token": config.token,
            "create_deadline_epoch": str(context["deadline_epoch"]),
            "workspace_root": str(mount),
            "dns_ttl": str(arguments.ttl),
            "preexisting_state_commit": original_commit,
            "source_digest": source_digest,
            "state_project_id": str(config.state_project_id),
            "state_ref": config.state_ref,
            "shutdown_grace_seconds": str(pod_spec["terminationGracePeriodSeconds"]),
        }
        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {
                "name": secret_name,
                "namespace": config.namespace,
                "labels": dict(labels),
                "ownerReferences": [
                    {
                        "apiVersion": "batch/v1",
                        "kind": "Job",
                        "name": job.name,
                        "uid": job.uid,
                    }
                ],
            },
            "stringData": values,
        }
        if session.get("secret", secret_name, optional=True) is not None:
            raise StateError("cleanup private Secret already exists")
        secret_attempted = True
        response = session.kubernetes(
            "-n",
            config.namespace,
            "create",
            "-f",
            "-",
            "-o",
            "json",
            input_text=json.dumps(secret),
        )
        created_secret = decode_json(response.stdout)
        secret_uid = created_secret["metadata"]["uid"]
        observed_secret = session.get("secret", secret_name)
        owned.require_owner(observed_secret, secret_uid)
        if (
            observed_secret.get("type") != secret["type"]
            or observed_secret["metadata"].get("ownerReferences")
            != secret["metadata"]["ownerReferences"]
            or observed_secret.get("data")
            != {
                key: base64.b64encode(value.encode()).decode("ascii")
                for key, value in values.items()
            }
        ):
            raise StateError("cleanup private Secret native read-back differs")
        until = min(config.deadline, time.monotonic() + 120)
        while time.monotonic() < until:
            marker = run_directory / ARMED_FILE
            if marker.is_file():
                receipt = decode_json(marker.read_bytes())
                if receipt.get("supervisor_uid") != job.uid:
                    raise StateError("cleanup worker marker native UID differs")
                admitted, pod = owned.observe(job)
                verify_supervisor_job(admitted, desired)
                if pod is None:
                    raise StateError("cleanup armed worker native Pod is absent")
                if (
                    pod["spec"].get("terminationGracePeriodSeconds")
                    != pod_spec["terminationGracePeriodSeconds"]
                ):
                    raise StateError(
                        "cleanup worker admitted termination grace differs"
                    )
                statuses = pod.get("status", {}).get("containerStatuses", [])
                if not statuses or not statuses[0].get("imageID"):
                    time.sleep(POLL_SECONDS)
                    continue
                running = owned.container_status(
                    pod, image_digest=config.image.rsplit("@", 1)[-1], container="probe"
                )
                if "running" not in running.get("state", {}):
                    raise StateError(
                        "cleanup worker stopped before allocation was armed"
                    )
                ready = True
                break
            status = session.get("job", job.name).get("status", {})
            if status.get("failed"):
                raise StateError("cleanup worker failed before arming")
            time.sleep(POLL_SECONDS)
        if not ready:
            raise StateError("cleanup worker startup deadline exhausted")
        owned.delete_uid("secrets", secret_name, secret_uid, cleaning=False)
        if session.get("secret", secret_name, optional=True) is not None:
            raise StateError("cleanup private input remains after worker readiness")
        ttl_key = "ttlSecondsAfterFinished"
        original_ttl = desired["spec"][ttl_key]
        desired["spec"][ttl_key] = max(
            original_ttl,
            context["deadline_epoch"] + limits.total_seconds - int(time.time()),
        )
        ttl_path = "/spec/" + ttl_key
        update = [
            {"op": "test", "path": "/metadata/uid", "value": job.uid},
            {"op": "test", "path": ttl_path, "value": original_ttl},
            {"op": "replace", "path": ttl_path, "value": desired["spec"][ttl_key]},
        ]
        session.kubernetes(
            "-n",
            config.namespace,
            "patch",
            "job",
            job.name,
            "--type=json",
            "-p",
            json.dumps(update),
        )
        admitted = session.get("job", job.name)
        owned.require_owner(admitted, job.uid)
        verify_supervisor_job(admitted, desired)
        arm = {
            **context,
            "status": "passed",
            "job_name": job.name,
            "job_uid": job.uid,
            "secret_name": secret_name,
            "input_object_uid": secret_uid,
            "source_root": str(source),
            "source_digest": source_digest,
            "run_directory": str(run_directory),
            "workspace_root": str(mount),
            "preexisting_state_commit": original_commit,
            "state_project_id": config.state_project_id,
            "state_ref": config.state_ref,
            "shutdown_grace_seconds": pod_spec["terminationGracePeriodSeconds"],
        }
        write_json(arguments.output / ARM_RECEIPT_FILE, arm)
        armed = True
    finally:
        if not armed:
            primary = sys.exception()
            errors = []
            remaining = []
            if owned.jobs or owned.pending_jobs:
                try:
                    errors.extend(
                        owned.quiesce(
                            collect=lambda selected: owned.collect_job(
                                selected, container="probe"
                            )
                        )
                    )
                except STATE_FAILURES as failure:
                    errors.append("native-quiescence/" + type(failure).__name__)
                remaining.extend(
                    "Job/" + selected.name
                    for selected in owned.jobs
                    if selected.uid not in owned.deleted_jobs
                )
                remaining.extend(
                    "unverified-job/" + selected for selected in owned.pending_jobs
                )
            if secret_attempted:
                try:
                    observed = session.get(
                        "secret", secret_name, optional=True, cleaning=True
                    )
                    if observed is not None:
                        owned.require_owner(observed, secret_uid)
                        if job is None or observed["metadata"].get(
                            "ownerReferences"
                        ) != [
                            {
                                "apiVersion": "batch/v1",
                                "kind": "Job",
                                "name": job.name,
                                "uid": job.uid,
                            }
                        ]:
                            raise StateError(
                                "cleanup private Secret native owner differs"
                            )
                        owned.delete_uid(
                            "secrets", secret_name, observed["metadata"]["uid"]
                        )
                    if (
                        session.get("secret", secret_name, optional=True, cleaning=True)
                        is not None
                    ):
                        raise StateError("cleanup private Secret remains")
                except STATE_FAILURES as failure:
                    errors.append("private-input-cleanup/" + type(failure).__name__)
                    remaining.append("unverified-secret/" + secret_name)
            if projected.source is not None:
                try:
                    parent = projected.source.parent
                    if parent.is_symlink():
                        raise StateError("cleanup source parent ownership differs")
                    if parent.exists():
                        shutil.rmtree(parent)
                    if parent.exists() or parent.is_symlink():
                        raise StateError("cleanup source parent remains")
                except STATE_FAILURES as failure:
                    errors.append("source-cleanup/" + type(failure).__name__)
                    remaining.append("directory/" + name)
            if run_owned:
                try:
                    if run_directory.is_symlink():
                        raise StateError("cleanup run directory ownership differs")
                    if run_directory.exists():
                        shutil.rmtree(run_directory)
                    if run_directory.exists() or run_directory.is_symlink():
                        raise StateError("cleanup run directory remains")
                except STATE_FAILURES as failure:
                    errors.append("run-directory-cleanup/" + type(failure).__name__)
                    remaining.append("directory/" + context["run_id"])
            try:
                write_json(
                    arguments.output / ARM_RECEIPT_FILE,
                    {
                        **context,
                        "status": "failed",
                        "cleanup_errors": errors,
                        "remaining_resources": remaining,
                    },
                )
            except STATE_FAILURES as failure:
                errors.append("cleanup-receipt/" + type(failure).__name__)
            if errors:
                if primary is not None:
                    primary.add_note("cleanup arm teardown: " + ", ".join(errors))
                else:
                    raise StateError("cleanup arm teardown could not be verified")


def write_supervisor_receipt(path: Path, value: Mapping[str, object]) -> None:
    """Atomically publish one private supervisor observation without secret data.

    :param path: Explicit run-owned evidence filename.
    :param value: Allowlisted supervisor metadata and cleanup outcome.
    """
    import os
    import tempfile

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".cleanup-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class RecoveryProvider(StrEnum):
    """Order the provider passes before the separate NetBox retirement job."""

    PRISM = "prism"
    KUBERNETES = "kubernetes"
    DNS = "dns"
    DHCP = "dhcp"


@dataclass(frozen=True, slots=True)
class ScheduledAttempt:
    """Identify one original create attempt whose ownership has been verified."""

    cluster: str
    pipeline_id: int
    job_id: int
    source_sha: str
    generation: int
    input_fingerprint: str


@dataclass(frozen=True, slots=True)
class ScheduledProviderAttempt:
    """Keep the original and exact predecessor identities for final retirement."""

    attempt: ScheduledAttempt
    state_commit: str
    pair: Mapping[str, int] | None


@dataclass(frozen=True, slots=True)
class ScheduledProviderResult:
    """Keep verified provider evidence or one sanitized reason for refusal."""

    proof: Mapping[str, object] | None = None
    failure: str | None = None

    @property
    def passed(self) -> bool:
        """Report whether this attempt has complete provider evidence."""
        return self.proof is not None and self.failure is None


@dataclass(slots=True)
class ScheduledAttemptContext:
    """Retain one independently selected original across the provider passes."""

    attempt: ScheduledAttempt
    snapshot: StateSnapshot
    resolved: Mapping[str, object] = field(repr=False)


ScheduledProviderHandler = Callable[
    [ScheduledAttempt, Mapping[RecoveryProvider, ScheduledProviderResult], float],
    Mapping[str, object],
]

SCHEDULED_PROVIDER_DEPENDENCIES: Final = {
    RecoveryProvider.DNS: RecoveryProvider.PRISM,
    RecoveryProvider.DHCP: RecoveryProvider.PRISM,
}
SCHEDULED_INSTALLER_PROCESS: Final = Path("evidence/installer-process.json")
SCHEDULED_PROVIDER_JOB: Final = "cluster.recovery.providers"
SCHEDULED_PROVIDER_RECEIPT_SCHEMA: Final = Path(
    "inventory/ci/scheduled-recovery-providers.schema.json"
)
SCHEDULED_PROVIDER_RECEIPT_PATH: Final = (
    "reports/cluster-lifecycle/scheduled-recovery-providers.json"
)
ORIGINAL_RECOVERY_EVIDENCE: Final = Path("evidence/original-recovery")
# Refusals verify_scheduled_installer_start and scan_scheduled_originals raise;
# each is followed by the ScheduledStartCheck or the cluster that failed.
SCHEDULED_INSTALLER_IDENTITY_DIFFERS: Final = (
    "scheduled recovery native installer identity differs"
)
SCHEDULED_INSTALLER_PROCESS_ABSENT: Final = (
    "scheduled recovery retained installer process is absent"
)
SCHEDULED_INSTALLER_PROCESS_DIFFERS: Final = (
    "scheduled recovery retained installer process differs"
)
SCHEDULED_INSTALLER_START_UNVERIFIED: Final = (
    "scheduled recovery installer start is unverified"
)
SCHEDULED_SCAN_STOPPED: Final = "scheduled recovery scan stopped at"
SCHEDULED_WRITER_UNFINISHED: Final = (
    "scheduled recovery retained writer is not proven finished"
)
SCHEDULED_PRODUCERS_ACTIVE: Final = (
    "scheduled original native producers are still active"
)
CLEANUP_INVENTORY_CHANGED: Final = "cleanup inventory changed before its checkpoint"
CLEANUP_INVENTORY_READBACK_DIFFERS: Final = (
    "cleanup inventory checkpoint read-back differs"
)


class ScheduledStartCheck(StrEnum):
    """Name the check verify_scheduled_installer_start reports when it fails.

    Native job and process receipt checks carry the field they compare; the
    others name the step that could not complete. A plain native job key is
    read by its member; process receipt fields are ProcessReceiptField's.
    """

    JOB_NAME = "name"
    JOB_ID = "id"
    JOB_ALLOW_FAILURE = "allow_failure"
    JOB_COMMIT = "commit.id"
    JOB_PIPELINE = "pipeline.id"
    JOB_PIPELINE_SHA = "pipeline.sha"
    JOB_STATUS = "status"
    JOB_TIMES = "native job times"
    WORKSPACE = "retained workspace"
    PROCESS_RECEIPT = "process receipt"
    RUN_ID = ProcessReceiptField.RUN_ID
    DIRECTORY = ProcessReceiptField.DIRECTORY
    SHA256 = ProcessReceiptField.SHA256
    VERSION = ProcessReceiptField.VERSION
    ARGUMENTS = ProcessReceiptField.ARGUMENTS
    EXECUTABLE = ProcessReceiptField.EXECUTABLE
    OBSERVED_EXECUTABLE = ProcessReceiptField.OBSERVED_EXECUTABLE
    COMMAND_LINE = ProcessReceiptField.COMMAND_LINE
    STARTED_AT = ProcessReceiptField.STARTED_AT


def _require_checks(
    refusal: str, checks: Sequence[tuple[ScheduledStartCheck, Callable[[], bool]]]
) -> None:
    """Raise refusal naming the first check that fails or cannot be evaluated.

    :param refusal: Fixed refusal text.
    :param checks: Ordered checks; a later check may rely on an earlier one holding.
    :raises StateError: refusal followed by the failed check's name, chained to
        the error that stopped its evaluation.
    """
    for check, holds in checks:
        try:
            held = holds()
        except STATE_FAILURES as failure:
            raise StateError(f"{refusal}: {check}") from failure
        if not held:
            raise StateError(f"{refusal}: {check}")


def preserve_original_native_evidence(
    api: GitLabProjectApi,
    source: str,
    pipeline_id: int,
    deadline: float,
    directory: Path,
) -> None:
    """Seal successful original preparation and allocation bytes under the lock."""
    from .cluster_journey import native_job

    originals = {
        ALLOCATION_JOB: (ALLOCATION_RECEIPT,),
        PREPARE_JOB: (
            "reports/cluster-lifecycle/context.json",
            "reports/cluster-lifecycle/dns.yml",
        ),
    }
    evidence = {}
    for job_name, artifacts in originals.items():
        job = native_job(api, pipeline_id, job_name, source, deadline)
        for artifact in artifacts:
            payload = api.raw_get(
                f"/jobs/{job['id']}/artifacts/{artifact}", deadline=deadline
            )
            if not payload or len(payload) > MAX_EVIDENCE_BYTES:
                raise StateError("scheduled original evidence has an invalid size")
            evidence[Path(artifact).name] = payload

    target = directory / ORIGINAL_RECOVERY_EVIDENCE
    if any(path.is_symlink() for path in (directory, target.parent, target)):
        raise StateError("scheduled original evidence directory differs")
    if target.exists():
        if not target.is_dir() or {path.name for path in target.iterdir()} != set(
            evidence
        ):
            raise StateError("scheduled original evidence files differ")
        for name, payload in evidence.items():
            path = target / name
            if path.is_symlink() or not path.is_file() or path.read_bytes() != payload:
                raise StateError("scheduled original evidence bytes differ")
        return
    target.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".original-recovery-", dir=target.parent
    ) as scratch:
        staging = Path(scratch) / target.name
        staging.mkdir(mode=0o700)
        for name, payload in evidence.items():
            item = staging / name
            item.write_bytes(payload)
            item.chmod(0o600)
        staging.rename(target)


def retained_original_artifact(
    directory: Path, snapshot: StateSnapshot, artifact: Path
) -> bytes:
    """Read original native artifact bytes sealed in the verified checkpoint."""
    relative = ORIGINAL_RECOVERY_EVIDENCE / artifact.name
    entries = snapshot.manifest.document["workspace"]["files"]
    accepted = [entry for entry in entries if entry["path"] == relative.as_posix()]
    if len(accepted) != 1 or accepted[0]["kind"] != InventoryKind.FILE:
        raise StateError("scheduled original artifact lacks retained evidence")
    path = directory / relative
    if path.is_symlink() or path.parent.is_symlink():
        raise StateError("scheduled original artifact is not an ordinary file")
    try:
        payload = path.read_bytes()
    except OSError:
        raise StateError("scheduled original artifact is unavailable") from None
    if len(payload) != accepted[0]["size"] or (
        hashlib.sha256(payload).hexdigest() != accepted[0]["sha256"]
    ):
        raise StateError("scheduled original artifact differs from retained evidence")
    return payload


class ScheduledProviderSession:
    """Apply each existing provider owner under one original generation lock."""

    def __init__(
        self,
        arguments: argparse.Namespace,
        environment: Mapping[str, str],
        repository: StateRepository,
        mount: Path,
        storage: StorageIdentity,
        attempts: Mapping[int, ScheduledAttemptContext],
        *,
        verify_stopped: Callable[[ScheduledAttemptContext, float], None],
        delete_dns: Callable[[ScheduledAttemptContext, float], Mapping[str, object]],
    ) -> None:
        """Bind native worker context, proven originals, and their provider owners."""
        self.arguments = arguments
        self.environment = environment
        self.repository = repository
        self.mount = mount
        self.storage = storage
        self.attempts = dict(attempts)
        self.verify_stopped = verify_stopped
        self.delete_dns = delete_dns

    def handlers(self) -> dict[RecoveryProvider, ScheduledProviderHandler]:
        """Return ordered operations for the existing per-provider batch owner."""
        return {
            RecoveryProvider.PRISM: self.prism,
            RecoveryProvider.KUBERNETES: self.kubernetes,
            RecoveryProvider.DNS: self.dns,
            RecoveryProvider.DHCP: self.dhcp,
        }

    @contextmanager
    def _locked(
        self, attempt: ScheduledAttempt, deadline: float
    ) -> Iterator[tuple[ScheduledAttemptContext, Path, int]]:
        """Prove the retained bytes and producer closure inside write exclusion."""
        original = self.attempts[attempt.pipeline_id]
        if original.attempt != attempt:
            raise StateConflict("scheduled recovery selected another original")
        directory = self.mount / "clusters" / original.snapshot.manifest.fqdn
        previous_deadline = self.repository.deadline
        self.repository.deadline = min(previous_deadline, deadline)
        try:
            with operation_lock(directory) as descriptor:
                if self.repository.read(attempt.cluster) != original.snapshot:
                    raise StateConflict(
                        "scheduled recovery original generation changed"
                    )
                verified = verify_workspace(
                    self.mount,
                    original.snapshot.manifest,
                    self.storage,
                    unrecorded_bind=True,
                )
                if verified != directory:
                    raise StateError("scheduled recovery retained directory differs")
                self.verify_stopped(original, deadline)
                yield original, directory, descriptor
        finally:
            self.repository.deadline = previous_deadline

    def _worker_absence(self, attempt: ScheduledAttempt) -> Mapping[str, object]:
        """Independently read the original cleanup worker and private objects."""
        return verify_original_worker_absence(
            self.arguments.workspace_session,
            required_env(self.environment, "CI_PROJECT_PATH"),
            attempt.pipeline_id,
        )

    def prism(
        self,
        attempt: ScheduledAttempt,
        _preceding: Mapping[RecoveryProvider, ScheduledProviderResult],
        deadline: float,
    ) -> Mapping[str, object]:
        """Capture DHCP ownership before using the supported Prism destroy path."""
        from .cluster_lifecycle import _DESTROY_COMPLETION, destroy_original_prism

        with (
            self._locked(attempt, deadline) as (original, directory, descriptor),
            tempfile.TemporaryDirectory(prefix="scheduled-prism-") as temporary,
        ):
            self.arguments.smoke_temporary.append(Path(temporary))
            self._worker_absence(attempt)
            original.snapshot = bind_installer_infrastructure(
                self.arguments,
                self.repository,
                original.snapshot,
                directory=directory,
                mount=self.mount,
                storage=self.storage,
                deadline=deadline,
            )
            original_run = original.snapshot.manifest.document["run"]["runID"]
            capture_owned_dhcp(
                self.arguments,
                self.environment,
                resolved=original.resolved,
                directory=directory,
                deadline=deadline,
                original_run_id=original_run,
            )
            original.snapshot = checkpoint_cleanup_inventory(
                self.repository,
                original.snapshot,
                mount=self.mount,
                storage=self.storage,
            )
            context = {
                "cluster": attempt.cluster,
                "installation_directory": str(directory),
                "run_id": required_env(self.environment, "CI_PIPELINE_ID"),
            }
            try:
                proof = destroy_original_prism(
                    self.arguments,
                    context,
                    original.resolved,
                    original_source=attempt.source_sha,
                    deadline=deadline - CLEANUP_RESERVE_SECONDS,
                    lock_descriptor=descriptor,
                    completed=(directory / _DESTROY_COMPLETION).is_file(),
                    temporary=Path(temporary),
                    scheduled=True,
                )
            finally:
                original.snapshot = checkpoint_cleanup_inventory(
                    self.repository,
                    original.snapshot,
                    mount=self.mount,
                    storage=self.storage,
                )
        return {**proof, "originalSourceCommit": attempt.source_sha}

    def kubernetes(
        self,
        attempt: ScheduledAttempt,
        _preceding: Mapping[RecoveryProvider, ScheduledProviderResult],
        deadline: float,
    ) -> Mapping[str, object]:
        """Confirm absence of the exact original worker under generation exclusion."""
        with self._locked(attempt, deadline):
            return self._worker_absence(attempt)

    def dns(
        self,
        attempt: ScheduledAttempt,
        _preceding: Mapping[RecoveryProvider, ScheduledProviderResult],
        deadline: float,
    ) -> Mapping[str, object]:
        """Run the original-owned DNS deletion under generation exclusion."""
        with self._locked(attempt, deadline) as (original, _directory, _descriptor):
            return self.delete_dns(original, deadline)

    def dhcp(
        self,
        attempt: ScheduledAttempt,
        preceding: Mapping[RecoveryProvider, ScheduledProviderResult],
        deadline: float,
    ) -> Mapping[str, object]:
        """Restore the persisted capture and release only after Prism absence."""
        prism = preceding[RecoveryProvider.PRISM]
        if prism.proof is None or not prism.passed:
            raise StateError("scheduled DHCP release requires verified Prism absence")
        with self._locked(attempt, deadline) as (original, directory, _descriptor):
            if not (directory / DHCP_CAPTURE_FILE).is_file():
                raise StateError("scheduled DHCP release requires the original capture")
            capture = capture_owned_dhcp(
                self.arguments,
                self.environment,
                resolved=original.resolved,
                directory=directory,
                deadline=deadline,
                original_run_id=original.snapshot.manifest.document["run"]["runID"],
            )
            return release_owned_dhcp(
                self.arguments,
                self.environment,
                capture,
                provider_absence=prism.proof,
                deadline=deadline,
            )


def _scheduled_proof_path(pipeline_id: int, provider: RecoveryProvider) -> Path:
    """Resolve a provider file beneath the native receipt's artifact directory."""
    directory = Path(SCHEDULED_PROVIDER_RECEIPT_PATH).with_suffix("")
    return directory / str(pipeline_id) / (provider.value + ".json")


def _scheduled_pipeline_binding(
    api: GitLabProjectApi, pipeline_id: int, ref: str, source: str, deadline: float
) -> dict[str, object]:
    """Independently bind a scheduled native pipeline to the exact checkout."""
    expected = {
        "id": pipeline_id,
        "project_id": api.project_id,
        "ref": ref,
        "sha": source,
    }
    pipeline = api.request("GET", f"/pipelines/{pipeline_id}", deadline=deadline).data
    if (
        not isinstance(pipeline, Mapping)
        or any(pipeline.get(key) != value for key, value in expected.items())
        or pipeline.get("source") != PipelineSource.SCHEDULE
    ):
        raise StateError("scheduled receipt pipeline authority differs")
    return expected


def verify_scheduled_provider_job(
    api: GitLabProjectApi,
    identity: RunIdentity,
    environment: Mapping[str, str],
    *,
    runner_tag: str,
    deadline: float,
) -> int:
    """Require the actual running protected producer before discovery or writes."""
    ref = required_env(environment, "CI_COMMIT_REF_NAME")
    if (
        environment.get(PIPELINE_SOURCE) != PipelineSource.SCHEDULE
        or environment.get(COMMIT_REF_PROTECTED) != "true"
    ):
        raise StateError("scheduled provider job requires a protected schedule")
    expected_pipeline = _scheduled_pipeline_binding(
        api, int(identity.pipeline_id), ref, identity.commit, deadline
    )
    try:
        protected_branch_commit(
            api, ref, deadline=deadline, expected_sha=identity.commit
        )
    except ValueError:
        raise StateError(
            "scheduled provider branch is not protected and exact"
        ) from None
    job_id = required_positive_integer(environment, "CI_JOB_ID")
    try:
        job = verify_native_job(
            api,
            job_id,
            SCHEDULED_PROVIDER_JOB,
            expected_pipeline,
            status=PipelineStatus.RUNNING,
            deadline=deadline,
        )
    except (TypeError, ValueError):
        raise StateError(
            "scheduled provider native running job authority differs"
        ) from None
    runner = job.get("runner")
    if (
        job.get("tag_list") != [runner_tag]
        or not isinstance(runner, Mapping)
        or str(runner.get("id")) != identity.runner_id
    ):
        raise StateError("scheduled provider native running job authority differs")
    return job_id


def _validate_scheduled_provider_receipt(
    root: Path, raw: bytes
) -> Mapping[str, object]:
    """Use the same versioned boundary for publication and native read-back."""
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise StateError("scheduled provider receipt exceeds its evidence limit")
    report = decode_json(raw)
    schema = load_schema(root / SCHEDULED_PROVIDER_RECEIPT_SCHEMA)
    if not isinstance(report, Mapping) or not Draft202012Validator(
        schema, format_checker=FormatChecker()
    ).is_valid(report):
        raise StateError("scheduled provider receipt failed schema validation")
    attempts = report["attempts"]
    pipelines = {attempt["originalPipelineId"] for attempt in attempts}
    clusters = {attempt["clusterFqdn"] for attempt in attempts}
    if len(pipelines) != len(attempts) or len(clusters) != len(attempts):
        raise StateError("scheduled provider receipt contains ambiguous attempts")
    return report


def read_scheduled_provider_receipt(
    root: Path,
    api: GitLabProjectApi,
    *,
    source: str,
    ref: str,
    pipeline_id: int,
    state_project_id: int,
    deadline: float,
) -> Mapping[str, object]:
    """Read an independently authenticated receipt from the protected schedule.

    :param root: Exact scheduled source checkout containing the receipt schema.
    :param api: Already verified current service project transport.
    :param source: Source SHA of the current protected scheduled retirement.
    :param ref: Verified protected branch that owns the scheduled pass.
    :param pipeline_id: Current native schedule's exact pipeline identifier.
    :param state_project_id: Configured authoritative state project identifier.
    :param deadline: Existing monotonic retirement deadline.
    :returns: Complete provider report bound to the required upstream native job.
    :raises StateError: Producer, receipt identity, schema, or attempt set differs.
    """
    pipeline_path = f"/pipelines/{pipeline_id}"
    expected_pipeline = _scheduled_pipeline_binding(
        api, pipeline_id, ref, source, deadline
    )
    jobs = api.collection(f"{pipeline_path}{NON_RETRIED_JOBS_QUERY}", deadline=deadline)
    producers = [job for job in jobs if job.get("name") == SCHEDULED_PROVIDER_JOB]
    if len(producers) != 1:
        raise StateError("scheduled receipt requires one provider producer")
    producer = producers[0]
    job_id = producer.get("id")
    commit = producer.get("commit")
    producer_pipeline = producer.get("pipeline")
    if (
        type(job_id) is not int
        or job_id <= 0
        or producer.get("status") != PipelineStatus.SUCCESS
        or producer.get("allow_failure") is not False
        or producer.get("tag") is not False
        or producer.get("ref") != ref
        or not isinstance(commit, Mapping)
        or commit.get("id") != source
        or not isinstance(producer_pipeline, Mapping)
        or any(
            producer_pipeline.get(key) != value
            for key, value in expected_pipeline.items()
        )
    ):
        raise StateError("scheduled receipt native provider job differs")
    raw = api.raw_get(
        f"/jobs/{job_id}/artifacts/{SCHEDULED_PROVIDER_RECEIPT_PATH}",
        deadline=deadline,
    )
    report = _validate_scheduled_provider_receipt(root, raw)
    binding = {
        "sourceCommit": source,
        "projectId": api.project_id,
        "pipelineId": pipeline_id,
        "jobId": job_id,
        "stateProjectId": state_project_id,
        "status": "passed",
        "scanComplete": True,
    }
    if any(report.get(key) != value for key, value in binding.items()):
        raise StateError("scheduled provider receipt binding or completeness differs")
    return report


def write_scheduled_provider_receipt(
    root: Path,
    output: Path,
    *,
    source: str,
    project_id: int,
    pipeline_id: int,
    job_id: int,
    state_project_id: int,
    state_revision: str | None,
    attempts: Sequence[ScheduledProviderAttempt],
    results: Mapping[int, Mapping[RecoveryProvider, ScheduledProviderResult]],
) -> Path:
    """Publish a complete provider scan and the individual receipts it authenticates."""
    receipt_path = Path(SCHEDULED_PROVIDER_RECEIPT_PATH)
    attempt_rows = []
    for row in attempts:
        attempt = row.attempt
        providers = {}
        for provider, result in results[attempt.pipeline_id].items():
            if not result.passed:
                providers[provider.value] = {
                    "status": "failed",
                    "reason": result.failure,
                }
                continue
            relative = _scheduled_proof_path(attempt.pipeline_id, provider)
            path = output / relative.relative_to(receipt_path.parent)
            write_supervisor_receipt(path, result.proof)
            raw = path.read_bytes()
            if len(raw) > MAX_EVIDENCE_BYTES:
                raise StateError("scheduled provider proof exceeds its evidence limit")
            providers[provider.value] = {
                "status": "passed",
                "evidenceSha256": hashlib.sha256(raw).hexdigest(),
            }
        attempt_rows.append(
            {
                "clusterFqdn": attempt.cluster,
                "originalPipelineId": attempt.pipeline_id,
                "originalJobId": attempt.job_id,
                "originalSourceCommit": attempt.source_sha,
                "generation": attempt.generation,
                "inputFingerprint": attempt.input_fingerprint,
                "retainedStateCommit": row.state_commit,
                "pair": row.pair,
                "providers": providers,
            }
        )
    report = {
        "schemaVersion": "1.0.0",
        "status": "passed",
        "scanComplete": True,
        "sourceCommit": source,
        "projectId": project_id,
        "pipelineId": pipeline_id,
        "jobId": job_id,
        "stateProjectId": state_project_id,
        "stateRevision": state_revision,
        "attempts": attempt_rows,
    }
    destination = output / receipt_path.name
    write_supervisor_receipt(destination, report)
    _validate_scheduled_provider_receipt(root, destination.read_bytes())
    return destination


def read_scheduled_provider_results(
    api: GitLabProjectApi,
    report: Mapping[str, object],
    *,
    deadline: float,
) -> tuple[
    tuple[ScheduledAttempt, ...],
    dict[int, dict[RecoveryProvider, ScheduledProviderResult]],
]:
    """Reconcile every provider evidence digest from the authenticated native job.

    :param api: GitLab project that owns the authenticated receipt and artifacts.
    :param report: Complete native report returned by read_scheduled_provider_receipt.
    :param deadline: Absolute deadline shared with the retirement pass.
    :returns: Typed attempts and fail-closed results for each provider.
    """
    attempts = []
    results = {}
    for row in report["attempts"]:
        attempt = ScheduledAttempt(
            row["clusterFqdn"],
            row["originalPipelineId"],
            row["originalJobId"],
            row["originalSourceCommit"],
            row["generation"],
            row["inputFingerprint"],
        )
        attempts.append(attempt)
        results[attempt.pipeline_id] = {
            provider: _scheduled_provider_evidence(
                api,
                report["jobId"],
                attempt.pipeline_id,
                provider,
                row["providers"][provider.value],
                deadline,
            )
            for provider in RecoveryProvider
        }
    return tuple(attempts), results


def _scheduled_provider_evidence(
    api: GitLabProjectApi,
    producer_job: int,
    pipeline_id: int,
    provider: RecoveryProvider,
    declaration: Mapping[str, str],
    deadline: float,
) -> ScheduledProviderResult:
    """Fail one provider closed when its exact artifact cannot be verified."""
    if declaration["status"] != "passed":
        return ScheduledProviderResult(failure=declaration["reason"])
    path = _scheduled_proof_path(pipeline_id, provider).as_posix()
    try:
        raw = api.raw_get(f"/jobs/{producer_job}/artifacts/{path}", deadline=deadline)
        if (
            len(raw) <= MAX_EVIDENCE_BYTES
            and hashlib.sha256(raw).hexdigest() == declaration["evidenceSha256"]
        ):
            proof = decode_json(raw)
            if isinstance(proof, Mapping) and proof.get("status") == "passed":
                return ScheduledProviderResult(proof=proof)
    except STATE_FAILURES:
        pass
    return ScheduledProviderResult(failure="provider-artifact-unverified")


def verify_scheduled_installer_start(
    snapshot: StateSnapshot,
    native_job: Mapping[str, object],
    *,
    workspace_root: Path,
    storage: StorageIdentity,
) -> ScheduledAttempt:
    """Bind durable installer process evidence to its finished GitLab job.

    :param snapshot: Independently verified retained state for the original attempt.
    :param native_job: Installer job from the original pipeline's verified native graph.
    :param workspace_root: Selected original retained workspace mount.
    :param storage: Independently observed PVC and PV identities.
    :returns: Original attempt identity for further ownership and closure checks.
    :raises StateError: The durable process observation and original job do not agree.
    """
    manifest = snapshot.manifest.document
    run = manifest["run"]
    identity = manifest["identity"]
    pipeline_id = int(run["pipelineID"])
    job_id = int(run["jobID"])
    source = identity["sourceCommit"]
    commit = native_job.get("commit")
    pipeline = native_job.get("pipeline")
    _require_checks(
        SCHEDULED_INSTALLER_IDENTITY_DIFFERS,
        (
            (
                ScheduledStartCheck.JOB_NAME,
                lambda: native_job.get(ScheduledStartCheck.JOB_NAME) == INSTALL_JOB,
            ),
            (
                ScheduledStartCheck.JOB_ID,
                lambda: native_job.get(ScheduledStartCheck.JOB_ID) == job_id,
            ),
            (
                ScheduledStartCheck.JOB_ALLOW_FAILURE,
                lambda: native_job.get(ScheduledStartCheck.JOB_ALLOW_FAILURE) is False,
            ),
            (
                ScheduledStartCheck.JOB_COMMIT,
                lambda: isinstance(commit, Mapping) and commit.get("id") == source,
            ),
            (
                ScheduledStartCheck.JOB_PIPELINE,
                lambda: (
                    isinstance(pipeline, Mapping) and pipeline.get("id") == pipeline_id
                ),
            ),
            (
                ScheduledStartCheck.JOB_PIPELINE_SHA,
                lambda: isinstance(pipeline, Mapping) and pipeline.get("sha") == source,
            ),
            (
                ScheduledStartCheck.JOB_STATUS,
                lambda: (
                    native_job.get(ScheduledStartCheck.JOB_STATUS)
                    in (
                        PipelineStatus.SUCCESS,
                        PipelineStatus.FAILED,
                        PipelineStatus.CANCELED,
                    )
                ),
            ),
        ),
    )
    step = ScheduledStartCheck.JOB_TIMES
    try:
        started = _time(native_job.get("started_at"))
        finished = _time(native_job.get("finished_at"))
        step = ScheduledStartCheck.WORKSPACE
        directory = verify_workspace(
            workspace_root,
            snapshot.manifest,
            storage,
            unrecorded_bind=True,
            describe_differences=True,
        )
        step = ScheduledStartCheck.PROCESS_RECEIPT
        process = decode_json((directory / SCHEDULED_INSTALLER_PROCESS).read_bytes())
        if not isinstance(process, Mapping):
            raise StateError(SCHEDULED_INSTALLER_PROCESS_ABSENT)
        installer = identity["installer"]
        command = list(CREATE_CLUSTER_ARGUMENTS)
        step = ScheduledStartCheck.EXECUTABLE
        executable = Path(process[ProcessReceiptField.EXECUTABLE])
        argv = process.get(ProcessReceiptField.COMMAND_LINE)
        binary = str(directory / executable)
        _require_checks(
            SCHEDULED_INSTALLER_PROCESS_DIFFERS,
            (
                (
                    ScheduledStartCheck.RUN_ID,
                    lambda: process.get(ProcessReceiptField.RUN_ID) == run["runID"],
                ),
                (
                    ScheduledStartCheck.DIRECTORY,
                    lambda: (
                        process.get(ProcessReceiptField.DIRECTORY) == str(directory)
                    ),
                ),
                (
                    ScheduledStartCheck.SHA256,
                    lambda: (
                        process.get(ProcessReceiptField.SHA256) == installer["sha256"]
                    ),
                ),
                (
                    ScheduledStartCheck.VERSION,
                    lambda: (
                        process.get(ProcessReceiptField.VERSION) == installer["version"]
                    ),
                ),
                (
                    ScheduledStartCheck.ARGUMENTS,
                    lambda: process.get(ProcessReceiptField.ARGUMENTS) == command,
                ),
                (
                    ScheduledStartCheck.EXECUTABLE,
                    lambda: (
                        not executable.is_absolute() and ".." not in executable.parts
                    ),
                ),
                (
                    ScheduledStartCheck.OBSERVED_EXECUTABLE,
                    lambda: (
                        process.get(ProcessReceiptField.OBSERVED_EXECUTABLE) == binary
                    ),
                ),
                (
                    ScheduledStartCheck.COMMAND_LINE,
                    lambda: (
                        isinstance(argv, list)
                        and argv[:3] == [binary, *command]
                        and "--dir" in argv[:-1]
                        and argv[argv.index("--dir") + 1] == str(directory)
                    ),
                ),
                (
                    ScheduledStartCheck.STARTED_AT,
                    lambda: (
                        started
                        <= _time(process.get(ProcessReceiptField.STARTED_AT))
                        <= finished
                    ),
                ),
            ),
        )
    except StateError as failure:
        # InventoryDiffers stays an InventoryDiffers for the appended-tail path.
        raise type(failure)(
            f"{SCHEDULED_INSTALLER_START_UNVERIFIED}: {failure}"
        ) from failure
    except STATE_FAILURES as failure:
        # Only the type: a parse error's text can repeat a retained value.
        raise StateError(
            f"{SCHEDULED_INSTALLER_START_UNVERIFIED}: {step}: {type(failure).__name__}"
        ) from failure
    return ScheduledAttempt(
        snapshot.manifest.fqdn,
        pipeline_id,
        job_id,
        source,
        snapshot.manifest.generation,
        identity["inputFingerprint"],
    )


def verify_scheduled_original_attempt(
    entry: BookEntry,
    snapshot: StateSnapshot,
    pipeline: Mapping[str, object],
    jobs: Sequence[Mapping[str, object]],
    *,
    project_id: int,
    workspace_root: Path,
    storage: StorageIdentity,
    admitted: bool = False,
) -> ScheduledAttempt:
    """Bind stopped post-start ownership to an immutable book entry and workspace.

    :param entry: Original deploy-start row from the pinned cluster book.
    :param snapshot: Original generation read at the same immutable revision.
    :param pipeline: Independently read original GitLab pipeline.
    :param jobs: Complete latest original native jobs and bridges.
    :param project_id: Authoritative current GitLab service project.
    :param workspace_root: Selected original retained workspace mount.
    :param storage: Independently verified original PVC and PV.
    :param admitted: Native parent and execution bridge were independently verified.
    :returns: Original attempt identity, before independent downstream ownership checks.
    """
    if (
        entry.operation != Operation.DEPLOY
        or entry.result != Result.STARTED
        or (
            entry.pipeline_source not in DEPLOYMENT_PIPELINE_SOURCES
            and not (
                admitted and entry.pipeline_source == PipelineSource.PARENT_PIPELINE
            )
        )
        or pipeline.get("source") != entry.pipeline_source
        or pipeline.get("project_id") != project_id
        or str(pipeline.get("id")) != entry.pipeline_id
        or pipeline.get("sha") != entry.source_sha
        or pipeline.get("status") not in FAILED_STATES
    ):
        raise StateError("scheduled original pipeline and book authority differ")
    try:
        started, finished = (
            _time(pipeline.get(field)) for field in ("created_at", "finished_at")
        )
        for job in jobs:
            if not PipelineStatus(job.get("status")).terminal:
                raise StateError(SCHEDULED_PRODUCERS_ACTIVE)
            owner = job.get("pipeline")
            commit = job.get("commit")
            if (
                not isinstance(owner, Mapping)
                or owner.get("id") != pipeline["id"]
                or not isinstance(commit, Mapping)
                or commit.get("id") != entry.source_sha
            ):
                raise StateError("scheduled original native producer identity differs")
        installers = [job for job in jobs if job.get("name") == INSTALL_JOB]
        if len(installers) != 1:
            raise StateError("scheduled original installer is missing or ambiguous")
        installer = installers[0]
        if not (
            started
            <= _time(installer.get("started_at"))
            <= _time(installer.get("finished_at"))
            <= finished
        ):
            raise StateError("scheduled original installer execution times differ")
    except StateError:
        raise
    except STATE_FAILURES as failure:
        raise StateError(
            "scheduled original native execution is unverified"
        ) from failure
    attempt = verify_scheduled_installer_start(
        snapshot, installer, workspace_root=workspace_root, storage=storage
    )
    if (
        str(attempt.pipeline_id) != entry.pipeline_id
        or str(attempt.job_id) != entry.job_id
        or attempt.source_sha != entry.source_sha
    ):
        raise StateError("scheduled original state and book owner differ")
    return attempt


def scan_scheduled_originals(
    book: K8sDeployerBookKeeper,
    repository: StateRepository,
    api: GitLabProjectApi,
    *,
    workspace_root: Path,
    storage: StorageIdentity,
    deadline: float,
) -> tuple[str | None, tuple[tuple[ScheduledAttempt, StateSnapshot], ...]]:
    """Discover owned terminal originals from one complete immutable state scan.

    The only write is record_scheduled_appended_tail, for an original whose
    directory a finished writer grew after its last checkpoint.

    :param book: Existing cluster book bound to the independently verified state project.
    :param repository: The same native state repository as the book.
    :param api: Authoritative service project transport.
    :param workspace_root: Original retained PVC mount selected by the current job.
    :param storage: Individually verified PVC and PV identities.
    :param deadline: Absolute provider pass deadline.
    :returns: Pinned state revision and all eligible post-start attempts.
    :raises StateError: The scan or the authority for a retained attempt is incomplete.
    """
    if book.repository is not repository:
        raise StateError("scheduled recovery scan mixes state repositories")
    revision, histories = book.snapshot_with_revision()
    if revision is None:
        return None, ()
    attempts = []
    for cluster, entries in histories.items():
        if time.monotonic() >= deadline:
            raise StateError("scheduled recovery scan deadline expired")
        try:
            snapshot = repository.read_at_revision(cluster, revision)
            if snapshot is None:
                continue
            identity = snapshot.manifest.document["identity"]
            run = snapshot.manifest.document["run"]
            starts = [
                entry
                for entry in entries
                if entry.operation == Operation.DEPLOY
                and entry.result == Result.STARTED
                and entry.pipeline_id == str(run["pipelineID"])
                and entry.source_sha == identity["sourceCommit"]
            ]
            matches = [entry for entry in starts if entry.job_id == str(run["jobID"])]
            # The pipeline's state read-back checkpoints the latest generation under
            # its own job ID; the book still names the installer that started it.
            readback_writer = not matches
            if readback_writer:
                matches = starts
            if len(matches) != 1:
                raise StateError(
                    "scheduled recovery retained state lacks an exact book owner"
                )
            entry = matches[0]
            pipeline_id = int(entry.pipeline_id)
            pipeline = api.request(
                "GET", f"/pipelines/{pipeline_id}", deadline=deadline
            ).data
            if (
                not isinstance(pipeline, Mapping)
                or pipeline.get("id") != pipeline_id
                or pipeline.get("project_id") != api.project_id
                or pipeline.get("source") != entry.pipeline_source
                or pipeline.get("sha") != entry.source_sha
            ):
                raise StateError("scheduled recovery original native pipeline differs")
            jobs = None
            if readback_writer:
                jobs = _native_original_sources(
                    api, pipeline_id, entry.source_sha, deadline
                )
                readback = _target_readback_job(jobs)
                if readback is None or str(readback.get("id")) != str(run["jobID"]):
                    raise StateError(
                        "scheduled recovery retained state writer is not its read-back"
                    )
            try:
                status = PipelineStatus(pipeline.get("status"))
            except ValueError as failure:
                raise StateError(
                    "scheduled recovery original pipeline status is unknown"
                ) from failure
            if status not in FAILED_STATES:
                continue
            if jobs is None:
                jobs = _native_original_sources(
                    api, pipeline_id, entry.source_sha, deadline
                )
            if _scheduled_original_preserved(snapshot, jobs):
                continue
            directory = workspace_root / "clusters" / cluster
            with operation_lock(directory):
                if repository.read(cluster) != snapshot:
                    raise StateConflict(
                        "scheduled scan generation changed during discovery"
                    )
                verify = partial(
                    verify_scheduled_original_attempt,
                    entry,
                    project_id=api.project_id,
                    workspace_root=workspace_root,
                    storage=storage,
                    admitted=(
                        pipeline.get("source") == PipelineSource.PARENT_PIPELINE
                        and _deployment_source(api, pipeline, deadline)
                    ),
                )
                try:
                    attempt = verify(snapshot, pipeline, jobs)
                except InventoryDiffers as stopped:
                    snapshot = record_scheduled_appended_tail(
                        repository,
                        api,
                        snapshot,
                        entries[-1],
                        stopped,
                        workspace_root=workspace_root,
                        storage=storage,
                        deadline=deadline,
                    )
                    attempt = verify(snapshot, pipeline, jobs)
                attempts.append((attempt, snapshot))
        except StateError as failure:
            # One message names the cluster; StateConflict stays a StateConflict.
            stopped = f"{SCHEDULED_SCAN_STOPPED} {cluster}: {failure}"
            raise type(failure)(stopped) from failure
        except STATE_FAILURES as failure:
            from .cluster_cli import failure_site

            # Only the type and the raising line: an API or parse error's text
            # can repeat a value.
            raise StateError(
                f"{SCHEDULED_SCAN_STOPPED} {cluster}: {type(failure).__name__}"
                f" at {failure_site(failure)}"
            ) from failure
    return revision, tuple(attempts)


def verify_original_worker_absence(
    session: WorkspaceSession, project_path: str, pipeline_id: int
) -> Mapping[str, object]:
    """Independently prove the original cleanup worker has no live objects.

    :param session: Verified workspace namespace and bounded Kubernetes transport.
    :param project_path: Native GitLab project path of the original create.
    :param pipeline_id: Original GitLab pipeline identifier.
    :returns: Exact worker locator and absence read-back for all object kinds.
    :raises StateError: A worker Job, Pod or temporary input Secret still exists.
    """
    run_id = str(pipeline_id)
    name = supervisor_name(project_path, run_id)
    secret_name = name + "-input"
    selector = f"{RUN_LABEL}={run_id},{OWNER_LABEL}={SUPERVISOR_OWNER}"
    named_job = session.get("job", name, optional=True)
    named_secret = session.get("secret", secret_name, optional=True)
    job_pods = session.items("pods", selector="job-name=" + name)
    labeled_jobs = session.items("jobs", selector=selector)
    labeled_pods = session.items("pods", selector=selector)
    labeled_secrets = session.items("secrets", selector=selector)
    if any(
        (
            named_job is not None,
            named_secret is not None,
            job_pods,
            labeled_jobs,
            labeled_pods,
            labeled_secrets,
        )
    ):
        raise StateError("scheduled recovery original worker resources still exist")
    return {
        "status": "passed",
        "namespace": session.config.namespace,
        "jobName": name,
        "inputSecretName": secret_name,
        "absent": ["Job", "Pod", "Secret"],
    }


def _scheduled_original_preserved(
    snapshot: StateSnapshot, jobs: Sequence[Mapping[str, object]]
) -> bool:
    """Require an explicit required read-back failure to override installer success."""
    readback = _target_readback_job(jobs)
    if readback is not None and readback.get("status") == PipelineStatus.SUCCESS:
        return True
    if snapshot.manifest.document["operationResult"] == "created" or any(
        job.get("name") == INSTALL_JOB and job.get("status") == PipelineStatus.SUCCESS
        for job in jobs
    ):
        return not (
            readback is not None
            and readback.get("status") == PipelineStatus.FAILED
            and readback.get("allow_failure") is False
        )
    return False


def verify_scheduled_original_quiescence(
    api: GitLabProjectApi,
    source: ScheduledOriginalSource,
    attempt: ScheduledAttempt,
    snapshot: StateSnapshot,
    deadline: float,
    *,
    dns_project_id: int,
    resolved: Mapping[str, object],
) -> None:
    """Confirm original native producers and any delegated deletion have stopped."""
    from .cluster_admission_route import api_origin_pipeline, execution_pipeline

    pipeline, jobs = native_pipeline(api, source, deadline)
    if (
        not _deployment_source(api, pipeline, deadline)
        or pipeline.get("status") not in FAILED_STATES
        or any(not PipelineStatus(job.get("status")).terminal for job in jobs)
        or _scheduled_original_preserved(snapshot, jobs)
    ):
        raise StateError("scheduled original is healthy or native producers remain")
    workspace = source.workspace_root
    directory = workspace / "clusters" / attempt.cluster
    if not dns_producers_quiescent(
        api,
        source,
        jobs,
        deadline,
        retained=partial(retained_original_artifact, directory, snapshot),
    ):
        raise StateError("scheduled original DNS producers remain")

    outcome_path = (
        workspace / SUPERVISOR_DIRECTORY / str(attempt.pipeline_id) / OUTCOME_FILE
    )
    for parent in (outcome_path, outcome_path.parent, outcome_path.parent.parent):
        if parent.is_symlink():
            raise StateError("scheduled original cleanup outcome path differs")
    outcome = decode_json(outcome_path.read_bytes())
    if (
        not isinstance(outcome, Mapping)
        or outcome.get("cluster") != attempt.cluster
        or outcome.get("source_sha") != attempt.source_sha
        or outcome.get("original_pipeline_id") != attempt.pipeline_id
        or outcome.get("submitted_sha256") != source.submitted_sha256
        or outcome.get("outcome") == CleanupOutcome.HEALTHY
    ):
        raise StateError("scheduled original cleanup outcome differs")
    cleanup_id, cleanup_sha = _scheduled_cleanup_child(outcome, attempt.pipeline_id)
    native_cleanup = api.request(
        "GET", f"/pipelines/{cleanup_id}", deadline=deadline
    ).data
    if not isinstance(native_cleanup, Mapping):
        raise StateError("scheduled cleanup native pipeline is invalid")
    worker = execution_pipeline(api, native_cleanup, deadline)
    if worker is None:
        raise StateError("scheduled cleanup worker is not yet identified")
    cleanup_id = worker["id"]
    deletion_source = replace(source, pipeline_id=cleanup_id, source_sha=cleanup_sha)
    cleanup, cleanup_jobs = native_pipeline(api, deletion_source, deadline)
    _verify_scheduled_deletion_caller(api, source, cleanup_id, deadline)
    if (
        not api_origin_pipeline(api, cleanup, deadline)
        or not PipelineStatus(cleanup.get("status")).terminal
        or any(not PipelineStatus(job.get("status")).terminal for job in cleanup_jobs)
    ):
        raise StateError("scheduled original delegated cleanup producers remain")
    _verify_scheduled_delegated_dns(
        api, deletion_source, cleanup_jobs, dns_project_id, deadline, resolved=resolved
    )


def _scheduled_cleanup_child(
    outcome: Mapping[str, object], original_pipeline_id: int
) -> tuple[int, str]:
    """Require a linked cleanup because an unknown submission can still be active."""
    cleanup_id = outcome.get("cleanup_pipeline_id")
    cleanup_sha = outcome.get("cleanup_source_sha")
    if cleanup_id is None and cleanup_sha is None:
        raise StateError("scheduled original automatic delete submission is unverified")
    if (
        type(cleanup_id) is not int
        or cleanup_id <= original_pipeline_id
        or not isinstance(cleanup_sha, str)
        or re.fullmatch(r"[0-9a-f]{40}", cleanup_sha) is None
    ):
        raise StateError("scheduled original delegated cleanup identity differs")
    return cleanup_id, cleanup_sha


def _verify_scheduled_deletion_caller(
    api: GitLabProjectApi,
    source: ScheduledOriginalSource,
    pipeline_id: int,
    deadline: float,
) -> None:
    """Independently bind the delegated deletion to the original native caller.

    An admission child receives the CLEANUP_PARENT_* keys only in its generated
    configuration, so the caller binds on the variables of the admission parent
    that original_pipeline_variables authenticates; a direct pipeline binds itself.

    :param api: Deployment project that ran the delegated deletion.
    :param source: Original scheduled source whose caller the deletion must name.
    :param pipeline_id: Real deletion worker selected by execution_pipeline, not
        the outcome's cleanup pipeline ID.
    :param deadline: Caller deadline shared by every GET.
    :raises StateError: The caller differs, or a declared admission parent is unproven.
    """
    from .cluster_admission_route import original_pipeline_variables

    expected = {
        "CLUSTER_ACTION": Action.DELETE.value,
        ci_key(source.project, PARENT_PIPELINE_SUFFIX): str(source.pipeline_id),
        ci_key(source.project, PARENT_SOURCE_SUFFIX): source.source_sha,
        REQUEST_ENV_KEYS[1]: source.submitted_sha256,
    }
    try:
        variables = original_pipeline_variables(api, pipeline_id, deadline)
    except ValueError:
        raise StateError(
            "scheduled delegated deletion admission parent is unproven"
        ) from None
    selected = [variable for variable in variables if variable.get("key") in expected]
    if not _expected_variables_match(selected, expected):
        raise StateError("scheduled delegated deletion caller differs")


def _verify_scheduled_delegated_dns(
    api: GitLabProjectApi,
    identity: ScheduledOriginalSource,
    jobs: Sequence[Mapping[str, object]],
    dns_project_id: int,
    deadline: float,
    *,
    resolved: Mapping[str, object],
) -> None:
    """Prove only closure from exact native child links, even after artifact expiry."""
    bridges = [job for job in jobs if job.get("downstream_pipeline") is not None]
    if not bridges:
        return
    if len(bridges) != 1 or bridges[0].get("name") != "dns.delete":
        raise StateError("scheduled delegated deletion child graph differs")
    records = _closed_scheduled_pipeline(
        api,
        bridges[0]["downstream_pipeline"],
        PipelineSource.PARENT_PIPELINE,
        deadline,
        ref=identity.ref,
        source=identity.source_sha,
    )
    provider = GitLabProjectApi(identity.api_origin, dns_project_id, identity.token)
    linked = [
        record for record in records if record.get("downstream_pipeline") is not None
    ]
    names = {record.get("name") for record in linked}
    expected = {
        dns_record_bridge_name(index)
        for index, _target in enumerate(_dns_targets(resolved).selected)
    }
    if len(names) != len(linked) or not names <= expected:
        raise StateError("scheduled delegated DNS records differ")
    for record in linked:
        link = record["downstream_pipeline"]
        nested = _closed_scheduled_pipeline(
            provider,
            link,
            PipelineSource.PIPELINE,
            deadline,
            ref=link["ref"],
            source=link["sha"],
        )
        if any(job.get("downstream_pipeline") is not None for job in nested):
            raise StateError("scheduled DNS provider has an unverified descendant")


def _closed_scheduled_pipeline(
    api: GitLabProjectApi,
    link: Mapping[str, object],
    pipeline_source: PipelineSource,
    deadline: float,
    *,
    ref: str,
    source: str,
) -> tuple[Mapping[str, object], ...]:
    """Authenticate one GitLab bridge and require its entire native graph to stop."""
    pipeline_id = link.get("id")
    if (
        type(pipeline_id) is not int
        or pipeline_id <= 0
        or link.get("project_id") != api.project_id
        or not isinstance(ref, str)
        or not ref
        or not isinstance(source, str)
        or re.fullmatch(r"[0-9a-f]{40}", source) is None
        or link.get("ref") != ref
        or link.get("sha") != source
    ):
        raise StateError("scheduled child bridge identity differs")
    native = api.request("GET", f"/pipelines/{pipeline_id}", deadline=deadline).data
    if (
        native.get("id") != pipeline_id
        or not _identity_matches(
            native, PipelineTarget(api.project_id, ref, source, pipeline_source)
        )
        or not PipelineStatus(native.get("status")).terminal
    ):
        raise StateError("scheduled child pipeline identity or closure differs")
    jobs = _native_original_sources(api, pipeline_id, source, deadline)
    if any(
        job.get("pipeline", {}).get("id") != pipeline_id
        or job.get("commit", {}).get("id") != source
        or not PipelineStatus(job.get("status")).terminal
        for job in jobs
    ):
        raise StateError("scheduled child native jobs differ or remain active")
    return jobs


def scheduled_failure(operation: str, error: BaseException) -> dict[str, object]:
    """Describe a recovery failure without native output, arguments or response bodies.

    :param operation: Selected schedule phase or individual provider pass.
    :param error: Exception caught at that boundary.
    :returns: Source location and diagnostics exposed by the provider error type.
    """
    from nutanix_prism_common import PrismError

    from scripts.lib.ipam.models import IpamError
    from scripts.lib.toolbox.toolbox_process import NativeCommandError

    from .cluster_cli import failure_site

    details: dict[str, object] = {
        "operation": operation,
        "errorType": type(error).__name__,
        "site": failure_site(error),
    }
    if isinstance(error, PrismError):
        details["category"] = error.category.value
        details["httpStatus"] = error.status_code
    elif isinstance(error, IpamError):
        details["diagnostic"] = str(error)
    elif isinstance(error, NativeCommandError):
        details["exitCode"] = error.returncode
    return details


def _run_scheduled_action(
    operation: str,
    attempt: ScheduledAttempt,
    handler: ScheduledProviderHandler,
    results: Mapping[RecoveryProvider, ScheduledProviderResult],
    deadline: float,
) -> ScheduledProviderResult:
    """Keep provider exceptions and unverifiable receipts out of release evidence."""
    try:
        proof = handler(attempt, dict(results), deadline)
    except STATE_FAILURES as error:
        details = scheduled_failure(operation, error)
        details["originalPipelineId"] = attempt.pipeline_id
        details["originalJobId"] = attempt.job_id
        print(json.dumps(details, sort_keys=True), file=sys.stderr, flush=True)
        return ScheduledProviderResult(failure=type(error).__name__)
    if not isinstance(proof, Mapping) or proof.get("status") != "passed":
        return ScheduledProviderResult(failure="provider-proof-unverified")
    return ScheduledProviderResult(proof=dict(proof))


def run_scheduled_provider_passes(
    attempts: Sequence[ScheduledAttempt],
    handlers: Mapping[RecoveryProvider, ScheduledProviderHandler],
    *,
    deadline: float,
    attempt_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[int, dict[RecoveryProvider, ScheduledProviderResult]]:
    """Evaluate all attempts in provider order under one pass deadline.

    :param attempts: Complete eligible set after attempt ownership checks.
    :param handlers: One owner for each provider phase and its independent read-back.
    :param deadline: Absolute monotonic deadline shared by the provider pass.
    :param attempt_seconds: Maximum execution time for one attempt across providers.
    :param clock: Monotonic time source for deadline enforcement.
    :returns: Every provider result for each original GitLab pipeline ID.
    :raises StateError: The provider set or original attempt identity is ambiguous.
    """
    if set(handlers) != set(RecoveryProvider):
        raise StateError("scheduled recovery provider set is incomplete or unknown")
    results: dict[int, dict[RecoveryProvider, ScheduledProviderResult]] = {
        attempt.pipeline_id: {} for attempt in attempts
    }
    if len(results) != len(attempts):
        raise StateError("scheduled recovery original pipeline ID is repeated")
    remaining = {}
    if attempts and attempt_seconds is not None:
        if attempt_seconds <= 0:
            raise StateError("scheduled original cleanup budget is not positive")
        share = min(attempt_seconds, max(0, deadline - clock()) / len(attempts))
        remaining = dict.fromkeys(results, share)
    for provider in RecoveryProvider:
        for attempt in attempts:
            previous = results[attempt.pipeline_id]
            started = clock()
            attempt_deadline = deadline
            if remaining:
                attempt_deadline = min(
                    deadline, started + remaining[attempt.pipeline_id]
                )
            if started >= attempt_deadline:
                outcome = ScheduledProviderResult(failure="provider-deadline-exhausted")
            else:
                dependency = SCHEDULED_PROVIDER_DEPENDENCIES.get(provider)
                if dependency is not None and not previous[dependency].passed:
                    outcome = ScheduledProviderResult(
                        failure=f"{dependency.value}-absence-unproven"
                    )
                else:
                    outcome = _run_scheduled_action(
                        provider,
                        attempt,
                        handlers[provider],
                        previous,
                        attempt_deadline,
                    )
                    if remaining:
                        remaining[attempt.pipeline_id] -= max(0, clock() - started)
            previous[provider] = outcome
    return results


def run_scheduled_retirements(
    attempts: Sequence[ScheduledAttempt],
    provider_results: Mapping[int, Mapping[RecoveryProvider, ScheduledProviderResult]],
    retire: ScheduledProviderHandler,
    *,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> dict[int, ScheduledProviderResult]:
    """Retire only exact pairs whose complete provider pass passed.

    :param attempts: Complete original attempt set identified by the provider job.
    :param provider_results: Verified native report for that exact set and source.
    :param retire: Existing IPAM retirement and independent read-back under its lock.
    :param deadline: Absolute monotonic deadline for the retirement job.
    :param clock: Monotonic time source for deadline enforcement.
    :returns: Complete per-attempt retirement results, including refusals.
    :raises StateError: The producer report is incomplete or names another attempt set.
    """
    pipeline_ids = {attempt.pipeline_id for attempt in attempts}
    expected_providers = set(RecoveryProvider)
    if (
        len(pipeline_ids) != len(attempts)
        or set(provider_results) != pipeline_ids
        or any(
            set(results) != expected_providers for results in provider_results.values()
        )
    ):
        raise StateError(
            "scheduled retirement provider report is incomplete or differs"
        )

    results = {}
    for attempt in attempts:
        proof = provider_results[attempt.pipeline_id]
        if not all(result.passed for result in proof.values()):
            outcome = ScheduledProviderResult(failure="provider-absence-unproven")
        elif clock() >= deadline:
            outcome = ScheduledProviderResult(failure="retirement-deadline-exhausted")
        else:
            outcome = _run_scheduled_action(
                NETBOX_RETIREMENT_PROVIDER, attempt, retire, proof, deadline
            )
        results[attempt.pipeline_id] = outcome
    return results


def read_supervisor_input(
    directory: Path, *, root: Path, output: Path
) -> SupervisorInput:
    """Read the arm's private Secret projection and verify its caller digest.

    :param directory: Read-only native Secret volume created by the arm step.
    :param root: Exact source projection selected by the arm step.
    :param output: Existing run-owned workspace evidence directory.
    :returns: Immutable input with secret-bearing values excluded from repr.
    :raises StateError: Required native values or original caller identity differ.
    """
    values = {
        name: (directory / name).read_bytes().decode("utf-8") for name in INPUT_NAMES
    }
    if any(not value for value in values.values()):
        raise StateError("cleanup private input is incomplete")
    limits = OperationLimits.from_environment(
        {
            key: (directory / key).read_text()
            for key in OperationLimits.environment_keys(values["project"])
        },
        values["project"],
    )
    preview_key = ci_key(values["project"], "PREVIEW_TIMEOUT_SECONDS")
    preview_timeout = required_positive_integer(
        {preview_key: (directory / preview_key).read_text()}, preview_key
    )
    document = values["submitted_document"].encode("utf-8")
    if hashlib.sha256(document).hexdigest() != values["submitted_sha256"]:
        raise StateError("cleanup private caller digest differs")
    submitted = decode_json(document)
    cluster = submitted["cluster"]
    if cluster["name"] + "." + cluster["baseDomain"] != values["fqdn"]:
        raise StateError("cleanup private caller target differs")
    workspace = Path(values["workspace_root"])
    pipeline_id = int(values["pipeline_id"])
    if output != workspace / SUPERVISOR_DIRECTORY / str(pipeline_id):
        raise StateError("cleanup output differs from original run ownership")
    expected_source = (
        workspace
        / ".state-qualification"
        / supervisor_name(values["project_path"], str(pipeline_id))
        / "source"
    )
    if root != expected_source or root.is_symlink() or root.parent.is_symlink():
        raise StateError("cleanup source differs from original projected source")
    if StateQualification._source_digest(root) != values["source_digest"]:
        raise StateError("cleanup projected source digest differs from arm")
    if (
        pipeline_id <= 0
        or int(values["project_id"]) <= 0
        or int(values["state_project_id"]) <= 0
        or int(values["shutdown_grace_seconds"]) <= 0
    ):
        raise StateError("cleanup native identifiers are invalid")
    return SupervisorInput(
        root=root,
        project=values["project"],
        api_origin=values["api_origin"],
        project_id=int(values["project_id"]),
        project_path=values["project_path"],
        project_url=values["project_url"],
        ref=values["ref"],
        source_sha=values["source_sha"],
        pipeline_id=pipeline_id,
        submitted_document=document,
        submitted_sha256=values["submitted_sha256"],
        fqdn=values["fqdn"],
        supervisor_uid=values["supervisor_uid"],
        token=values["token"],
        create_deadline_epoch=int(values["create_deadline_epoch"]),
        output=output,
        workspace_root=workspace,
        dns_ttl=int(values["dns_ttl"]),
        preexisting_state_commit=values["preexisting_state_commit"],
        source_digest=values["source_digest"],
        state_project_id=int(values["state_project_id"]),
        state_ref=values["state_ref"],
        shutdown_grace_seconds=int(values["shutdown_grace_seconds"]),
        limits=limits,
        preview_timeout_seconds=preview_timeout,
    )


def collect_supervisor(
    arguments: argparse.Namespace, environment: Mapping[str, str]
) -> None:
    """Collect the worker outcome and release its exact temporary native UIDs.

    :param arguments: Existing lifecycle inputs and downloaded arm receipt.
    :param environment: Original native caller environment, never worker inputs.
    :raises StateError: Outcome authority or independent resource absence fails.
    """
    from .cluster_lifecycle import caller, configuration, write_json

    request, submitted = caller(arguments.root, environment)
    arm = decode_json((arguments.output / ARM_RECEIPT_FILE).read_bytes())
    resume = resume_pipeline_id(arguments.root, environment)
    fqdn = submitted["cluster"]["name"] + "." + submitted["cluster"]["baseDomain"]
    pipeline = int(required_env(environment, "CI_PIPELINE_ID"))
    name = supervisor_name(required_env(environment, "CI_PROJECT_PATH"), str(pipeline))
    if (
        arm.get("cluster") != fqdn
        or arm.get("source_sha") != request.source_sha
        or arm.get("submitted_sha256") != request.submitted_sha256
        or arm.get("pipeline_id") != pipeline
        or arm.get("job_name") != name
        or arm.get("status") != "passed"
        or arm.get(RESUME_PIPELINE_INPUT) != resume
        or (resume is not None and arm.get("action") != "delete")
    ):
        raise StateError("cleanup arm receipt differs from its original caller")
    limits = OperationLimits.from_environment(environment, project_name(arguments.root))
    context = dict(arm)
    if resume is None:
        context["deadline_epoch"] += limits.total_seconds
    config, _identity, _uid, _storage, mount = configuration(
        arguments.root, arguments, environment, context
    )
    run_directory = mount / SUPERVISOR_DIRECTORY / str(pipeline)
    if arm.get("run_directory") != str(run_directory):
        raise StateError("cleanup evidence directory differs from original mount")
    session = arguments.workspace_session
    owned = OwnedJobs(
        config.namespace,
        {RUN_LABEL: str(pipeline), OWNER_LABEL: SUPERVISOR_OWNER},
        session,
        error_type=StateError,
    )
    job = OwnedJob(name, arm["job_uid"], SUPERVISOR_OWNER)
    outcome = None
    primary_error = None
    remaining = []
    try:
        _pod, code = owned.wait_for_exit(
            job, image_digest=config.image.rsplit("@", 1)[-1], container="probe"
        )
        outcome = decode_json((run_directory / OUTCOME_FILE).read_bytes())
        if (
            outcome.get("supervisor_uid") != job.uid
            or outcome.get("original_pipeline_id") != pipeline
            or outcome.get("cluster") != fqdn
            or outcome.get("source_sha") != request.source_sha
            or outcome.get("submitted_sha256") != request.submitted_sha256
            or outcome.get("status") != "passed"
            or outcome.get("remaining_resources") != []
            or code != 0
            or (
                resume is not None
                and (
                    outcome.get(RESUME_PIPELINE_INPUT) != resume
                    or outcome.get("cleanup_pipeline_id") != pipeline
                    or outcome.get("cleanup_source_sha") != request.source_sha
                )
            )
        ):
            raise StateError("cleanup worker did not independently verify completion")
    except STATE_FAILURES as error:
        primary_error = error
    finally:
        try:
            for pod in owned.job_pods(job, cleaning=True):
                observed = session.kubernetes(
                    "-n",
                    config.namespace,
                    "logs",
                    pod["metadata"]["name"],
                    "--tail=200",
                    cleaning=True,
                )
                session.note("cleanup-worker.log", observed.stdout)
        except STATE_FAILURES as error:
            primary_error = primary_error or error
        try:
            owned.delete_job(job)
        except STATE_FAILURES as error:
            primary_error = primary_error or error
            remaining.append("Job/" + job.name)
        try:
            secret = session.get(
                "secret", arm["secret_name"], optional=True, cleaning=True
            )
            if secret is not None:
                owned.require_owner(secret, arm["input_object_uid"])
                if secret["metadata"].get("ownerReferences") != [
                    {
                        "apiVersion": "batch/v1",
                        "kind": "Job",
                        "name": name,
                        "uid": job.uid,
                    }
                ]:
                    raise StateError("cleanup private Secret native owner differs")
                owned.delete_uid("secrets", arm["secret_name"], arm["input_object_uid"])
            if (
                session.get("secret", arm["secret_name"], optional=True, cleaning=True)
                is not None
            ):
                raise StateError("cleanup private Secret remains")
        except STATE_FAILURES as error:
            primary_error = primary_error or error
            remaining.append("Secret/" + arm["secret_name"])
        try:
            source = mount / ".state-qualification" / name / "source"
            if source.exists():
                if (
                    arm.get("source_root") != str(source)
                    or source.is_symlink()
                    or source.parent.is_symlink()
                    or StateQualification._source_digest(source) != arm["source_digest"]
                ):
                    raise StateError("cleanup source ownership differs")
                shutil.rmtree(source)
                source.parent.rmdir()
        except STATE_FAILURES as error:
            primary_error = primary_error or error
            remaining.append("directory/" + name)
    result = {
        **context,
        "status": "failed" if primary_error is not None else "passed",
        "supervisor": outcome,
        "remaining_resources": remaining,
    }
    write_json(arguments.output / COLLECTED_RESULT_FILE, result)
    if primary_error is not None:
        raise primary_error


def _installer_never_started(
    api: GitLabProjectApi,
    identity: SupervisorInput,
    jobs: tuple[Mapping[str, object], ...],
    deadline: float,
) -> bool:
    """Recognize a job that never ran or its exact pre-installer failure evidence.

    A job never ran when it was skipped, or canceled before any runner started
    it: GitLab records no start time for it, so no installer process existed.
    The jobs are the latest attempt of each job, so this assumes cluster.install
    ran at most once: nothing in CI retries it.
    """
    from .cluster_lifecycle import _INSTALLER_NEVER_STARTED

    installers = [job for job in jobs if job.get("name") == INSTALL_JOB]
    if len(installers) != 1:
        return False
    job = installers[0]
    if job.get("status") == "skipped":
        return True
    if (
        job.get("status") == PipelineStatus.CANCELED
        and JOB_STARTED_AT_FIELD in job
        and job[JOB_STARTED_AT_FIELD] is None
    ):
        return True
    if job.get("status") != "failed" or job.get("allow_failure") is not False:
        return False
    job_id = job.get("id")
    if type(job_id) is not int or job_id < 1:
        return False
    try:
        receipt = decode_json(
            api.raw_get(
                f"/jobs/{job_id}/artifacts/{LIFECYCLE_RESULT}", deadline=deadline
            )
        )
    except GitLabApiError as error:
        if error.status_code == 404:
            return False
        raise
    return (
        isinstance(receipt, Mapping)
        and receipt.get(_INSTALLER_NEVER_STARTED) is True
        and _contains(
            receipt,
            {
                "status": "failed",
                "action": "create",
                "cluster": identity.fqdn,
                "project_id": identity.project_id,
                "pipeline_id": identity.pipeline_id,
                "job_id": job_id,
                "source_sha": identity.source_sha,
                "submitted_sha256": identity.submitted_sha256,
            },
        )
    )


def resume_pipeline_id(root: Path, environment: Mapping[str, str]) -> int | None:
    """Read the selected failed delete and refuse a malformed selector."""
    key = ci_key(project_name(root), RESUME_PIPELINE_SUFFIX)
    if key not in environment:
        return None
    return _positive_pipeline_id(environment[key])


def _positive_pipeline_id(value: str) -> int:
    """Decode a native pipeline ID from a selected transport value."""
    if value.isascii() and value.isdecimal() and len(value) <= 19:
        result = int(value)
        if result > 0 and str(result) == value:
            return result
    raise StateError("cleanup recovery requires a positive failed delete pipeline ID")


def _native_request(
    api: GitLabProjectApi,
    pipeline: Mapping[str, object],
    project: str,
    deadline: float,
) -> tuple[RequestDocument | None, dict[str, str]]:
    """Validate the native caller bytes and selected cleanup variables in memory."""
    from .cluster_admission_route import original_pipeline_variables

    pipeline_id = pipeline.get("id")
    if type(pipeline_id) is not int or pipeline_id < 1:
        raise StateError("cleanup native request pipeline ID differs")
    file_key, digest_key, source_key = REQUEST_ENV_KEYS
    request_keys = ("CLUSTER_ACTION", *REQUEST_ENV_KEYS)
    cleanup_keys = (
        ci_key(project, RESUME_PIPELINE_SUFFIX),
        *_original_authority_keys(project),
    )
    selected: dict[str, str] = {}
    for item in original_pipeline_variables(api, pipeline_id, deadline):
        key = item.get("key")
        if key not in (*request_keys, *cleanup_keys):
            continue
        value = item.get("value")
        expected_type = "file" if key == file_key else "env_var"
        if (
            key in selected
            or not isinstance(value, str)
            or (item.get("variable_type", "env_var") != expected_type)
        ):
            raise StateError("cleanup native request variables differ")
        selected[key] = value
    if not any(key in selected for key in (*REQUEST_ENV_KEYS, *cleanup_keys)):
        return None, selected
    if not all(selected.get(key) for key in request_keys) or (
        selected[source_key] != pipeline.get("sha")
    ):
        raise StateError("cleanup native request source or transport differs")
    try:
        document = _validated_document(
            selected["CLUSTER_ACTION"],
            selected[source_key],
            base64.b64decode(selected[file_key], validate=True),
            selected[digest_key],
        )
    except (RuntimeError, ValueError) as error:
        raise StateError("cleanup native caller could not be verified") from error
    return document, selected


def _deployment_source(
    api: GitLabProjectApi, pipeline: Mapping[str, object], deadline: float
) -> bool:
    """Recognize external producers or a natively admitted execution child."""
    from .cluster_admission_route import execution_pipeline

    if pipeline.get("source") in DEPLOYMENT_PIPELINE_SOURCES:
        return True
    return (
        pipeline.get("source") == PipelineSource.PARENT_PIPELINE
        and execution_pipeline(api, pipeline, deadline) is not None
    )


def active_cluster_requests(
    api: GitLabProjectApi,
    *,
    project: str,
    pipeline_id: int | None,
    deadline: float,
) -> Iterator[str]:
    """Yield the cluster of every other active native deployment request.

    :param api: Authoritative service project transport.
    :param project: Project name that selects the cleanup variables.
    :param pipeline_id: The calling pipeline, which is skipped; None when the
        caller is not a pipeline.
    :param deadline: Absolute monotonic deadline.
    :returns: One cluster FQDN per active request, read as the scan proceeds.
    :raises StateError: A pipeline's identity or caller transport differs.
    """
    from .cluster_admission_route import verified_admission_source

    seen = {pipeline_id}
    for status in sorted(ACTIVE_STATES):
        for row in api.collection("/pipelines?status=" + status, deadline=deadline):
            candidate_id = row.get("id")
            if type(candidate_id) is not int or candidate_id < 1:
                raise StateError("cleanup competing native pipeline ID differs")
            if candidate_id in seen:
                continue
            seen.add(candidate_id)
            candidate = api.request(
                "GET", f"/pipelines/{candidate_id}", deadline=deadline
            ).data
            if (
                not isinstance(candidate, Mapping)
                or candidate.get("id") != candidate_id
                or candidate.get("project_id") != api.project_id
                or candidate.get("status") not in ACTIVE_STATES | TERMINAL_STATES
                or not isinstance(candidate.get("source"), str)
            ):
                raise StateError("cleanup competing native pipeline identity differs")
            if candidate["status"] not in ACTIVE_STATES:
                continue
            admission = verified_admission_source(api, candidate, deadline)
            if admission is not None and admission[0]["disposition"] == NOOP:
                continue
            if (
                candidate["source"] not in DEPLOYMENT_PIPELINE_SOURCES
                and admission is None
            ):
                continue
            document, _variables = _native_request(api, candidate, project, deadline)
            if document is not None:
                cluster = decode_json(document.submitted_document)["cluster"]
                yield cluster["name"] + "." + cluster["baseDomain"]


def reject_competing_cluster_requests(
    api: GitLabProjectApi,
    *,
    project: str,
    pipeline_id: int,
    fqdn: str,
    deadline: float,
    native: Mapping[str, object] | None = None,
) -> None:
    """Reject active native requests on this FQDN, even after holder loss.

    :param api: Authoritative service project transport.
    :param project: Project name that selects the cleanup variables.
    :param pipeline_id: The calling pipeline, which is skipped.
    :param fqdn: Cluster the caller is about to change.
    :param deadline: Absolute monotonic deadline.
    :raises StateError: Another active request names this cluster, or a
        pipeline's identity or caller transport differs.
    """
    from .cluster_admission_route import verified_admission_source

    admission = None
    if native is not None and native.get("source") == PipelineSource.PARENT_PIPELINE:
        if (
            native.get("id") != pipeline_id
            or native.get("project_id") != api.project_id
        ):
            raise StateError("cleanup native worker identity differs")
        admission = verified_admission_source(api, native, deadline)
    if admission is not None and admission[0]["disposition"] == OWNER:
        if admission[0]["cluster"] != fqdn:
            raise StateError("admitted owner identifies another cluster")
        # The already-bound state claim owns parent and worker as one operation.
        return
    if fqdn in active_cluster_requests(
        api, project=project, pipeline_id=pipeline_id, deadline=deadline
    ):
        raise StateError("cleanup competing same-cluster request is active")


def _cluster_arm_markers(
    identity: SupervisorInput,
    deadline: float,
) -> Iterator[tuple[str, Mapping[str, object]]]:
    """Select this cluster's existing arm markers as native read-back hints."""
    evidence = identity.workspace_root / SUPERVISOR_DIRECTORY
    if evidence.is_symlink():
        raise StateError("cleanup recovery evidence root is unsafe")
    for marker in evidence.glob("*/" + ARMED_FILE):
        if time.monotonic() >= deadline:
            raise StateError("cleanup recovery evidence deadline exhausted")
        if marker.is_symlink() or marker.parent.is_symlink():
            raise StateError("cleanup recovery evidence marker is unsafe")
        try:
            arm = decode_json(marker.read_bytes())
        except FileNotFoundError:
            continue
        if arm.get("cluster") != identity.fqdn:
            continue
        yield marker.parent.name, arm


def reject_unfinished_recovery(
    api: GitLabProjectApi,
    identity: SupervisorInput,
    deadline: float,
) -> None:
    """Follow existing arm markers to native delete producers after holder loss."""
    for run_id, arm in _cluster_arm_markers(identity, deadline):
        if RESUME_PIPELINE_INPUT not in arm:
            continue
        pipeline_id = _positive_pipeline_id(run_id)
        if pipeline_id == identity.pipeline_id:
            continue
        if (
            arm.get("original_pipeline_id") != pipeline_id
            or arm.get("status") != "passed"
        ):
            raise StateError("cleanup competing recovery marker identity differs")
        native = api.request("GET", f"/pipelines/{pipeline_id}", deadline=deadline).data
        if not isinstance(native, Mapping) or not isinstance(native.get("ref"), str):
            raise StateError("cleanup competing recovery native ref is unavailable")
        candidate = replace(
            identity,
            pipeline_id=pipeline_id,
            ref=native["ref"],
            source_sha=arm["source_sha"],
            submitted_sha256=arm["submitted_sha256"],
        )
        pipeline, jobs = native_pipeline(api, candidate, deadline)
        document, variables = _native_request(api, pipeline, identity.project, deadline)
        if (
            document is None
            or document.action != "delete"
            or (
                document.submitted_sha256 != candidate.submitted_sha256
                or variables.get(ci_key(identity.project, RESUME_PIPELINE_SUFFIX))
                != str(arm[RESUME_PIPELINE_INPUT])
            )
        ):
            raise StateError("cleanup competing recovery request identity differs")
        cluster = decode_json(document.submitted_document)["cluster"]
        if cluster["name"] + "." + cluster["baseDomain"] != identity.fqdn:
            raise StateError("cleanup competing recovery cluster differs")
        if pipeline.get("status") == PipelineStatus.SUCCESS and all(
            len(
                [
                    job
                    for job in jobs
                    if job.get("name") == name
                    and job.get("status") == PipelineStatus.SUCCESS
                    and job.get("allow_failure") is False
                ]
            )
            == 1
            for name in (LIFECYCLE_JOB, CLEANUP_JOB)
        ):
            continue
        if pipeline.get(
            "status"
        ) not in TERMINAL_STATES or not delete_producers_quiescent(
            api, candidate, jobs, deadline
        ):
            raise StateError("cleanup competing recovery producers are not quiescent")


def _native_job_artifact(
    api: GitLabProjectApi,
    jobs: tuple[Mapping[str, object], ...],
    name: str,
    artifact: str,
    deadline: float,
    *,
    statuses: tuple[str, ...],
    required: bool = True,
    artifact_directory: str = str(PurePosixPath(LIFECYCLE_RESULT).parent),
) -> tuple[Mapping[str, object], Mapping[str, object]]:
    """Read one exact native job and its bounded artifact.

    :param api: Current original-project native API transport.
    :param jobs: Native jobs already bound to their pipeline and source.
    :param name: Exact producing job name.
    :param artifact: Filename in the selected artifact directory.
    :param deadline: Current bounded operation deadline.
    :param statuses: Accepted producer terminal states.
    :param required: Whether the producer must be a required job.
    :param artifact_directory: Repository-owned report directory for that producer.
    :returns: Native job and decoded mapping from its artifact.
    :raises StateError: Job identity, status or artifact shape differs.
    """
    selected = [job for job in jobs if job.get("name") == name]
    if (
        len(selected) != 1
        or selected[0].get("status") not in statuses
        or (required and selected[0].get("allow_failure") is not False)
        or type(selected[0].get("id")) is not int
        or selected[0]["id"] < 1
    ):
        raise StateError("cleanup native job authority differs for " + name)
    document = decode_json(
        api.raw_get(
            f"/jobs/{selected[0]['id']}/artifacts/{artifact_directory}/{artifact}",
            deadline=deadline,
        )
    )
    if not isinstance(document, Mapping):
        raise StateError("cleanup native job artifact is malformed")
    return selected[0], document


def _reject_newer_armed_create(
    api: GitLabProjectApi,
    original: SupervisorInput,
    deadline: float,
) -> None:
    """Refuse newer provisioning that can precede the first cluster book entry."""
    for run_id, marker in _cluster_arm_markers(original, deadline):
        if RESUME_PIPELINE_INPUT in marker:
            continue
        pipeline_id = _positive_pipeline_id(run_id)
        if pipeline_id <= original.pipeline_id:
            continue
        if (
            marker.get("original_pipeline_id") != pipeline_id
            or marker.get("status") != "passed"
        ):
            raise StateError("cleanup newer create marker identity differs")
        native = api.request("GET", f"/pipelines/{pipeline_id}", deadline=deadline).data
        if (
            not isinstance(native, Mapping)
            or not isinstance(native.get("ref"), str)
            or not native["ref"]
            or not _deployment_source(api, native, deadline)
        ):
            raise StateError("cleanup newer create native identity differs")
        candidate = replace(
            original,
            pipeline_id=pipeline_id,
            ref=native["ref"],
            source_sha=marker["source_sha"],
            submitted_sha256=marker["submitted_sha256"],
        )
        pipeline, jobs = native_pipeline(api, candidate, deadline)
        document, _variables = _native_request(
            api, pipeline, original.project, deadline
        )
        if (
            document is None
            or document.action != "create"
            or document.submitted_sha256 != candidate.submitted_sha256
        ):
            raise StateError("cleanup newer create native caller differs")
        cluster = decode_json(document.submitted_document)["cluster"]
        if cluster["name"] + "." + cluster["baseDomain"] != original.fqdn:
            raise StateError("cleanup newer create cluster differs")

        _job, arm = _native_job_artifact(
            api,
            jobs,
            CLEANUP_ARM_JOB,
            ARM_RECEIPT_FILE,
            deadline,
            statuses=(PipelineStatus.SUCCESS,),
        )
        if not _contains(
            arm,
            {
                "action": "create",
                "status": "passed",
                "cluster": original.fqdn,
                "pipeline_id": pipeline_id,
                "source_sha": candidate.source_sha,
                "submitted_sha256": candidate.submitted_sha256,
                "job_uid": marker["supervisor_uid"],
            },
        ):
            raise StateError("cleanup newer create native arm differs")
        producers = [
            job for job in jobs if job.get("name") in (ALLOCATION_JOB, DNS_JOB)
        ]
        if not producers or any(
            job.get("started_at") is not None
            or job.get("downstream_pipeline") is not None
            or job.get("status")
            not in (
                PipelineStatus.CREATED,
                PipelineStatus.SKIPPED,
                PipelineStatus.MANUAL,
            )
            for job in producers
        ):
            raise StateError("cleanup recovery found newer same-cluster provisioning")


def _historical_worker_absence(
    session: WorkspaceSession,
    identity: SupervisorInput,
    arm: Mapping[str, object],
) -> None:
    """Independently verify absence of the original supervisor's resources."""
    name = supervisor_name(identity.project_path, str(identity.pipeline_id))
    if arm.get("job_name") != name or arm.get("secret_name") != name + "-input":
        raise StateError("cleanup original worker locator differs")
    owned = OwnedJobs(
        session.config.namespace,
        {RUN_LABEL: str(identity.pipeline_id), OWNER_LABEL: SUPERVISOR_OWNER},
        session,
        error_type=StateError,
    )
    if (
        session.get("job", name, optional=True) is not None
        or owned.job_pods(OwnedJob(name, identity.supervisor_uid, SUPERVISOR_OWNER))
        or session.get("secret", name + "-input", optional=True) is not None
    ):
        raise StateError("cleanup original worker resources are still present")
    source = identity.workspace_root / ".state-qualification" / name / "source"
    if (
        arm.get("source_root") != str(source)
        or source.parent.is_symlink()
        or (source.is_symlink() or source.exists())
    ):
        raise StateError("cleanup original worker source remains or differs")


def _historical_recovery_evidence(
    api: GitLabProjectApi,
    identity: SupervisorInput,
    jobs: tuple[Mapping[str, object], ...],
    arm: Mapping[str, object],
    previous: SupervisorInput,
    deadline: float,
) -> None:
    """Bind the stopped original collector to the failed delete and absence proof."""
    from scripts.lib.ipam.allocation import never_started_absence

    _collector_job, collector = _native_job_artifact(
        api,
        jobs,
        CLEANUP_JOB,
        COLLECTED_RESULT_FILE,
        deadline,
        statuses=(PipelineStatus.FAILED,),
    )
    outcome = collector.get("supervisor")
    if (
        collector.get("status") != "failed"
        or collector.get("remaining_resources") != []
        or any(
            collector.get(key) != arm.get(key)
            for key in (
                "cluster",
                "source_sha",
                "submitted_sha256",
                "pipeline_id",
                "job_name",
                "job_uid",
                "secret_name",
                "input_object_uid",
                "source_root",
                "source_digest",
                "run_directory",
                "workspace_root",
                "state_project_id",
                "state_ref",
                "preexisting_state_commit",
            )
        )
        or not isinstance(outcome, Mapping)
        or outcome.get("status") != "failed"
        or outcome.get("outcome") != CleanupOutcome.FAILED
        or outcome.get("original_pipeline_id") != identity.pipeline_id
        or outcome.get("supervisor_uid") != identity.supervisor_uid
        or outcome.get("cluster") != identity.fqdn
        or outcome.get("source_sha") != identity.source_sha
        or outcome.get("submitted_sha256") != identity.submitted_sha256
        or outcome.get("cleanup_pipeline_id") != previous.pipeline_id
        or outcome.get("cleanup_source_sha") != previous.source_sha
    ):
        raise StateError("cleanup collector or failed delete authority differs")
    pipeline, delete_jobs = native_pipeline(api, previous, deadline)
    if (
        pipeline.get("status") != PipelineStatus.FAILED
        or any(
            job.get("name") in DELETE_PRODUCERS
            and job.get("status") not in TERMINAL_STATES
            for job in delete_jobs
        )
        or not dns_producers_quiescent(
            api, previous, delete_jobs, deadline, action="delete-a", historical=True
        )
    ):
        raise StateError("cleanup prior delete is not stopped and failed")
    destroy_job, deletion = _native_job_artifact(
        api,
        delete_jobs,
        DESTROY_JOB,
        PurePosixPath(DELETION_RECEIPT).name,
        deadline,
        statuses=(PipelineStatus.SUCCESS, PipelineStatus.FAILED),
        artifact_directory=str(PurePosixPath(DELETION_RECEIPT).parent),
    )
    proof = deletion.get("deletionObservation")
    if (
        deletion.get("status") != "passed"
        or deletion.get("action") != "delete"
        or deletion.get("project_id") != identity.project_id
        or deletion.get("cluster") != identity.fqdn
        or deletion.get("pipeline_id") != previous.pipeline_id
        or deletion.get("job_id") != destroy_job["id"]
        or deletion.get("source_sha") != previous.source_sha
        or deletion.get("submitted_sha256") != identity.submitted_sha256
        or not isinstance(proof, Mapping)
        or not never_started_absence(proof)
        or proof.get("originalPipelineId") != identity.pipeline_id
        or proof.get("originalSourceCommit") != identity.source_sha
        or proof.get("originalSupervisorUID") != identity.supervisor_uid
    ):
        raise StateError("cleanup prior pre-install absence receipt differs")


def _require_recovery_holder(
    api: GitLabProjectApi,
    session: WorkspaceSession,
    current: SupervisorInput,
    *,
    deadline: float,
    resume: int,
    original_uid: str,
    image_digest: str,
) -> Mapping[str, object]:
    """Read the current arm and running owner, distinct from historical authority."""
    pipeline_id = current.pipeline_id
    pipeline, jobs = native_pipeline(api, current, deadline)
    if not _deployment_source(api, pipeline, deadline):
        raise StateError("cleanup current recovery source differs")
    _job, arm = _native_job_artifact(
        api,
        jobs,
        CLEANUP_ARM_JOB,
        ARM_RECEIPT_FILE,
        deadline,
        statuses=(PipelineStatus.SUCCESS,),
    )
    name = supervisor_name(current.project_path, str(pipeline_id))
    uid = arm.get("job_uid")
    if (
        arm.get("status") != "passed"
        or arm.get("action") != "delete"
        or arm.get("cluster") != current.fqdn
        or arm.get("source_sha") != current.source_sha
        or arm.get("submitted_sha256") != current.submitted_sha256
        or arm.get("pipeline_id") != pipeline_id
        or arm.get(RESUME_PIPELINE_INPUT) != resume
        or arm.get("job_name") != name
        or not isinstance(uid, str)
        or not uid
        or uid == original_uid
    ):
        raise StateError("cleanup current recovery arm differs")
    run_directory = current.workspace_root / SUPERVISOR_DIRECTORY / str(pipeline_id)
    if arm.get("run_directory") != str(run_directory) or run_directory.is_symlink():
        raise StateError("cleanup current recovery evidence directory differs")
    marker = run_directory / ARMED_FILE
    if marker.is_symlink() or not marker.is_file():
        raise StateError("cleanup current recovery marker is unavailable or unsafe")
    ready = decode_json(marker.read_bytes())
    if (
        ready.get("status") != "passed"
        or ready.get("supervisor_uid") != uid
        or ready.get("original_pipeline_id") != pipeline_id
        or ready.get("cluster") != current.fqdn
        or ready.get("source_sha") != current.source_sha
        or ready.get("submitted_sha256") != current.submitted_sha256
        or ready.get(RESUME_PIPELINE_INPUT) != resume
    ):
        raise StateError("cleanup current recovery holder never acquired exclusion")
    owned = OwnedJobs(
        session.config.namespace,
        {RUN_LABEL: str(pipeline_id), OWNER_LABEL: SUPERVISOR_OWNER},
        session,
        error_type=StateError,
    )
    _job, pod = owned.observe(OwnedJob(name, uid, SUPERVISOR_OWNER))
    if pod is None or "running" not in owned.container_status(
        pod, image_digest=image_digest, container="probe"
    ).get("state", {}):
        raise StateError("cleanup current recovery holder is no longer running")
    return pipeline


def _caller_identity(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    request: RequestDocument,
    fqdn: str,
    mount: Path,
) -> SupervisorInput:
    """Bind native caller reads to the existing project, ref and workspace."""
    project = project_name(arguments.root)
    token = Path(required_env(environment, "STATE_WRITE_AUTH_FILE")).read_text().strip()
    return SupervisorInput(
        root=arguments.root,
        project=project,
        api_origin=required_env(environment, "CI_API_V4_URL"),
        project_id=int(required_env(environment, "CI_PROJECT_ID")),
        project_path=required_env(environment, "CI_PROJECT_PATH"),
        project_url=required_env(environment, "CI_PROJECT_URL"),
        ref=required_env(environment, "CI_COMMIT_REF_NAME"),
        source_sha=request.source_sha,
        pipeline_id=int(required_env(environment, "CI_PIPELINE_ID")),
        submitted_document=request.submitted_document,
        submitted_sha256=request.submitted_sha256,
        fqdn=fqdn,
        supervisor_uid="",
        token=token,
        create_deadline_epoch=0,
        output=arguments.output,
        workspace_root=mount,
        dns_ttl=arguments.ttl,
        preexisting_state_commit="absent",
        source_digest="",
        state_project_id=arguments.state_project_id,
        state_ref=required_env(environment, STATE_REF_VARIABLE),
        shutdown_grace_seconds=0,
        limits=OperationLimits.from_environment(environment, project),
        preview_timeout_seconds=required_positive_integer(
            environment, ci_key(project, "PREVIEW_TIMEOUT_SECONDS")
        ),
    )


def reject_conflicting_recovery(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    request: RequestDocument,
    fqdn: str,
    mount: Path,
    deadline: float,
) -> None:
    """Prevent ordinary deletion from racing a resumed same-FQDN delete.

    :param arguments: Existing lifecycle and workspace selection.
    :param environment: Current authenticated native caller environment.
    :param request: Current validated caller transport.
    :param fqdn: Exact caller cluster selected by the deletion.
    :param mount: Verified original workspace mount.
    :param deadline: Existing operation deadline for every native read.
    :raises StateError: An unfinished recovery for the same cluster exists.
    """
    identity = _caller_identity(arguments, environment, request, fqdn, mount)
    api = GitLabProjectApi(identity.api_origin, identity.project_id, identity.token)
    reject_unfinished_recovery(api, identity, deadline)


def _original_authority_keys(project: str) -> tuple[str, ...]:
    """Select the native automatic-delete link to the original create."""
    return tuple(
        ci_key(project, suffix)
        for suffix in (
            PARENT_PIPELINE_SUFFIX,
            PARENT_SOURCE_SUFFIX,
            SUPERVISOR_UID_SUFFIX,
        )
    )


def failed_delete_authority(
    api: GitLabProjectApi,
    project: str,
    request: RequestDocument,
    pipeline_id: int,
    resume: int,
    deadline: float,
) -> tuple[str, str, tuple[str, ...]]:
    """Bind the selected native failed delete and its historical ref to the caller.

    :param api: Deployment project API owner.
    :param project: Project name that selects the cleanup variables.
    :param request: Current recovery delete request.
    :param pipeline_id: Current recovery pipeline; the failed delete precedes it.
    :param resume: Failed delete pipeline ID, an API pipeline or its admitted worker.
    :param deadline: Existing operation deadline.
    :returns: Failed delete ref, its source SHA, and its original authority values.
    :raises StateError: The failed delete identity or request differs.
    """
    from .cluster_admission_route import api_origin_pipeline

    if resume >= pipeline_id:
        raise StateError("cleanup recovery must select an earlier failed delete")
    previous = api.request("GET", f"/pipelines/{resume}", deadline=deadline).data
    if (
        not isinstance(previous, Mapping)
        or previous.get("id") != resume
        or previous.get("project_id") != api.project_id
        or previous.get("status") != PipelineStatus.FAILED
        or not api_origin_pipeline(api, previous, deadline)
        or not isinstance(previous.get("ref"), str)
        or not previous["ref"]
    ):
        raise StateError("cleanup failed delete native identity differs")
    prior, selected = _native_request(api, previous, project, deadline)
    if (
        prior is None
        or prior.action != Action.DELETE
        or prior.submitted_sha256 != request.submitted_sha256
        or prior.submitted_document != request.submitted_document
    ):
        raise StateError("cleanup failed delete caller differs")
    original = tuple(selected.get(key, "") for key in _original_authority_keys(project))
    return previous["ref"], prior.source_sha, original


def original_create_authority(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    *,
    mount: Path,
    deadline: float,
    arming: bool = False,
) -> Mapping[str, object] | None:
    """Authenticate original and current authority for a confirmed delete."""
    from .cluster_lifecycle import caller

    project = project_name(arguments.root)
    resume = resume_pipeline_id(arguments.root, environment)
    forwarded = tuple(
        environment.get(key, "") for key in _original_authority_keys(project)
    )
    if resume is None and not any(forwarded):
        return None
    request, submitted = caller(arguments.root, environment)
    if request.action != "delete":
        raise StateError("cleanup original authority requires confirmed deletion")
    fqdn = submitted["cluster"]["name"] + "." + submitted["cluster"]["baseDomain"]
    current = _caller_identity(arguments, environment, request, fqdn, mount)
    api = GitLabProjectApi(current.api_origin, current.project_id, current.token)
    historical_ref = current.ref
    previous_sha = None
    if resume is not None:
        if environment.get("CI_COMMIT_REF_PROTECTED") != "true":
            raise StateError("cleanup recovery requires a protected new delete")
        historical_ref, previous_sha, historical = failed_delete_authority(
            api, project, request, current.pipeline_id, resume, deadline
        )
        if any(forwarded) and forwarded != historical:
            raise StateError("cleanup forwarded original authority differs")
        forwarded = historical
    if not all(forwarded):
        raise StateError("cleanup original authority is incomplete")
    parent_id, source, supervisor_uid = forwarded
    original_pipeline = _positive_pipeline_id(parent_id)
    if resume is not None and original_pipeline >= resume:
        raise StateError("cleanup original and prior delete pipeline order differs")
    identity = replace(
        current,
        ref=historical_ref,
        source_sha=source,
        pipeline_id=original_pipeline,
        supervisor_uid=supervisor_uid,
    )
    parent, jobs = native_pipeline(api, identity, deadline)
    _arm_job, arm = _native_job_artifact(
        api,
        jobs,
        CLEANUP_ARM_JOB,
        ARM_RECEIPT_FILE,
        deadline,
        statuses=(PipelineStatus.SUCCESS,),
        required=resume is not None,
    )
    if (
        arm.get("status") != "passed"
        or arm.get("cluster") != fqdn
        or arm.get("source_sha") != source
        or arm.get("submitted_sha256") != request.submitted_sha256
        or arm.get("pipeline_id") != identity.pipeline_id
        or arm.get("job_uid") != supervisor_uid
        or arm.get("preexisting_state_commit") != "absent"
    ):
        raise StateError("cleanup original arm artifact identity differs")
    if (
        arm.get("state_project_id") != identity.state_project_id
        or arm.get("state_ref") != identity.state_ref
    ):
        raise StateError("cleanup original state authority differs")
    if resume is not None and (
        arm.get("action") != "create" or arm.get("workspace_root") != str(mount)
    ):
        raise StateError("cleanup historical storage or caller action differs")
    identity = replace(
        identity,
        source_digest=arm["source_digest"],
        shutdown_grace_seconds=arm["shutdown_grace_seconds"],
    )
    session = arguments.workspace_session
    never_started = _installer_never_started(api, identity, jobs, deadline)
    if resume is None:
        owned = OwnedJobs(
            session.config.namespace,
            {RUN_LABEL: parent_id, OWNER_LABEL: SUPERVISOR_OWNER},
            session,
            error_type=StateError,
        )
        worker = session.get("job", arm["job_name"])
        owned.require_owner(worker, supervisor_uid)
    else:
        original, _variables = _native_request(api, parent, project, deadline)
        if (
            parent.get("status") != PipelineStatus.FAILED
            or not _deployment_source(api, parent, deadline)
            or original is None
            or original.action != "create"
            or original.submitted_sha256 != request.submitted_sha256
            or original.submitted_document != request.submitted_document
            or not never_started
            or previous_sha is None
        ):
            raise StateError("cleanup original create never-started authority differs")
        prior = replace(identity, pipeline_id=resume, source_sha=previous_sha)
        _historical_recovery_evidence(api, identity, jobs, arm, prior, deadline)
        _historical_worker_absence(session, identity, arm)
        if not arming:
            image = required_env(environment, "TOOLBOX_CANDIDATE_IMAGE")
            current_pipeline = _require_recovery_holder(
                api,
                session,
                current,
                deadline=deadline,
                resume=resume,
                original_uid=supervisor_uid,
                image_digest=image.rsplit("@", 1)[-1],
            )
            reject_competing_cluster_requests(
                api,
                project=project,
                pipeline_id=current.pipeline_id,
                native=current_pipeline,
                fqdn=fqdn,
                deadline=deadline,
            )
            _reject_newer_armed_create(api, identity, deadline)
    if any(
        job.get("name") in MUTATING_PRODUCERS and job.get("status") in ACTIVE_STATES
        for job in jobs
    ) or not dns_producers_quiescent(
        api, identity, jobs, deadline, historical=resume is not None
    ):
        raise StateError("cleanup original producers are still active")
    if verified_health(api, identity, jobs, deadline, delete_authority=True):
        raise StateError(
            "cleanup cannot delete an independently healthy original cluster"
        )
    return {
        "originalPipelineId": identity.pipeline_id,
        "originalSourceCommit": source,
        "originalSupervisorUID": supervisor_uid,
        "originalNativeAuthorityVerified": True,
        "installerNeverStarted": never_started,
    }


def verify_never_started_absence(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    *,
    context: Mapping[str, object],
    resolved: Mapping[str, object],
    repository: StateRepository,
    mount: Path,
    deadline: float,
) -> Mapping[str, object]:
    """Prove a stopped pre-installer request has no candidate provider assets.

    No infrastructure ID is manufactured. The existing complete Prism-list owner
    performs both reads; any cluster-name ownership candidate prevents retirement.

    :param arguments: Existing command, native session and diagnostics owner.
    :param environment: Current confirmed-delete native identity.
    :param context: Current deletion context bound to the original caller.
    :param resolved: Validated original infrastructure inputs.
    :param repository: Existing state-repository owner.
    :param mount: Independently verified original workspace mount.
    :param deadline: Separate deletion deadline.
    :returns: Distinct early-absence proof without full-destroy or infrastructure ID.
    :raises StateError: Original authority, state absence or provider absence fails.
    """
    from nutanix_prism_common import ResourceKind

    from scripts.lib.bookkeeper import Operation, cluster_book
    from scripts.lib.http_api import decode_json as decode_prism_json

    from .cluster_lifecycle import observed_command
    from .cluster_observation import INSTALLER_CLUSTER_CATEGORY, _object, _records

    authority = original_create_authority(
        arguments, environment, mount=mount, deadline=deadline
    )
    if authority is None or authority["installerNeverStarted"] is not True:
        raise StateError("early cleanup lacks original never-started native authority")
    directory = mount / "clusters" / context["cluster"]
    if repository.read(context["cluster"]) is not None or any(
        (directory / name).exists()
        for name in (INSTALLER_METADATA_FILE, RETAINED_IDENTITY_FILE)
    ):
        raise StateError("early cleanup original installer state is present")
    if resume_pipeline_id(arguments.root, environment) is not None:
        installer_state = directory / ".openshift_install_state.json"
        native_state = (
            directory,
            installer_state,
            directory / INSTALLER_METADATA_FILE,
            directory / RETAINED_IDENTITY_FILE,
        )
        if any(path.is_symlink() for path in native_state) or installer_state.exists():
            raise StateError("cleanup recovery found original native installer state")
        entries = cluster_book(arguments.root, repository).read(context["cluster"])
        if any(
            entry.operation == Operation.DEPLOY
            and int(entry.pipeline_id) > authority["originalPipelineId"]
            for entry in entries
        ):
            raise StateError("cleanup recovery found a newer original generation")
    name = resolved["cluster"]["name"]
    for kind in (ResourceKind.VM, ResourceKind.IMAGE):
        response = observed_command(
            arguments,
            (
                "bash",
                "-c",
                'source "$1"; input=$(cat); ocp_nutanix_prism_list "$input" "$2"',
                "early-provider-absence",
                str(arguments.root / INSTALLER_SHELL_LIBRARY),
                kind.value,
            ),
            input_text=json.dumps(resolved),
            timeout=max(1, int(deadline - time.monotonic())),
        )
        collection = decode_prism_json(response.stdout.encode("utf-8"))
        for entity in _records(collection.get("entities"), "early-provider"):
            metadata = _object(entity.get("metadata"), "early-provider")
            status = _object(entity.get("status") or {}, "early-provider")
            spec = _object(entity.get("spec") or {}, "early-provider")
            observed_name = (
                status.get("name") or spec.get("name") or metadata.get("name")
            )
            category = _object(metadata.get("categories") or {}, "early-provider").get(
                INSTALLER_CLUSTER_CATEGORY, ""
            )
            if not isinstance(observed_name, str) or not isinstance(category, str):
                raise StateError("early provider ownership candidate is incomplete")
            if any(
                value == name or value.startswith(name + "-")
                for value in (observed_name, category)
            ):
                raise StateError(
                    "early cleanup found a possible original provider resource"
                )
    return {
        **authority,
        "proofType": "installer-never-started",
        "originalStateAbsent": True,
        "originalMetadataAbsent": True,
        "completeVMListRequired": True,
        "completeImageListRequired": True,
        "observedCandidateVMCount": 0,
        "observedCandidateImageCount": 0,
    }


def checkpoint_cleanup_inventory(
    repository: StateRepository,
    snapshot: StateSnapshot,
    *,
    mount: Path,
    storage: StorageIdentity,
    identity: Mapping[str, object] | None = None,
    expected_files: Sequence[Mapping[str, object]] | None = None,
) -> StateSnapshot:
    """Checkpoint known cleanup output through the existing inventory CAS owner.

    The lifecycle holds the original operation lock and verifies the predecessor
    before its own mutation. Original run and operation accounting remain
    unchanged; only complete directory inventory and predecessor advance. The
    asset identity changes only when bind_installer_infrastructure passes the
    retained identity with its infrastructure ID bound; the backend accepts only
    that null-to-bound change.

    :param repository: Existing original state backend.
    :param snapshot: Independently verified predecessor before cleanup writes.
    :param mount: Verified original workspace mount.
    :param storage: Verified unchanged PVC/PV identities.
    :param identity: Retained identity to record, the predecessor's when absent.
    :param expected_files: Inventory the caller already accepted; the checkpoint
        is refused before any write when the captured inventory differs.
    :returns: Exact independently read-back cleanup inventory checkpoint.
    """
    from .cluster_state.workspace import capture_manifest

    before = snapshot.manifest.document
    updated = capture_manifest(
        mount,
        before["workspace"]["relativeDirectory"],
        before["identity"] if identity is None else identity,
        storage,
        before["run"],
        generation=snapshot.manifest.generation + 1,
        previous_generation=snapshot.manifest.generation,
        previous_commit=snapshot.commit,
        dependencies=before["dependencies"],
        operation_result=before["operationResult"],
        operation=before.get("operation"),
        schema=repository.schema,
        spec_schema=repository.spec_schema,
    )
    if expected_files is not None and updated.document["workspace"]["files"] != list(
        expected_files
    ):
        raise StateError(
            f"{CLEANUP_INVENTORY_CHANGED}: "
            + inventory_differs_text(
                inventory_differences(
                    expected_files, updated.document["workspace"]["files"]
                )
            )
        )
    receipt = repository.checkpoint(updated, snapshot)
    observed = repository.read(snapshot.manifest.fqdn)
    if observed != receipt.snapshot:
        raise StateError(CLEANUP_INVENTORY_READBACK_DIFFERS)
    return observed


def _require_finished_writer(
    api: GitLabProjectApi, pipeline_id: str, job_id: str, deadline: float
) -> None:
    """Prove through the GitLab API that one possible writer job has finished.

    :raises StateError: The job is not this pipeline's or has not finished.
    """
    job = api.request("GET", f"/jobs/{job_id}", deadline=deadline).data
    owner = job.get("pipeline") if isinstance(job, Mapping) else None
    if not (
        isinstance(job, Mapping)
        and str(job.get("id")) == job_id
        and isinstance(owner, Mapping)
        and str(owner.get("id")) == pipeline_id
        and job.get("status") in TERMINAL_STATES
    ):
        raise StateError(
            f"{SCHEDULED_WRITER_UNFINISHED}: pipeline {pipeline_id} job {job_id}"
        )


def record_scheduled_appended_tail(
    repository: StateRepository,
    api: GitLabProjectApi,
    snapshot: StateSnapshot,
    latest: BookEntry,
    stopped: InventoryDiffers,
    *,
    workspace_root: Path,
    storage: StorageIdentity,
    deadline: float,
) -> StateSnapshot:
    """Record the tail a finished writer appended after the last checkpoint.

    A destroy stopped after checkpoint_cleanup_inventory can grow the installer
    log and add evidence files after its last checkpoint landed. When every
    difference is such a tail (appended_inventory_refusal), this records the
    current directory as a new generation with read-back.

    No writer can still be appending when the tail is recorded:

    - the job the generation's run names and the job of the cluster's newest
      book entry are proven finished through the GitLab API;
    - every native job of the original pipeline, its cluster.cleanup
      collector included, is terminal: verify_scheduled_original_attempt
      refuses any that is still active before verify_workspace can refuse the
      inventory, and the pipeline itself is in FAILED_STATES;
    - no other process holds the directory's operation_lock, because the
      caller holds that non-blocking flock for the whole call;
    - a delete that starts after the book was read is refused, because the
      caller checks the generation unchanged under that lock.

    :param repository: Existing original state backend.
    :param api: Authoritative service project transport.
    :param snapshot: Original generation verified unchanged under the lock.
    :param latest: Newest book entry of the cluster.
    :param stopped: verify_workspace's inventory refusal.
    :param workspace_root: Selected original retained workspace mount.
    :param storage: Independently observed PVC and PV identities.
    :param deadline: Absolute provider pass deadline.
    :returns: The read-back generation recording the appended tail.
    :raises StateError: stopped when nothing differs, the refused path and
        reason when a difference is more than an appended tail, or a writer
        that is not proven finished.
    """
    workspace = snapshot.manifest.document["workspace"]
    directory = retained_directory(workspace_root, workspace, storage)
    observed = list(inventory_directory(directory))
    differences = inventory_differences(workspace["files"], observed)
    if not differences:
        raise stopped
    refusal = appended_inventory_refusal(
        directory, workspace["files"], observed, differences
    )
    if refusal is not None:
        path, reason = refusal
        raise StateError(f"{stopped}: {path} ({reason})") from stopped
    run = snapshot.manifest.document["run"]
    writers = {
        (str(run["pipelineID"]), str(run["jobID"])),
        (latest.pipeline_id, latest.job_id),
    }
    try:
        for pipeline_id, job_id in sorted(writers):
            _require_finished_writer(api, pipeline_id, job_id, deadline)
    except StateError as unfinished:
        raise unfinished from stopped
    return checkpoint_cleanup_inventory(
        repository,
        snapshot,
        mount=workspace_root,
        storage=storage,
        expected_files=observed,
    )


def bind_installer_infrastructure(
    arguments: argparse.Namespace,
    repository: StateRepository,
    snapshot: StateSnapshot,
    *,
    directory: Path,
    mount: Path,
    storage: StorageIdentity,
    deadline: float,
) -> StateSnapshot:
    """Bind the installer-recorded infrastructure ID before any owned-VM read.

    A create stopped after openshift-install wrote metadata.json and before its
    own reconcile leaves the retained identity unbound, and every owned-VM read
    requires that ID. The existing shell owner binds the retained file from
    metadata.json and refuses a contradiction; the existing inventory checkpoint
    then records the same identity in the manifest.

    :param arguments: Existing native command and sanitized diagnostic owner.
    :param repository: Existing original state backend.
    :param snapshot: Predecessor verified against the directory under the lock.
    :param directory: Original installer directory verified against snapshot.
    :param mount: Verified original workspace mount.
    :param storage: Verified unchanged PVC/PV identities.
    :param deadline: One separate deletion monotonic deadline.
    :returns: snapshot unchanged when its ID is bound or metadata.json records
        none, otherwise the read-back checkpoint with the bound identity.
    :raises RuntimeError: The shell owner refuses the metadata identity.
    :raises StateError: The deadline is spent before the retained file is
        rewritten, or the checkpoint or its read-back fails.
    """
    if snapshot.manifest.document["identity"]["infrastructureID"] is not None:
        return snapshot
    if not installer_metadata_identity(directory)[1]:
        return snapshot
    from .cluster_lifecycle import observed_command

    remaining = int(deadline - time.monotonic())
    if remaining <= 0:
        raise StateError(BIND_DEADLINE_EXHAUSTED)
    observed_command(
        arguments,
        (
            "bash",
            "-c",
            INFRASTRUCTURE_BIND_SCRIPT,
            "cleanup-bind-infrastructure",
            str(arguments.root / INSTALLER_SHELL_LIBRARY),
            str(directory),
        ),
        timeout=remaining,
    )
    return checkpoint_cleanup_inventory(
        repository,
        snapshot,
        mount=mount,
        storage=storage,
        identity=decode_json((directory / RETAINED_IDENTITY_FILE).read_bytes()),
    )


def bounded_cleanup_command(arguments, deadline, command, **options):
    """Charge each shared DHCP command to the unchanged deletion deadline.

    :param arguments: Existing sanitized native diagnostics owner.
    :param deadline: One separate deletion monotonic deadline.
    :param command: Native argument vector supplied by the existing DHCP adapter.
    :param options: Existing bounded process options, including private stdin.
    :returns: Existing native command result.
    :raises StateError: The deletion budget is already exhausted.
    """
    from scripts.lib.dhcp.dhcp_access import COMMAND_TIMEOUT_SECONDS

    from .cluster_lifecycle import observed_command

    remaining = int(deadline - time.monotonic())
    if remaining <= 0:
        raise StateError("DHCP cleanup deadline exhausted")
    return observed_command(
        arguments,
        command,
        **{
            **options,
            "timeout": min(options.get("timeout", COMMAND_TIMEOUT_SECONDS), remaining),
        },
    )


def original_owned_vm_observations(
    directory: Path,
    retained: Mapping[str, object],
    current: list[Mapping[str, object]],
    *,
    original_run_id: str | None,
) -> list[Mapping[str, object]]:
    """Include already-retired bootstrap NICs from verified installer observations.

    :param directory: Original directory verified against its retained inventory.
    :param retained: Exact selected original infrastructure identity.
    :param current: Independently validated current original-owned VM set.
    :param original_run_id: Original run from the independently read manifest.
    :returns: Stable union of observed original VM/NIC identities and endpoints.
    :raises StateError: Historical run, infrastructure or NIC ownership conflicts.
    """
    from .cluster_observation import _timestamp, validate_owned_vm_observations

    runs = {original_run_id} if original_run_id else set()
    completed = directory / "evidence/installer-create-completion.json"
    if completed.exists():
        receipt = decode_json(completed.read_bytes())
        if (
            receipt.get("gate") != "installer.create.completed"
            or receipt.get("status") != "passed"
            or receipt.get("nativeCreateCompleted") is not True
            or receipt.get("infrastructureID") != retained["infrastructureID"]
            or not isinstance(receipt.get("runID"), str)
            or not receipt["runID"]
        ):
            raise StateError("original installer completion authority differs")
        runs.add(receipt["runID"])
    selected = {vm["uuid"]: copy.deepcopy(vm) for vm in current}
    for phase in PrismInstallPhase:
        path = directory / phase.evidence
        if not path.exists():
            continue
        observation = decode_json(path.read_bytes())
        if (
            observation.get("runID") not in runs
            or observation.get("infrastructureID") != retained["infrastructureID"]
        ):
            raise StateError("historical installer Prism authority differs")
        _timestamp(observation.get("observedAt"), "historical-prism")
        observed = validate_owned_vm_observations(observation.get("vms"), retained)
        for vm in observed:
            original = selected.get(vm["uuid"])
            if original is None:
                selected[vm["uuid"]] = copy.deepcopy(vm)
                continue
            if original["name"] != vm["name"] or original["category"] != vm["category"]:
                raise StateError("historical original VM identity conflicts")
            old_nics = {
                (nic["mac_address"], nic["subnet_reference"]["uuid"]): nic
                for nic in original["nics"]
            }
            new_nics = {
                (nic["mac_address"], nic["subnet_reference"]["uuid"]): nic
                for nic in vm["nics"]
            }
            if old_nics.keys() != new_nics.keys():
                raise StateError("historical original NIC identity conflicts")
            for identity, nic in old_nics.items():
                addresses = {
                    endpoint["ip"]
                    for observed_nic in (nic, new_nics[identity])
                    for endpoint in observed_nic.get("ip_endpoint_list", [])
                }
                nic["ip_endpoint_list"] = [
                    {"ip": address} for address in sorted(addresses)
                ]
    return validate_owned_vm_observations(list(selected.values()), retained)


def capture_owned_dhcp(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    *,
    resolved: Mapping[str, object],
    directory: Path,
    deadline: float,
    original_run_id: str | None,
) -> LeaseCapture:
    """Capture original owned MACs once, or restore their verified prior evidence.

    :param arguments: Existing native command and sanitized diagnostic owner.
    :param environment: Current dedicated DHCP CI bindings.
    :param resolved: Validated original infrastructure inputs.
    :param directory: Original installer directory already verified under exclusion.
    :param deadline: One separate deletion deadline.
    :param original_run_id: Original run from the independently verified manifest.
    :returns: Strict DHCP capture with no added reservation or worker policy.
    """
    from scripts.lib.dhcp.dhcp_access import (
        DHCP_LEASE_FILE,
        access_from_environment,
        preflight_from,
    )
    from scripts.lib.dhcp.dhcp_cleanup import (
        LeaseCapture,
        OwnedNic,
        capture_leases,
        check_release_tool,
    )

    from .cluster_lifecycle import observed_command, write_json
    from .cluster_observation import validate_owned_vm_observations

    retained = decode_json((directory / RETAINED_IDENTITY_FILE).read_bytes())
    response = observed_command(
        arguments,
        (
            "bash",
            "-c",
            'source "$1"; input=$(cat); ' + OWNED_VM_READ_FUNCTION + ' "$input" "$2"',
            "cleanup-owned-nics",
            str(arguments.root / INSTALLER_SHELL_LIBRARY),
            str(directory),
        ),
        input_text=json.dumps(resolved),
        timeout=max(1, int(deadline - time.monotonic())),
    )
    current = validate_owned_vm_observations(decode_json(response.stdout), retained)
    path = directory / DHCP_CAPTURE_FILE
    previous = decode_json(path.read_bytes()) if path.exists() else None
    original = (
        validate_owned_vm_observations(previous["ownedVMs"], retained)
        if previous
        else original_owned_vm_observations(
            directory, retained, current, original_run_id=original_run_id
        )
    )
    if previous is not None and previous.get("originalIdentity") != retained:
        raise StateError("retained DHCP original identity differs")
    original_by_id = {vm["uuid"]: vm for vm in original}

    def nic_identities(vm):
        return {
            (nic["mac_address"], nic["subnet_reference"]["uuid"]) for nic in vm["nics"]
        }

    if any(
        vm["uuid"] not in original_by_id
        or nic_identities(vm) != nic_identities(original_by_id[vm["uuid"]])
        for vm in current
    ):
        raise StateError("cleanup cannot expand the original VM or NIC selection")
    nics = tuple(
        OwnedNic(
            vm["uuid"],
            nic["mac_address"],
            tuple(endpoint["ip"] for endpoint in nic.get("ip_endpoint_list", [])),
        )
        for vm in original
        for nic in vm["nics"]
        if nic["subnet_reference"]["uuid"] == retained["subnetUUID"]
    )
    if previous is not None:
        return LeaseCapture.from_dict(previous["leases"], nics=nics)
    project = project_name(arguments.root)
    access = access_from_environment(environment, project)
    preflight = preflight_from(environment, project, resolved)
    execute = partial(bounded_cleanup_command, arguments, deadline)
    check_release_tool(access, execute=execute)
    capture = capture_leases(
        access,
        config_file=preflight.config_file,
        lease_file=required_env(environment, ci_key(project, DHCP_LEASE_FILE)),
        vlan=preflight.vlan,
        nics=nics,
        execute=execute,
    )
    write_json(
        path,
        {
            "originalIdentity": retained,
            "ownedVMs": original,
            "leases": capture.to_dict(),
        },
    )
    return capture


def release_owned_dhcp(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    capture: LeaseCapture,
    *,
    provider_absence: Mapping[str, object],
    deadline: float,
) -> Mapping[str, object]:
    """Release captured tuples only after independently verified provider absence.

    :param arguments: Existing command and sanitized diagnostic owner.
    :param environment: Current dedicated DHCP access bindings.
    :param capture: Original exact lease identities, never newly expanded targets.
    :param provider_absence: Fresh full original VM/image absence observation.
    :param deadline: One separate cleanup deadline for all SSH calls.
    :returns: Fresh DHCP cleanup evidence, including preserved unrelated state.
    :raises StateError: Provider absence or DHCP release/read-back is incomplete.
    """
    from scripts.lib.dhcp.dhcp_access import access_from_environment
    from scripts.lib.dhcp.dhcp_cleanup import release_leases

    if (
        provider_absence.get("allInstallerOwnedResourceKindsVerified") is not True
        or provider_absence.get("observedOwnedVMCount") != 0
        or provider_absence.get("observedOwnedImageCount") != 0
        or not provider_absence.get("infrastructureID")
    ):
        raise StateError("DHCP release requires complete original provider absence")

    result = release_leases(
        access_from_environment(environment, project_name(arguments.root)),
        capture,
        execute=partial(bounded_cleanup_command, arguments, deadline),
    )
    document = result.to_dict()
    write_supervisor_receipt(arguments.output / "dhcp-cleanup.json", document)
    if not result.passed:
        raise StateError("original DHCP lease cleanup is incomplete")
    return document


def verify_never_started_dhcp(document: object) -> None:
    """Verify an empty DHCP capture and read-back without comparing lease hashes."""
    if (
        not isinstance(document, Mapping)
        or document.get("status") != "passed"
        or document.get("outcome") != "NO_OP"
        or document.get("released") != []
        or document.get("issues") != []
    ):
        raise StateError("early DHCP cleanup lacks a passed no-op observation")
    before = LeaseCapture.from_dict(document.get("before"), nics=())
    after = LeaseCapture.from_dict(document.get("after"), nics=())
    if (
        before.leases
        or before.issues
        or after.leases
        or after.issues
        or before.host != after.host
        or before.user != after.user
        or before.config_file != after.config_file
        or before.lease_file != after.lease_file
        or before.pool != after.pool
    ):
        raise StateError("early DHCP cleanup observation differs")


def cleanup_never_started_dhcp(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    *,
    resolved: Mapping[str, object],
    provider_absence: Mapping[str, object],
    deadline: float,
) -> Mapping[str, object]:
    """Read the dedicated DHCP server with no owned NICs after early absence."""
    from scripts.lib.dhcp.dhcp_access import (
        DHCP_LEASE_FILE,
        access_from_environment,
        preflight_from,
    )
    from scripts.lib.dhcp.dhcp_cleanup import capture_leases, release_leases
    from scripts.lib.ipam.allocation import never_started_absence

    if not never_started_absence(provider_absence):
        raise StateError("early DHCP cleanup requires verified pre-install absence")
    project = project_name(arguments.root)
    access = access_from_environment(environment, project)
    preflight = preflight_from(environment, project, resolved)
    execute = partial(bounded_cleanup_command, arguments, deadline)
    capture = capture_leases(
        access,
        config_file=preflight.config_file,
        lease_file=required_env(environment, ci_key(project, DHCP_LEASE_FILE)),
        vlan=preflight.vlan,
        nics=(),
        execute=execute,
    )
    if capture.nics or capture.leases or capture.issues:
        raise StateError("early DHCP cleanup selected an unexpected binding")
    document = release_leases(access, capture, execute=execute).to_dict()
    verify_never_started_dhcp(document)
    return document


def finish_failed_create(
    arguments: argparse.Namespace, environment: Mapping[str, str]
) -> None:
    """Retain failed-primary and cleanup evidence through the existing aggregate.

    Healthy creation continues through the unchanged strict live-allocation and
    credential-delivery path. Failed creation cannot become successful because its
    automatic cleanup passed; absent original inputs remain rejected evidence.

    :param arguments: Existing final lifecycle phase inputs and artifacts.
    :param environment: Actual original caller pipeline and source identity.
    :raises StateError: Original creation failed, after writing aggregate evidence.
    """
    from scripts.lib.project_config import read_yaml
    from scripts.lib.smoke.smoke_aggregate import aggregate_pipeline
    from scripts.lib.toolbox.toolbox_promotion import project_api

    from .cluster_lifecycle import (
        caller,
        configuration,
        lifecycle_required_jobs,
        write_json,
    )

    request, submitted = caller(arguments.root, environment)
    api = project_api(environment)
    pipeline_id = int(required_env(environment, "CI_PIPELINE_ID"))
    native = api.request(
        "GET", "/pipelines/" + str(pipeline_id), deadline=time.monotonic() + 30
    ).data
    if (
        native.get("id") != pipeline_id
        or native.get("project_id") != api.project_id
        or native.get("sha") != request.source_sha
    ):
        raise StateError("final create native pipeline identity differs")
    created = datetime.fromisoformat(native["created_at"])
    if created.tzinfo is None:
        raise StateError("final create native timestamp is not absolute")
    limits = OperationLimits.from_environment(environment, project_name(arguments.root))
    deadline_epoch = int(created.timestamp()) + 2 * limits.total_seconds
    deadline = time.monotonic() + deadline_epoch - time.time()
    jobs = api.collection(
        "/pipelines/" + str(pipeline_id) + "/jobs?include_retried=false",
        deadline=deadline,
    )
    names = (
        PREPARE_JOB,
        INSTALL_JOB,
        STATE_READBACK_JOB,
        CLEANUP_JOB,
    )
    primary = [
        {"job": name, "id": job["id"], "status": job.get("status")}
        for name in names
        for job in jobs
        if job.get("name") == name and job.get("status") != "success"
    ]
    if not primary:
        return
    primary.extend(
        {"job": job["name"], "id": job["id"], "status": job.get("status")}
        for job in api.collection(
            "/pipelines/" + str(pipeline_id) + "/bridges", deadline=deadline
        )
        if job.get("name") == DNS_JOB and job.get("status") in FAILED_STATES
    )
    context = {
        "cluster": submitted["cluster"]["name"]
        + "."
        + submitted["cluster"]["baseDomain"],
        "source_sha": request.source_sha,
        "submitted_sha256": request.submitted_sha256,
        "pipeline_id": pipeline_id,
        "run_id": str(pipeline_id),
        "deadline_epoch": deadline_epoch,
        "action": request.action,
    }
    _config, identity, _uid, _storage, mount = configuration(
        arguments.root, arguments, environment, context
    )
    required = lifecycle_required_jobs("create")
    installer = None
    if any(
        job.get("name") == INSTALL_JOB and job.get("status") == "success"
        for job in jobs
    ):
        installer = partial(
            _failed_create_installer_context,
            api,
            _OriginalPreparation(
                mount,
                context["cluster"],
                request.source_sha,
                request.submitted_sha256,
                pipeline_id,
            ),
            arguments.root,
            submitted,
            limits,
            deadline,
        )
    aggregate = aggregate_pipeline(
        api,
        read_yaml(arguments.root / "inventory/ci/smoke-tests.yaml"),
        pipeline_id=str(pipeline_id),
        commit=request.source_sha,
        standards_revision=identity.standards_revision,
        expected_runner_digest=required_env(
            environment, "K8S_DEPLOYER_TOOLBOX_BOOTSTRAP_IMAGE"
        ).rsplit("@", 1)[-1],
        required_jobs=required,
        output=arguments.output / "aggregate",
        installer=installer,
    )
    cleanup_path = arguments.output / COLLECTED_RESULT_FILE
    cleanup = decode_json(cleanup_path.read_bytes()) if cleanup_path.exists() else None
    write_json(
        arguments.output / "result.json",
        {
            **context,
            "status": "failed",
            "project_id": api.project_id,
            "job_id": int(required_env(environment, "CI_JOB_ID")),
            "primary_failures": primary,
            "cleanup": cleanup,
            "aggregate": {
                "status": aggregate.status,
                "required_jobs": required,
                "accepted_jobs": aggregate.job_count,
                "blocking_reasons": list(aggregate.blocking_reasons),
            },
        },
    )
    raise StateError(
        "original create failed; automatic cleanup evidence was aggregated"
    )


def main() -> int:
    """Run the independent worker using only its original arm inputs."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation", choices=("supervise",), required=True)
    parser.add_argument("--input-directory", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(RESUME_PIPELINE_FLAG, type=_positive_pipeline_id)
    arguments = parser.parse_args()
    identity = None
    exit_code = 0
    with recoverable_signals():
        try:
            identity = read_supervisor_input(
                arguments.input_directory,
                root=arguments.root,
                output=arguments.output,
            )
            identity = replace(
                identity, resume_pipeline_id=arguments.resume_pipeline_id
            )
            supervise(identity)
        except WORKER_FAILURES as error:
            # Private caller bytes, credentials and API bodies never enter logs.
            print("CLEANUP: failed (" + type(error).__name__ + ")", flush=True)
            exit_code = (
                error.code
                if isinstance(error, SystemExit)
                and type(error.code) is int
                and error.code != 0
                else 130
                if isinstance(error, KeyboardInterrupt)
                else 69
            )
            if identity is not None and not (identity.output / OUTCOME_FILE).exists():
                failure = supervisor_receipt(identity)
                failure["original_failure"] = (
                    "supervisor-interrupted"
                    if isinstance(error, (SystemExit, KeyboardInterrupt))
                    else type(error).__name__
                )
                if isinstance(error, (SystemExit, KeyboardInterrupt)):
                    failure["interruption"] = type(error).__name__
                try:
                    write_supervisor_receipt(identity.output / OUTCOME_FILE, failure)
                except STATE_FAILURES:
                    print("CLEANUP: failure evidence unavailable", flush=True)
        finally:
            if identity is not None:
                try:
                    with defer_recoverable_signals():
                        if (
                            identity.root.is_symlink()
                            or identity.root.parent.is_symlink()
                        ):
                            raise StateError("cleanup source ownership differs")
                        if identity.root.exists():
                            shutil.rmtree(identity.root)
                        if identity.root.parent.exists():
                            identity.root.parent.rmdir()
                except WORKER_FAILURES as error:
                    print(
                        "CLEANUP: source cleanup failed (" + type(error).__name__ + ")",
                        flush=True,
                    )
                    exit_code = exit_code or 69
                    try:
                        failed = decode_json(
                            (identity.output / OUTCOME_FILE).read_bytes()
                        )
                    except STATE_FAILURES:
                        failed = supervisor_receipt(identity)
                    failed.update(status="failed", outcome=CleanupOutcome.FAILED)
                    if isinstance(error, (SystemExit, KeyboardInterrupt)):
                        failed["interruption"] = type(error).__name__
                        exit_code = (
                            error.code
                            if isinstance(error, SystemExit)
                            and type(error.code) is int
                            and error.code != 0
                            else 130
                        )
                    if (
                        identity.root.exists()
                        or identity.root.parent.exists()
                        or identity.root.parent.is_symlink()
                    ):
                        failed["remaining_resources"] = [
                            *failed.get("remaining_resources", []),
                            "directory/" + identity.root.parent.name,
                        ]
                    try:
                        write_supervisor_receipt(identity.output / OUTCOME_FILE, failed)
                    except STATE_FAILURES:
                        print(
                            "CLEANUP: source failure evidence unavailable", flush=True
                        )
    return exit_code


def native_pipeline(
    api: GitLabProjectApi,
    identity: SupervisorInput | ScheduledOriginalSource,
    deadline: float,
) -> tuple[Mapping[str, object], tuple[Mapping[str, object], ...]]:
    """Read the original producer without treating local evidence as authority.

    :param api: Existing authenticated transport bound to the original project.
    :param identity: Immutable original request and native Job identity.
    :param deadline: Current original or cleanup API deadline.
    :returns: Verified pipeline and its latest native jobs.
    :raises StateError: Native original source, ref or project differs.
    """
    pipeline = api.request(
        "GET", "/pipelines/" + str(identity.pipeline_id), deadline=deadline
    ).data
    if (
        not isinstance(pipeline, Mapping)
        or pipeline.get("id") != identity.pipeline_id
        or pipeline.get("project_id") != identity.project_id
        or pipeline.get("sha") != identity.source_sha
        or pipeline.get("ref") != identity.ref
    ):
        raise StateError("cleanup parent native pipeline identity differs")
    return pipeline, _native_original_sources(
        api, identity.pipeline_id, identity.source_sha, deadline
    )


def _native_original_sources(
    api: GitLabProjectApi, pipeline_id: int, source_sha: str, deadline: float
) -> tuple[Mapping[str, object], ...]:
    """Read complete native jobs and bridges tied to the original service pipeline."""
    jobs = api.collection(
        "/pipelines/" + str(pipeline_id) + "/jobs?include_retried=false",
        deadline=deadline,
    )
    for job in jobs:
        if (
            job.get("commit", {}).get("id") != source_sha
            or job.get("pipeline", {}).get("id") != pipeline_id
        ):
            raise StateError("cleanup parent job source or pipeline differs")
    bridges = api.collection(
        "/pipelines/" + str(pipeline_id) + "/bridges", deadline=deadline
    )
    return (*jobs, *bridges)


def original_preparation_authority(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    request: RequestDocument,
    fqdn: str,
    mount: Path,
    authority: Mapping[str, object],
    deadline: float,
) -> tuple[GitLabProjectApi, SupervisorInput, tuple[Mapping[str, object], ...]]:
    """Bind original native jobs without requiring an already-retired private file.

    :param arguments: Existing lifecycle and workspace selection.
    :param environment: Current authenticated native caller environment.
    :param request: Current validated caller transport.
    :param fqdn: Selected original full cluster name.
    :param mount: Verified original workspace mount.
    :param authority: Verified original never-started caller authority.
    :param deadline: Current bounded operation deadline.
    :returns: Original API, exact native identity and authenticated jobs.
    :raises StateError: Original source, ref or never-started authority differs.
    """
    from scripts.lib.toolbox.toolbox_promotion import project_api

    original_id = authority.get("originalPipelineId")
    source = authority.get("originalSourceCommit")
    supervisor = authority.get("originalSupervisorUID")
    if (
        authority.get("originalNativeAuthorityVerified") is not True
        or authority.get("installerNeverStarted") is not True
        or not isinstance(original_id, int)
        or isinstance(original_id, bool)
        or original_id < 1
        or not isinstance(source, str)
        or not isinstance(supervisor, str)
    ):
        raise StateError("original preparation lacks never-started authority")
    api = project_api(environment)
    native = api.request("GET", f"/pipelines/{original_id}", deadline=deadline).data
    if (
        not isinstance(native, Mapping)
        or not isinstance(native.get("ref"), str)
        or not native["ref"]
    ):
        raise StateError("original preparation native ref is unproven")
    identity = replace(
        _caller_identity(arguments, environment, request, fqdn, mount),
        pipeline_id=original_id,
        source_sha=source,
        supervisor_uid=supervisor,
        ref=native["ref"],
    )
    _pipeline, jobs = native_pipeline(api, identity, deadline)
    return api, identity, jobs


def original_allocation_receipt(
    config: PoolConfig,
    *,
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    request: RequestDocument,
    fqdn: str,
    mount: Path,
    authority: Mapping[str, object],
    deadline: float,
) -> AllocationReceipt:
    """Read exact original allocation provenance for a resumed empty assignment.

    :param config: Independently trusted current pool configuration.
    :param arguments: Existing lifecycle and workspace selection.
    :param environment: Current authenticated native caller environment.
    :param request: Current validated caller transport.
    :param fqdn: Exact original cluster name selected by recovery.
    :param mount: Verified original workspace mount.
    :param authority: Already authenticated original never-started authority.
    :param deadline: Existing operation deadline for every delegated read.
    :returns: Original allocation bound to native source, pipeline and job.
    :raises StateError: Recovery selection or allocation provenance is missing.
    """
    if resume_pipeline_id(arguments.root, environment) is None:
        raise StateError("retired early allocation requires explicit recovery")
    api, identity, jobs = original_preparation_authority(
        arguments, environment, request, fqdn, mount, authority, deadline
    )
    job, document = _native_job_artifact(
        api,
        jobs,
        ALLOCATION_JOB,
        PurePosixPath(ALLOCATION_RECEIPT).name,
        deadline,
        statuses=(PipelineStatus.SUCCESS,),
        artifact_directory=str(PurePosixPath(ALLOCATION_RECEIPT).parent),
    )
    receipt = accepted_allocation_receipt(document, config)
    if (
        document["clusterFqdn"] != fqdn
        or document["sourceCommit"] != identity.source_sha
        or document["pipelineId"] != str(identity.pipeline_id)
        or document["jobId"] != str(job["id"])
    ):
        raise StateError("retired early allocation differs from its native producer")
    return receipt


def original_preparation(
    api: GitLabProjectApi,
    identity: SupervisorInput | _OriginalPreparation,
    jobs: Sequence[Mapping[str, object]],
    deadline: float,
    *,
    retained: Callable[[Path], bytes] | None = None,
) -> tuple[str, Mapping[str, object]]:
    """Read the successful job's context bound to the original caller.

    :param api: Existing original project transport.
    :param identity: Original caller, pipeline and workspace.
    :param jobs: Current native jobs for the original pipeline.
    :param deadline: Existing read deadline for original preparation.
    :param retained: Optional reader bound to the original immutable checkpoint.
    :returns: Native artifact prefix and exact original preparation context.
    """
    preparation = [job for job in jobs if job.get("name") == PREPARE_JOB]
    if len(preparation) != 1 or preparation[0].get("status") != "success":
        raise StateError("cleanup DNS lacks its successful original preparation")
    prefix = (
        "/jobs/" + str(preparation[0]["id"]) + "/artifacts/reports/cluster-lifecycle/"
    )
    context = decode_json(
        original_artifact_bytes(api, prefix + "context.json", deadline, retained)
    )
    if (
        not isinstance(context, Mapping)
        or context.get("cluster") != identity.fqdn
        or context.get("source_sha") != identity.source_sha
        or context.get("submitted_sha256") != identity.submitted_sha256
        or context.get("pipeline_id") != identity.pipeline_id
    ):
        raise StateError("cleanup DNS preparation differs from its caller")
    return prefix, context


def original_artifact_bytes(
    api: GitLabProjectApi,
    endpoint: str,
    deadline: float,
    retained: Callable[[Path], bytes] | None = None,
) -> bytes:
    """Use sealed original bytes only when the selected native artifact is absent."""
    try:
        return api.raw_get(endpoint, deadline=deadline)
    except GitLabApiError as error:
        if retained is None or error.status_code != 404:
            raise
        return retained(Path(endpoint))


def _read_original_create_input(
    context: Mapping[str, object],
    identity: SupervisorInput | _OriginalPreparation,
    *,
    recover: Callable[[], bytes] | None = None,
) -> Mapping[str, object]:
    """Read the native preparation's exact resolved deployment input.

    :param context: Original native preparation artifact.
    :param identity: Verified original request and workspace.
    :param recover: Optional original-input reconstruction after verified cleanup.
    :returns: Exact original deployment input with its native digest verified.
    :raises StateError: Resolved input path, digest or document differs.
    """
    private = Path(context["private_input"])
    expected = (
        attempt_access_directory(
            identity.workspace_root, identity.fqdn, identity.pipeline_id
        ).parent
        / "resolved.json"
    )
    if private != expected or private.is_symlink():
        raise StateError("cleanup original DNS input differs")
    try:
        payload = private.read_bytes()
    except FileNotFoundError:
        if recover is None:
            raise
        payload = recover()
    if hashlib.sha256(payload).hexdigest() != context["resolved_sha256"]:
        raise StateError("cleanup original DNS input differs")
    resolved = decode_json(payload)
    if not isinstance(resolved, Mapping):
        raise StateError("cleanup original DNS input is invalid")
    return resolved


def original_preparation_input(
    api: GitLabProjectApi,
    identity: SupervisorInput,
    jobs: Sequence[Mapping[str, object]],
    deadline: float,
) -> tuple[Mapping[str, object], Mapping[str, object]]:
    """Read the exact create input for replay of the installer collector.

    :param api: Existing original project transport.
    :param identity: Verified original caller and independently observed mount.
    :param jobs: Current original native jobs.
    :param deadline: Original create or cleanup API deadline.
    :returns: Original preparation artifact and its verified input document.
    """
    _prefix, context = original_preparation(api, identity, jobs, deadline)
    resolved = _read_original_create_input(context, identity)
    return context, resolved


def collected_supervisor_outcome(
    api: GitLabProjectApi,
    *,
    pipeline_id: int,
    fqdn: str,
    source_sha: str,
    submitted_sha256: str,
    outcome: CleanupOutcome,
    refusal: str,
    deadline: float,
) -> Mapping[str, object]:
    """Read this pipeline's native cleanup collection and require one outcome.

    The successful cluster.cleanup job of the pipeline is the only collector of
    its supervisor, and the supervisor has exited when that job passed, so the
    outcome read here is final.

    :param api: Original authenticated project transport.
    :param pipeline_id: Original create pipeline that armed the supervisor.
    :param fqdn: Original cluster name.
    :param source_sha: Original create source commit.
    :param submitted_sha256: Original caller document digest.
    :param outcome: The only supervisor outcome the caller accepts.
    :param refusal: The caller's refusal message.
    :param deadline: Existing caller API deadline.
    :returns: The verified supervisor receipt.
    :raises StateError: refusal, when the collection or its outcome differs.
    """
    from .cluster_journey import native_job, read_artifact

    job = native_job(api, pipeline_id, CLEANUP_JOB, source_sha, deadline)
    cleanup = read_artifact(api, job["id"], CLEANUP_RESULT, deadline)
    supervisor = cleanup.get("supervisor")
    uid = cleanup.get("job_uid")
    expected = {
        "cluster": fqdn,
        "source_sha": source_sha,
        "submitted_sha256": submitted_sha256,
        "status": "passed",
        "remaining_resources": [],
    }
    if (
        any(cleanup.get(key) != value for key, value in expected.items())
        or cleanup.get("pipeline_id") != pipeline_id
        or not isinstance(supervisor, Mapping)
        or any(supervisor.get(key) != value for key, value in expected.items())
        or supervisor.get("outcome") != outcome
        or supervisor.get("original_pipeline_id") != pipeline_id
        or not isinstance(uid, str)
        or not uid
        or supervisor.get("supervisor_uid") != uid
    ):
        raise StateError(refusal)
    return supervisor


def _restore_cleaned_create_input(
    api: GitLabProjectApi,
    identity: _OriginalPreparation,
    context: Mapping[str, object],
    root: Path,
    submitted: Mapping[str, object],
    deadline: float,
) -> bytes:
    """Reconstruct prepared input after its exact native cleanup removed it.

    :param api: Original authenticated project transport.
    :param identity: Original caller and independently observed mount.
    :param context: Original selected native preparation.
    :param root: Exact original source used to render the private input.
    :param submitted: Verified original caller document.
    :param deadline: Existing failed-create aggregation API deadline.
    :returns: Candidate bytes for independent verification by the preparation digest.
    :raises StateError: Original completed deletion or its retained input differs.
    """
    from .cluster_lifecycle import reconstruct_deleted_installer_input

    refusal = "cleanup receipt differs from the original preparation"
    supervisor = collected_supervisor_outcome(
        api,
        pipeline_id=identity.pipeline_id,
        fqdn=identity.fqdn,
        source_sha=identity.source_sha,
        submitted_sha256=identity.submitted_sha256,
        outcome=CleanupOutcome.CLEANED,
        refusal=refusal,
        deadline=deadline,
    )
    directory = identity.workspace_root / "clusters" / identity.fqdn
    if (
        type(supervisor.get("cleanup_pipeline_id")) is not int
        or supervisor["cleanup_pipeline_id"] <= identity.pipeline_id
        or re.fullmatch(r"[0-9a-f]{40}", str(supervisor.get("cleanup_source_sha")))
        is None
        or context.get("installation_directory") != str(directory)
    ):
        raise StateError(refusal)
    return reconstruct_deleted_installer_input(
        root, submitted, directory, fqdn=identity.fqdn, source=identity.source_sha
    )


def _failed_create_installer_context(
    api: GitLabProjectApi,
    identity: _OriginalPreparation,
    root: Path,
    submitted: Mapping[str, object],
    limits: OperationLimits,
    deadline: float,
    install_job: Mapping[str, object],
) -> InstallerEvidenceContext:
    """Supply independent installer input when inspecting a successful install.

    :param api: Original authenticated project transport.
    :param identity: Original caller and independently observed mount.
    :param root: Original checked-out source and schemas.
    :param submitted: Verified original caller document.
    :param limits: Independently configured original operation limits.
    :param deadline: Existing failed-create aggregation API deadline.
    :param install_job: Exact native installer selected by the aggregate.
    :returns: Installer validation context bound to exact native preparation.
    :raises StateError: Original preparation or input could not be verified.
    """
    from .cluster_journey import native_job

    try:
        prepare = native_job(
            api, identity.pipeline_id, PREPARE_JOB, identity.source_sha, deadline
        )
        if _time(prepare.get("finished_at")) > _time(install_job.get("started_at")):
            raise StateError("original preparation finished after installation started")
        _prefix, context = original_preparation(api, identity, (prepare,), deadline)
        if context.get("action") != "create" or context.get("run_id") != str(
            identity.pipeline_id
        ):
            raise StateError("original installer preparation run differs")
        resolved = _read_original_create_input(
            context,
            identity,
            recover=partial(
                _restore_cleaned_create_input,
                api,
                identity,
                context,
                root,
                submitted,
                deadline,
            ),
        )
    except STATE_FAILURES:
        raise StateError(
            "original installer preparation or private input is unavailable or invalid"
        ) from None
    return InstallerEvidenceContext(root, resolved, limits)


def _target_readback_job(
    jobs: Sequence[Mapping[str, object]],
) -> Mapping[str, object] | None:
    """Select the unique native target read-back used by both cleanup paths."""
    selected = [job for job in jobs if job.get("name") == STATE_READBACK_JOB]
    if len(selected) > 1:
        raise StateError("cleanup parent has duplicate state-readback producers")
    return selected[0] if selected else None


def verified_collector_health(
    api, identity, jobs, deadline, *, delete_authority=False
) -> bool:
    """Preserve the qualified target when later credential or book writes fail.

    :param api: Existing original project transport for failed-job artifacts.
    :param identity: Verified original caller and immutable state backend selection.
    :param jobs: Fresh native jobs, already checked against original source.
    :param deadline: Existing original or cleanup read deadline.
    :param delete_authority: Fail closed on passing receipts without replay.
    :returns: Whether both completed collector phases independently replay as healthy.
    :raises StateError: Existing passing evidence has conflicting native authority.
    """
    selected = [job for job in jobs if job.get("name") == INSTALL_JOB]
    if len(selected) > 1:
        raise StateError("cleanup parent has duplicate installer producers")
    if not selected:
        return False
    if selected[0].get("status") not in FAILED_STATES:
        if selected[0].get("status") != PipelineStatus.SUCCESS:
            return False
        for readback in jobs:
            if readback.get("name") != STATE_READBACK_JOB:
                continue
            status = readback.get("status")
            if status in ACTIVE_STATES or status in (
                PipelineStatus.FAILED,
                PipelineStatus.SUCCESS,
            ):
                return False
            if status not in (PipelineStatus.CANCELED, PipelineStatus.SKIPPED):
                raise StateError("later target-readback authority is incomplete")
    job = selected[0]
    if job.get("allow_failure") is not False:
        raise StateError("cleanup installer producer authority differs")
    prefix = "/jobs/" + str(job["id"]) + "/artifacts/reports/cluster-lifecycle/"
    phases = []
    try:
        for request, filename in COLLECTOR_PHASES:
            envelope = validate_smoke_record(
                decode_json(
                    api.raw_get(
                        prefix + COLLECTOR_SMOKE_DIRECTORY + "/" + filename,
                        deadline=deadline,
                    )
                )
            )
            # Screen the envelope here. Its warning count is verified from the
            # original artifacts below before accepting collector health.
            if not smoke_record_accepted(
                envelope, accepted_warning_count=envelope["warnings"]
            ):
                return False
            operation = decode_json(
                api.raw_get(
                    prefix + "operations/" + request + "/" + OPERATION_RECEIPT,
                    deadline=deadline,
                )
            )
            phases.append((request, envelope, operation))
    except GitLabApiError as error:
        if error.status_code == 404:
            return False
        raise
    if delete_authority:
        raise StateError(
            "cleanup cannot delete a cluster with passing installer evidence"
        )
    context, resolved = original_preparation_input(api, identity, jobs, deadline)
    repository = project_state_repository(
        identity.root,
        identity.api_origin,
        identity.state_project_id,
        identity.token,
        identity.state_ref,
        deadline,
    )
    snapshot = repository.read(identity.fqdn)
    if snapshot is None:
        raise StateError("qualified collector lacks its independently retained state")
    manifest = snapshot.manifest.document
    run = manifest["run"]
    expected_run = {
        "runID": str(identity.pipeline_id),
        "pipelineID": str(identity.pipeline_id),
        "jobID": str(job["id"]),
    }
    directory = identity.workspace_root / "clusters" / identity.fqdn
    retained = decode_json((directory / RETAINED_IDENTITY_FILE).read_bytes())
    if (
        any(run.get(key) != value for key, value in expected_run.items())
        or manifest["identity"] != retained
        or context["installation_directory"] != str(directory)
        or manifest["workspace"]["relativeDirectory"]
        != directory.relative_to(identity.workspace_root).as_posix()
        or manifest.get("operation", {}).get("sourceCommit") != identity.source_sha
        or context["deadline_epoch"] != identity.create_deadline_epoch
    ):
        raise StateError("qualified collector differs from original target authority")
    spec = load_schema(identity.root / "spec.schema")
    operation_schema = load_schema(
        identity.root / "inventory/ci/installer-operation.schema.json"
    )
    created_schema = load_schema(
        identity.root / "inventory/ci/cluster-created.schema.json"
    )
    pod_uid = phases[0][2]["binding"]["podUID"]
    for request, envelope, operation in phases:
        if (
            any(
                envelope.get(key) != value
                for key, value in {
                    "job": INSTALL_JOB,
                    "class": "protected-live",
                    "commit": identity.source_sha,
                    "pipeline_id": str(identity.pipeline_id),
                    "job_id": str(job["id"]),
                    "run_id": str(identity.pipeline_id),
                    "standards_revision": run["standardsRevision"],
                    "runner_digest": run["runnerDigest"],
                    "candidate_digest": run["runnerDigest"],
                }.items()
            )
            or operation.get("request") != request
        ):
            raise StateError("qualified collector native evidence identity differs")
        generation = operation["binding"]["stateGeneration"]
        if (
            type(generation) is not int
            or not 0 < generation <= snapshot.manifest.generation
        ):
            raise StateError("qualified collector original generation differs")
        expected = {
            "sourceCommit": identity.source_sha,
            **expected_run,
            "podUID": pod_uid,
            "clusterFQDN": identity.fqdn,
            "inputFingerprint": retained["inputFingerprint"],
            "infrastructureID": retained["infrastructureID"],
            "stateGeneration": generation,
        }
        with tempfile.TemporaryDirectory(prefix="cleanup-health-") as temporary:
            root = Path(temporary)
            for name in sorted(
                {reference["path"] for reference in _artifact_records(operation)}
            ):
                relative = PurePosixPath(name)
                if (
                    relative.is_absolute()
                    or str(relative) != name
                    or any(part in (".", "..") for part in relative.parts)
                ):
                    raise StateError(
                        "collector artifact path is not an original relative path"
                    )
                raw = api.raw_get(
                    prefix + "operations/" + request + "/" + quote(name, safe="/"),
                    deadline=deadline,
                    response_limit=MAX_EVIDENCE_BYTES,
                )
                if len(raw) > MAX_EVIDENCE_BYTES:
                    raise StateError(
                        "collector artifact exceeds its existing evidence bound"
                    )
                target = root.joinpath(*relative.parts)
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                target.write_bytes(raw)
                target.chmod(0o600)
            accepted = validate_operation_receipt(
                operation,
                artifact_root=root,
                operation_schema=operation_schema,
                state_schema=repository.schema,
                created_schema=created_schema,
                spec_schema=spec,
                expected_binding=expected,
                deadline_epoch=identity.create_deadline_epoch,
                resolved_input=resolved,
                limits=identity.limits,
            )
            count = COUNTED_INSTALLER_WARNINGS
            if not smoke_record_accepted(envelope, accepted_warning_count=count):
                raise StateError(
                    "qualified collector warnings differ from original installer evidence"
                )
            if request == REPEAT_REQUEST:
                state = decode_json(
                    (root / accepted["stateManifest"]["path"]).read_bytes()
                )
                if state != manifest:
                    raise StateError(
                        "qualified repeat differs from delivered original state"
                    )
    return True


def verified_health(
    api: GitLabProjectApi,
    identity: SupervisorInput,
    jobs: tuple[Mapping[str, object], ...],
    deadline: float,
    *,
    delete_authority: bool = False,
) -> bool:
    """Preserve an already verified cluster when only later delivery fails.

    :param api: Existing project transport for immutable native artifacts.
    :param identity: Original caller and source identity.
    :param jobs: Fresh original native job collection.
    :param deadline: Current original or cleanup API deadline.
    :param delete_authority: Evaluate whether delete must preserve the target.
    :returns: Whether the exact source's fresh target-readback job passed.
    :raises StateError: Duplicate or mismatched successful read-back evidence.
    """
    job = _target_readback_job(jobs)
    if job is None or job.get("status") != PipelineStatus.SUCCESS:
        return verified_collector_health(
            api, identity, jobs, deadline, delete_authority=delete_authority
        )
    state = decode_json(
        api.raw_get(
            "/jobs/"
            + str(job["id"])
            + "/artifacts/reports/cluster-lifecycle/state.json",
            deadline=deadline,
        )
    )
    if (
        state.get("status") != "passed"
        or state.get("cluster") != identity.fqdn
        or state.get("source_sha") != identity.source_sha
        or state.get("submitted_sha256") != identity.submitted_sha256
        or state.get("pipeline_id") != identity.pipeline_id
        or state.get("job_id") != job["id"]
    ):
        raise StateError("cleanup healthy-target evidence differs from its producer")
    return True


def dispatch_delete(
    api: GitLabProjectApi, identity: SupervisorInput, deadline: float
) -> tuple[int, str]:
    """Submit the same caller's confirmed delete with a fresh cleanup budget.

    :param api: Existing project API credential and immutable project binding.
    :param identity: Original failed create and its run-owned supervisor identity.
    :param deadline: Separate cleanup monotonic deadline shared by all API calls.
    :returns: Independently verified delete pipeline ID and current actor SHA.
    :raises StateError: Caller bytes or cleanup ref provenance cannot be verified.
    """
    if (
        hashlib.sha256(identity.submitted_document).hexdigest()
        != identity.submitted_sha256
    ):
        raise StateError("cleanup original caller digest differs")
    if not identity.state_ref or identity.state_ref != identity.state_ref.strip():
        raise StateError("cleanup original state ref is missing or invalid")
    actor_sha = _source_revision(api, identity.ref, deadline)
    selected = preview(
        "delete",
        identity.submitted_document,
        schema_path=identity.root / "spec.schema",
        renderer_path=identity.root / "scripts/render_input_spec.sh",
        timeout=max(
            1,
            min(identity.preview_timeout_seconds, int(deadline - time.monotonic())),
        ),
    )
    additional = tuple(
        PipelineVariable(
            ci_key(identity.project, suffix), value, VariableType.ENVIRONMENT
        )
        for suffix, value in (
            (PARENT_PIPELINE_SUFFIX, str(identity.pipeline_id)),
            (PARENT_SOURCE_SUFFIX, identity.source_sha),
            (SUPERVISOR_UID_SUFFIX, identity.supervisor_uid),
            (
                CLEANUP_DEADLINE_SUFFIX,
                str(int(time.time() + deadline - time.monotonic())),
            ),
        )
    ) + (
        PipelineVariable(
            STATE_REF_VARIABLE, identity.state_ref, VariableType.ENVIRONMENT
        ),
    )
    target = DispatchTarget(
        identity.project_path, identity.project_url, identity.ref, actor_sha
    )
    receipt = submit_request(
        selected,
        api=api,
        target=target,
        binding=RequestBinding("CLUSTER_ACTION", *REQUEST_ENV_KEYS),
        deadline=deadline,
        additional_variables=additional,
    )
    return receipt.pipeline_id, actor_sha


def cancel_owned_pipeline(
    api: GitLabProjectApi,
    pipeline_id: int,
    *,
    deadline: float,
    canceled: set[tuple[int, int]],
) -> None:
    """Cancel an already authenticated native producer at most once.

    :param api: Producer project API already verified by the existing native link.
    :param pipeline_id: Independently verified original or downstream pipeline ID.
    :param deadline: Remaining reserved cleanup deadline.
    :param canceled: In-memory attempted calls, marked before uncertain I/O.
    """
    selected = (api.project_id, pipeline_id)
    if selected not in canceled:
        canceled.add(selected)
        api.request(
            "POST", "/pipelines/" + str(pipeline_id) + "/cancel", deadline=deadline
        )


def stop_owned_producers(
    api: GitLabProjectApi,
    original: SupervisorInput | None,
    cleanup: SupervisorInput | None,
    *,
    deadline: float,
    canceled: set[tuple[int, int]],
) -> list[str]:
    """Stop exact owned producers and read delegated DNS until the reserve ends.

    :param api: Existing authenticated consumer project API.
    :param original: Verified original failed create, when owned by this worker.
    :param cleanup: Verified submitted delete identity, if one was submitted.
    :param deadline: End of the configured original cleanup budget.
    :param canceled: Exact writes already attempted, never blindly repeated.
    :returns: Exact remaining producer references, including unobservable targets.
    """
    from .cluster_admission_route import execution_pipeline

    selections = ()
    if original is not None:
        selections += ((original, "upsert-a", MUTATING_PRODUCERS),)
    if cleanup is not None:
        selections += ((cleanup, "delete-a", DELETE_PRODUCERS),)
    remaining = {
        "pipeline/"
        + str(api.project_id)
        + "/"
        + str(identity.pipeline_id)
        + "/unverified"
        for identity, _action, _names in selections
    }
    while time.monotonic() < deadline:
        pending = set()
        for identity, action, names in selections:
            reference = (
                "pipeline/" + str(api.project_id) + "/" + str(identity.pipeline_id)
            )
            try:
                native, jobs = native_pipeline(api, identity, deadline)
                worker = execution_pipeline(api, native, deadline)
                if worker is None:
                    if native.get("status") in ACTIVE_STATES:
                        pending.add(reference)
                        cancel_owned_pipeline(
                            api,
                            identity.pipeline_id,
                            deadline=deadline,
                            canceled=canceled,
                        )
                    continue
                producer = identity
                if worker["id"] != identity.pipeline_id:
                    producer = replace(identity, pipeline_id=worker["id"])
                    _native, jobs = native_pipeline(api, producer, deadline)
                active = any(
                    job.get("name") in names and job.get("status") in ACTIVE_STATES
                    for job in jobs
                )
                if active:
                    pending.add(reference)
                    cancel_owned_pipeline(
                        api, producer.pipeline_id, deadline=deadline, canceled=canceled
                    )
                if not dns_producers_quiescent(
                    api,
                    producer,
                    jobs,
                    deadline,
                    action=action,
                    canceled=canceled,
                    pending=pending,
                    historical=identity is cleanup
                    and identity.resume_pipeline_id is not None,
                ):
                    pending.add(reference)
            except STATE_FAILURES:
                pending.add(reference + "/unverified")
        remaining = pending
        if not remaining:
            break
        time.sleep(min(POLL_SECONDS, max(0, deadline - time.monotonic())))
    return sorted(remaining)


def prepared_dns_variables(
    api: GitLabProjectApi,
    identity: SupervisorInput | ScheduledOriginalSource,
    jobs: Sequence[Mapping[str, object]],
    deadline: float,
    action: str,
    *,
    retained: Callable[[Path], bytes] | None = None,
) -> tuple[Mapping[str, object], dict[str, dict[str, str]]]:
    """Bind expected DNS inputs to the original native bridge configuration."""
    prefix, context = original_preparation(
        api, identity, jobs, deadline, retained=retained
    )
    try:
        document = yaml.safe_load(
            original_artifact_bytes(api, prefix + "dns.yml", deadline, retained)
        )
        # The existing bridge order starts with cluster (ingress), then API.
        first, second = (
            document[dns_record_bridge_name(number)]["variables"] for number in range(2)
        )
        if action == "upsert-a":
            api_ip, ingress_ip = second["DNS_TARGET_IP"], first["DNS_TARGET_IP"]
        else:
            (api_ip,) = json.loads(second["DNS_EXPECTED_IPS"])
            (ingress_ip,) = json.loads(first["DNS_EXPECTED_IPS"])
        submitted = decode_json(identity.submitted_document)
        declarations = _dns_targets(
            {
                DnsInputField.CLUSTER: submitted[DnsInputField.CLUSTER],
                DnsInputField.API_VIP: api_ip,
                DnsInputField.INGRESS_VIP: ingress_ip,
            }
        ).selected
        expected = {
            dns_record_bridge_name(number): native_request_variables(
                DnsRequest(
                    declaration.domain,
                    declaration.host,
                    declaration.target_ip,
                    identity.dns_ttl,
                ),
                action,
                context["dns_provider"]["sha"],
            )
            for number, declaration in enumerate(declarations)
        }
        if any(
            document[name]["variables"] != values for name, values in expected.items()
        ):
            raise StateError("cleanup original DNS inputs differ from its native graph")
    except (yaml.YAMLError, ValueError, TypeError, KeyError):
        raise StateError("cleanup original DNS configuration is invalid") from None
    return context["dns_provider"], expected


def dns_producers_quiescent(
    api: GitLabProjectApi,
    identity: SupervisorInput | ScheduledOriginalSource,
    jobs: tuple[Mapping[str, object], ...],
    deadline: float,
    *,
    action: str = "upsert-a",
    canceled: set[tuple[int, int]] | None = None,
    pending: set[str] | None = None,
    historical: bool = False,
    retained: Callable[[Path], bytes] | None = None,
) -> bool:
    """Follow the original native DNS links before deleting their records.

    :param api: Original consumer project transport.
    :param identity: Verified original caller, source and shared mount.
    :param jobs: Fresh original jobs and bridges.
    :param deadline: Separate cleanup deadline for every delegated read.
    :param historical: Resumed delete: require the recorded child pipeline IDs.
    :param retained: Optional reader bound to the original immutable checkpoint.
    :returns: Whether all original DNS producers have stopped.
    :raises StateError: The native downstream graph or its original inputs differ.
    """
    bridge_name = DNS_JOB if action == "upsert-a" else "dns.delete"
    bridges = [job for job in jobs if job.get("name") == bridge_name]
    if len(bridges) > 1:
        raise StateError("cleanup DNS parent is duplicated")
    if not bridges:
        return True
    parent = bridges[0]
    child_link = parent.get("downstream_pipeline")
    if child_link is None and not historical:
        return parent.get("status") in TERMINAL_STATES
    if (
        parent.get("commit", {}).get("id") != identity.source_sha
        or parent.get("pipeline", {}).get("id") != identity.pipeline_id
    ):
        raise StateError("cleanup DNS parent source differs")
    if child_link is None:
        return parent.get("status") in TERMINAL_STATES
    provider_context, expected = prepared_dns_variables(
        api, identity, jobs, deadline, action, retained=retained
    )
    if child_link.get("project_id") != identity.project_id:
        raise StateError("cleanup DNS child project differs")
    child_id = child_link["id"]
    child = api.request("GET", "/pipelines/" + str(child_id), deadline=deadline).data
    if (historical and child.get("id") != child_id) or not _identity_matches(
        child,
        PipelineTarget(
            identity.project_id,
            identity.ref,
            identity.source_sha,
            PipelineSource.PARENT_PIPELINE,
        ),
    ):
        raise StateError("cleanup DNS child source differs")
    if child.get("status") in ACTIVE_STATES:
        if pending is not None:
            pending.add("pipeline/" + str(api.project_id) + "/" + str(child_id))
        if canceled is not None:
            cancel_owned_pipeline(api, child_id, deadline=deadline, canceled=canceled)
    records = api.collection(
        "/pipelines/" + str(child_id) + "/bridges", deadline=deadline
    )
    if not records:
        return child.get("status") in TERMINAL_STATES
    if len(records) != len(expected) or {
        record.get("name") for record in records
    } != set(expected):
        raise StateError("cleanup DNS record graph differs")
    provider = GitLabProjectApi(
        identity.api_origin, provider_context["project_id"], identity.token
    )
    target = PipelineTarget(
        provider.project_id,
        provider_context["ref"],
        provider_context["sha"],
        PipelineSource.PIPELINE,
    )
    quiescent = (
        parent.get("status") in TERMINAL_STATES
        and child.get("status") in TERMINAL_STATES
    )
    for bridge in records:
        if (
            bridge.get("commit", {}).get("id") != identity.source_sha
            or bridge.get("pipeline", {}).get("id") != child_id
        ):
            raise StateError("cleanup DNS record source differs")
        downstream = bridge.get("downstream_pipeline")
        quiescent = quiescent and bridge.get("status") in TERMINAL_STATES
        if downstream is None:
            continue
        if downstream.get("project_id") != provider.project_id:
            raise StateError("cleanup DNS provider project differs")
        pipeline_id = downstream["id"]
        native = provider.request(
            "GET", "/pipelines/" + str(pipeline_id), deadline=deadline
        ).data
        if (historical and native.get("id") != pipeline_id) or not _identity_matches(
            native, target
        ):
            raise StateError("cleanup DNS provider source differs")
        variables = provider.collection(
            "/pipelines/" + str(pipeline_id) + "/variables", deadline=deadline
        )
        if not _expected_variables_match(variables, expected[bridge["name"]]):
            raise StateError("cleanup DNS provider inputs differ")
        if native.get("status") in ACTIVE_STATES:
            if pending is not None:
                pending.add(
                    "pipeline/" + str(provider.project_id) + "/" + str(pipeline_id)
                )
            if canceled is not None:
                cancel_owned_pipeline(
                    provider, pipeline_id, deadline=deadline, canceled=canceled
                )
        provider_jobs = provider.collection(
            "/pipelines/" + str(pipeline_id) + "/jobs?include_retried=false",
            deadline=deadline,
        )
        if any(
            job.get("commit", {}).get("id") != target.sha
            or job.get("pipeline", {}).get("id") != pipeline_id
            for job in provider_jobs
        ):
            raise StateError("cleanup DNS provider job authority differs")
        quiescent = (
            quiescent
            and native.get("status") in TERMINAL_STATES
            and all(job.get("status") in TERMINAL_STATES for job in provider_jobs)
        )
    return quiescent


def delete_producers_quiescent(
    api: GitLabProjectApi,
    identity: SupervisorInput,
    jobs: tuple[Mapping[str, object], ...],
    deadline: float,
) -> bool:
    """Prove the native delete and its delegated DNS effects have stopped."""
    return all(
        job.get("status") in TERMINAL_STATES
        for job in jobs
        if job.get("name") in DELETE_PRODUCERS
    ) and dns_producers_quiescent(
        api, identity, jobs, deadline, action="delete-a", historical=True
    )


def supervise(identity: SupervisorInput) -> SupervisorReceipt:
    """Exclude another create journey until this generation is safe to reuse.

    :param identity: Original request, source, native worker and private inputs.
    :returns: Independently verified health or cleanup outcome under exclusion.
    :raises StateError: Another original cluster journey currently owns exclusion.
    """
    from .cluster_state.workspace import operation_lock

    if time.time() >= identity.create_deadline_epoch:
        raise StateError("original creation deadline expired before cleanup arm")
    journey = identity.workspace_root / "clusters" / (identity.fqdn + ".journey")
    with operation_lock(journey):
        if identity.resume_pipeline_id is not None:
            return _supervise_recovery_locked(identity)
        return _supervise_locked(identity)


def supervisor_receipt(identity: SupervisorInput) -> SupervisorReceipt:
    """Start failure-safe evidence before any producer can be considered complete.

    :param identity: Independently verified original request and native worker.
    :returns: Failed default; only explicit verified completion marks success.
    """
    return {
        "status": "failed",
        "outcome": CleanupOutcome.FAILED,
        "cluster": identity.fqdn,
        "source_sha": identity.source_sha,
        "submitted_sha256": identity.submitted_sha256,
        "original_pipeline_id": identity.pipeline_id,
        "supervisor_uid": identity.supervisor_uid,
        "cleanup_pipeline_id": None,
        "cleanup_source_sha": None,
        "original_failure": None,
        "remaining_resources": ["unverified-cluster/" + identity.fqdn],
    }


def _supervise_recovery_locked(identity: SupervisorInput) -> SupervisorReceipt:
    """Hold the existing journey lock until the exact resumed delete stops."""
    api = GitLabProjectApi(identity.api_origin, identity.project_id, identity.token)
    deadline = time.monotonic() + identity.create_deadline_epoch - time.time()
    operation_deadline = deadline - CLEANUP_RESERVE_SECONDS
    result = supervisor_receipt(identity)
    if identity.resume_pipeline_id is None:
        raise StateError("cleanup recovery worker lacks its failed delete ID")
    result[RESUME_PIPELINE_INPUT] = identity.resume_pipeline_id
    armed = False
    try:
        pipeline, _jobs = native_pipeline(api, identity, operation_deadline)
        document, variables = _native_request(
            api, pipeline, identity.project, operation_deadline
        )
        resume_key = ci_key(identity.project, RESUME_PIPELINE_SUFFIX)
        if (
            not _deployment_source(api, pipeline, operation_deadline)
            or document is None
            or document.action != "delete"
            or document.submitted_document != identity.submitted_document
            or variables.get(resume_key) != str(identity.resume_pipeline_id)
        ):
            raise StateError("cleanup recovery worker caller identity differs")
        reject_competing_cluster_requests(
            api,
            project=identity.project,
            pipeline_id=identity.pipeline_id,
            native=pipeline,
            fqdn=identity.fqdn,
            deadline=operation_deadline,
        )
        reject_unfinished_recovery(api, identity, operation_deadline)
        write_supervisor_receipt(
            identity.output / ARMED_FILE,
            {
                **result,
                "status": "passed",
                "outcome": CleanupOutcome.UNMUTATED,
                "remaining_resources": [],
            },
        )
        armed = True
        while time.monotonic() < operation_deadline:
            pipeline, jobs = native_pipeline(api, identity, operation_deadline)
            final = [job for job in jobs if job.get("name") == LIFECYCLE_JOB]
            if len(final) > 1:
                raise StateError("cleanup recovery aggregate is duplicated")
            if final and final[0].get("status") == PipelineStatus.SUCCESS:
                final_job, final_result = _native_job_artifact(
                    api,
                    jobs,
                    LIFECYCLE_JOB,
                    PurePosixPath(LIFECYCLE_RESULT).name,
                    operation_deadline,
                    statuses=(PipelineStatus.SUCCESS,),
                )
                if (
                    final_result.get("status") != "passed"
                    or final_result.get("action") != "delete"
                    or final_result.get("project_id") != api.project_id
                    or final_result.get("pipeline_id") != identity.pipeline_id
                    or final_result.get("job_id") != final_job["id"]
                    or final_result.get("cluster") != identity.fqdn
                    or final_result.get("source_sha") != identity.source_sha
                    or final_result.get("submitted_sha256") != identity.submitted_sha256
                ):
                    raise StateError("cleanup recovery aggregate authority differs")
                if not delete_producers_quiescent(
                    api, identity, jobs, operation_deadline
                ):
                    raise StateError("cleanup recovery producers remain active")
                result.update(
                    status="passed",
                    outcome=CleanupOutcome.CLEANED,
                    cleanup_pipeline_id=identity.pipeline_id,
                    cleanup_source_sha=identity.source_sha,
                    remaining_resources=[],
                )
                return result
            if pipeline.get("status") in FAILED_STATES or (
                final and final[0].get("status") in TERMINAL_STATES
            ):
                raise StateError("cleanup recovery aggregate failed")
            time.sleep(min(POLL_SECONDS, max(0, operation_deadline - time.monotonic())))
        raise StateError("cleanup recovery deadline exhausted")
    except WORKER_FAILURES as error:
        result["original_failure"] = type(error).__name__
        if armed:
            result["remaining_resources"] = stop_owned_producers(
                api, None, identity, deadline=deadline, canceled=set()
            )
        raise
    finally:
        write_supervisor_receipt(identity.output / OUTCOME_FILE, result)


def _supervise_locked(identity: SupervisorInput) -> SupervisorReceipt:
    """Wait independently, then preserve verified health or run confirmed cleanup.

    :param identity: Exact projected source, original request and owned Job inputs.
    :returns: Separate cleanup outcome; it never changes the failed create result.
    :raises StateError: Parent identity or cleanup completion cannot be proven.
    """
    from .cluster_admission_route import execution_pipeline

    api = GitLabProjectApi(identity.api_origin, identity.project_id, identity.token)
    original_deadline = time.monotonic() + max(
        1, identity.create_deadline_epoch - time.time()
    )
    result = supervisor_receipt(identity)
    cleanup_deadline = None
    cleanup_identity = None
    canceled = set()
    try:
        project = api.request("GET", "", deadline=original_deadline).data
        if project.get("path_with_namespace") != identity.project_path:
            raise StateError("cleanup original native project path differs")
        reject_unfinished_recovery(api, identity, original_deadline)
        write_supervisor_receipt(
            identity.output / ARMED_FILE,
            {
                **result,
                "status": "passed",
                "outcome": CleanupOutcome.UNMUTATED,
                "remaining_resources": [],
            },
        )
        while True:
            if time.monotonic() >= original_deadline:
                result["original_failure"] = "original-create-deadline-exhausted"
                break
            pipeline, jobs = native_pipeline(api, identity, original_deadline)
            if verified_health(api, identity, jobs, original_deadline):
                result.update(
                    status="passed",
                    outcome=CleanupOutcome.HEALTHY,
                    remaining_resources=[],
                )
                return result
            producers = [job for job in jobs if job.get("name") in MUTATING_PRODUCERS]
            failed = [job for job in producers if job.get("status") in FAILED_STATES]
            failed.extend(
                job
                for job in jobs
                if job.get("name") == CLEANUP_ARM_JOB
                and job.get("status") == PipelineStatus.FAILED
            )
            if failed or pipeline.get("status") in FAILED_STATES:
                result["original_failure"] = str(
                    failed[0].get("name") if failed else pipeline.get("status")
                )
                break
            time.sleep(min(POLL_SECONDS, max(0, original_deadline - time.monotonic())))
        cleanup_deadline = time.monotonic() + identity.limits.total_seconds
        operation_deadline = cleanup_deadline - CLEANUP_RESERVE_SECONDS
        if result["original_failure"] == "original-create-deadline-exhausted":
            cancel_owned_pipeline(
                api,
                identity.pipeline_id,
                deadline=operation_deadline,
                canceled=canceled,
            )
        while True:
            _pipeline, jobs = native_pipeline(api, identity, operation_deadline)
            if verified_health(api, identity, jobs, operation_deadline):
                result.update(
                    status="passed",
                    outcome=CleanupOutcome.HEALTHY,
                    remaining_resources=[],
                )
                return result
            producers = [job for job in jobs if job.get("name") in MUTATING_PRODUCERS]
            if not any(
                job.get("status") in ACTIVE_STATES for job in producers
            ) and dns_producers_quiescent(api, identity, jobs, operation_deadline):
                break
            if time.monotonic() >= operation_deadline:
                raise StateError("cleanup original installer producers remain active")
            time.sleep(POLL_SECONDS)
        if not any(
            job.get("name") == ALLOCATION_JOB
            and job.get("status") not in ("skipped", "manual")
            for job in producers
        ):
            result.update(
                status="passed",
                outcome=CleanupOutcome.UNMUTATED,
                remaining_resources=[],
            )
            return result
        if identity.preexisting_state_commit != "absent":
            raise StateError("cleanup cannot delete a preexisting cluster generation")
        pipeline_id, actor_sha = dispatch_delete(api, identity, operation_deadline)
        cleanup_identity = replace(
            identity, source_sha=actor_sha, pipeline_id=pipeline_id
        )
        result["cleanup_pipeline_id"] = pipeline_id
        result["cleanup_source_sha"] = actor_sha
        while time.monotonic() < operation_deadline:
            cleanup = api.request(
                "GET", "/pipelines/" + str(pipeline_id), deadline=operation_deadline
            ).data
            if (
                cleanup.get("id") != pipeline_id
                or cleanup.get("project_id") != identity.project_id
                or cleanup.get("sha") != actor_sha
            ):
                raise StateError("cleanup delete pipeline source or project differs")
            worker = execution_pipeline(api, cleanup, operation_deadline)
            if worker is not None:
                cleanup_identity = replace(cleanup_identity, pipeline_id=worker["id"])
                result["cleanup_pipeline_id"] = worker["id"]
            if cleanup.get("status") == "success":
                if worker is None:
                    raise StateError("cleanup completed without a delete worker")
                _native, delete_jobs = native_pipeline(
                    api, cleanup_identity, operation_deadline
                )
                _job, deletion = _native_job_artifact(
                    api,
                    delete_jobs,
                    LIFECYCLE_JOB,
                    "result.json",
                    operation_deadline,
                    statuses=(PipelineStatus.SUCCESS,),
                )
                if any(
                    deletion.get(key) != value
                    for key, value in {
                        "status": "passed",
                        "action": "delete",
                        "cluster": identity.fqdn,
                        "pipeline_id": cleanup_identity.pipeline_id,
                        "source_sha": actor_sha,
                        "submitted_sha256": identity.submitted_sha256,
                    }.items()
                ):
                    raise StateError("cleanup lacks its exact native deletion result")
                result.update(
                    status="passed",
                    outcome=CleanupOutcome.CLEANED,
                    remaining_resources=[],
                )
                private = (
                    identity.workspace_root
                    / ".caller-requests"
                    / identity.fqdn
                    / str(identity.pipeline_id)
                    / "resolved.json"
                )
                if private.is_symlink() or private.parent.is_symlink():
                    raise StateError("cleanup original private input ownership differs")
                private.unlink(missing_ok=True)
                if pipeline.get("source") == PipelineSource.PARENT_PIPELINE:
                    from .cluster_admission_runtime import finalize_supervised_cleanup

                    finalize_supervised_cleanup(
                        api, identity, result, operation_deadline
                    )
                return result
            if cleanup.get("status") in FAILED_STATES:
                raise StateError("cleanup confirmed-delete pipeline did not pass")
            time.sleep(POLL_SECONDS)
        raise StateError("cleanup confirmed-delete deadline exhausted")
    except WORKER_FAILURES as failure:
        result["status"] = "failed"
        result["outcome"] = CleanupOutcome.FAILED
        result["remaining_resources"] = ["unverified-cluster/" + identity.fqdn]
        if isinstance(failure, (SystemExit, KeyboardInterrupt)):
            result["interruption"] = type(failure).__name__
            result["original_failure"] = (
                result["original_failure"] or "supervisor-interrupted"
            )
            reserve = time.monotonic() + max(
                0,
                min(CLEANUP_RESERVE_SECONDS, identity.shutdown_grace_seconds)
                - POLL_SECONDS,
            )
            cleanup_deadline = (
                reserve if cleanup_deadline is None else min(cleanup_deadline, reserve)
            )
        if cleanup_deadline is not None:
            result["remaining_resources"].extend(
                stop_owned_producers(
                    api,
                    identity,
                    cleanup_identity,
                    deadline=cleanup_deadline,
                    canceled=canceled,
                )
            )
        raise
    finally:
        write_supervisor_receipt(identity.output / OUTCOME_FILE, result)


if __name__ == "__main__":
    raise SystemExit(main())
