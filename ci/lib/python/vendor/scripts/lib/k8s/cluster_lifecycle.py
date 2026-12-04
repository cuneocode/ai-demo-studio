"""Connect transported caller input to native DNS and the retained installer.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import errno
import hashlib
import io
import json
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from email.utils import parsedate_to_datetime
from enum import StrEnum
from functools import partial
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import quote, urlencode

import yaml

from scripts.lib.bookkeeper import (
    Operation,
    cluster_book,
    entry_factory,
    in_service,
    record_create,
    record_destroy,
    unrecorded_install,
)
from scripts.lib.dangling_objects import (
    CHANGED,
    CleanupActions,
    ClusterObjects,
    ClusterTag,
    DnsDispatch,
    HeldPair,
    Inventory,
    Plan,
    PrismEntity,
    PrismKind,
    ReportField,
    build_plan,
    cluster_tags,
    held_pairs,
    remove_directories,
    unverified,
)
from scripts.lib.dangling_objects import apply as apply_cleanup
from scripts.lib.dangling_objects import verify as verify_cleanup
from scripts.lib.deployment_spec import InputMode, load_schema, validate_input
from scripts.lib.diagnostics import (
    OTHER_PROGRAM_WARNINGS_NOTE,
    WarningTally,
    warning_count,
)
from scripts.lib.dns.dns_pipeline import (
    DNS_DEFAULT_TIMEOUT_SECONDS,
    DNS_DELETE_ACTION,
    DNS_POLL_SECONDS,
    DNS_PROBE_PREFIX,
    DNS_PRODUCER_SHA,
    DNS_READBACK_RETRY_LINE,
    DNS_UPSERT_ACTION,
    NON_RETRIED_JOBS_QUERY,
    DnsInputField,
    DnsLookup,
    DnsObservation,
    DnsReadTransientError,
    DnsRequest,
    PipelineObservationError,
    PipelineStatus,
    PipelineTarget,
    _dns_queries,
    _dns_targets,
    _DnsQuery,
    _expected_variables_match,
    _identity_matches,
    _read_queries,
    authoritative_name_servers,
    dns_record_bridge_name,
    name_server_queries,
    native_request_variables,
    observe_native_dns,
    verify_bootstrap_dns,
    verify_native_dns_operation,
)
from scripts.lib.gitlab_api import (
    ARTIFACT_ABSENT,
    GitLabApiError,
    GitLabProjectApi,
    decode_json,
    verified_native_pipeline,
)
from scripts.lib.gitlab_artifacts import keep_job_artifacts
from scripts.lib.ipam.allocation import (
    complete_request,
    fingerprint,
    never_started_absence,
    sweep_cluster_tag,
)
from scripts.lib.ipam.configuration import client_from_environment
from scripts.lib.ipam.inventory import inventory
from scripts.lib.ipam.models import (
    AllocationOutcome,
    AllocationReceipt,
    Client,
    PoolConfig,
)
from scripts.lib.ipam.ownership import ROLES
from scripts.lib.ipam.resolution import (
    accepted_allocation_receipt,
    complete_verified_request,
)
from scripts.lib.ipam.runtime import PoolReadObservation, selected_pool_config
from scripts.lib.ipam.selection import parse_request
from scripts.lib.k8s.cluster_access import document_from_receipt
from scripts.lib.k8s.cluster_state.backend import StateRepository
from scripts.lib.k8s.cluster_state.cli import main as state_main
from scripts.lib.k8s.cluster_state.contracts import (
    STATE_FAILURES,
    ClaimField,
    StateConflict,
    StateError,
    StateManifest,
    StorageIdentity,
    claim_path,
    stored_claim,
)
from scripts.lib.k8s.cluster_state.credentials import (
    NativeKeyTools,
    attempt_access_directory,
    prepare_credentials,
    read_attempt_credentials,
    retire_attempt_credentials,
    verify_original_installer_kubeconfig,
)
from scripts.lib.k8s.cluster_state.lifecycle import (
    StateQualification,
    StateRun,
    project_state_repository,
    state_repository,
)
from scripts.lib.k8s.cluster_state.workspace import (
    CLUSTERS_SUBDIRECTORY,
    INSTALLER_CLUSTER_NAME_KEY,
    INSTALLER_INFRA_ID_KEYS,
    INSTALLER_METADATA_FILE,
    RETAINED_IDENTITY_FILE,
    InstallerDirectory,
    completed_directory_name,
    list_installer_directories,
    operation_lock,
    remove_installer_directory,
    verify_workspace,
)
from scripts.lib.k8s.cluster_state.workspace import (
    DESTROY_COMPLETION as _DESTROY_COMPLETION,
)
from scripts.lib.k8s.cluster_workspace import WorkspaceConfig, WorkspaceSession
from scripts.lib.k8s.kubernetes_jobs import CLEANUP_RESERVE_SECONDS
from scripts.lib.native_job import registered_timeout
from scripts.lib.ocp.installer_observation import (
    COLLECTOR_PHASES,
    COLLECTOR_SMOKE_DIRECTORY,
    CollectorEvidence,
    InstallerEvidenceContext,
)
from scripts.lib.ocp.installer_observation import _time as observed_time
from scripts.lib.project_config import (
    PRISM_SUBNET_VARIABLE,
    STATE_REF_VARIABLE,
    OperationLimits,
    ci_key,
    project_name,
    read_yaml,
    required_env,
    required_positive_integer,
)
from scripts.lib.provider_timing import ACTIVE_PHASE, provider_phase
from scripts.lib.smoke.cluster_smoke import (
    INSTALL_CONFIG_BACKUP,
    INSTALLER_SHELL_LIBRARY,
    INSTALLER_SSH_KEY,
    _receipt,
    installed_candidate,
    read_provider_absence,
    retain_installed_credentials,
    run_cluster_smokes,
    store_installed_credentials,
    verify_stored_cluster_health,
    write_json,
)
from scripts.lib.smoke.smoke_aggregate import (
    DEPLOYMENT_REQUIRED_JOBS,
    AllocationDependency,
    _inventory_expectations,
    aggregate_pipeline,
)
from scripts.lib.smoke.smoke_contract import (
    ACCESS_FILE_GATE_IDS,
    ALLOCATION_JOB,
    ALLOCATION_RECEIPT,
    CALLER_SMOKE_CREATE_PIPELINE,
    CLEANUP_ARM_JOB,
    DESTROY_JOB,
    EVIDENCE_SCAN_TIMEOUT,
    JOB_FINISH_MARGIN,
    JOB_STARTED,
    JOB_TIMEOUT,
    NETWORK_PRESENT_JOB,
    REQUEST_ENV_KEYS,
    RUNTIME_JOBS,
    SSH_KEY_OPERATIONS,
    TARGET_GATE_IDS,
    PipelineSource,
)
from scripts.lib.smoke.toolbox_smoke import (
    make_smoke_record,
    smoke_record_accepted,
    validate_smoke_record,
    write_smoke,
)
from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_openshift import _scan, resolve_run_identity
from scripts.lib.toolbox.toolbox_process import run_command
from scripts.lib.toolbox.toolbox_promotion import STATE_AUTH, project_api

from .cluster_delete_replay import REPLAY_REVISION, completed_delete
from .cluster_delete_replay_providers import replay_provider_absence
from .cluster_dispatch import (
    DELETION_RECEIPT,
    LIFECYCLE_RESULT,
    RequestBinding,
    RequestDocument,
    VariableType,
    _source_revision,
    _validated_document,
    decode_request,
)
from .cluster_journey import (
    native_install_result,
    native_job,
    verify_caller_pair,
)

if TYPE_CHECKING:
    from nutanix_prism_common import VmDeletionResult

    from scripts.lib.dhcp.dhcp_access import DhcpAccess
    from scripts.lib.dhcp.dhcp_cleanup import LeaseCapture
    from scripts.lib.k8s.cluster_cleanup import (
        ScheduledAttempt,
        ScheduledOriginalSource,
        ScheduledProviderResult,
    )
    from scripts.lib.k8s.cluster_state.contracts import StateSnapshot
    from scripts.lib.toolbox.toolbox_output import NativeRunner

_INSTALLER_NEVER_STARTED: Final = "installer_never_started"
_DHCP_CLEANUP: Final = "dhcpCleanup"
_DELETE_NETWORK_FIELDS: Final = (
    "MACHINE_NETWORK_CIDR",
    DnsInputField.API_VIP,
    DnsInputField.INGRESS_VIP,
)
# Evidence file with warning-line counts from native command output.
# Private caller input prepare writes under .caller-requests/<fqdn>/<pipeline>/.
PRIVATE_INPUT_FILE: Final = "resolved.json"
# Plan cluster.reservations.scheduled writes under --output before its first
# write; .gitlab/ci/lifecycle.yml keeps it as a job artifact.
DANGLING_PLAN_FILE: Final = "dangling-objects-plan.json"
# Failure finish_scheduled_dns_deletions returns for a cluster whose names
# still answer at the read servers when the shared deadline expires.
SCHEDULED_DNS_RECORDS_REMAIN: Final = "scheduled DNS names still return records"
# Refusals of finish_create_deadline.
FINISH_BUDGET_SPENT: Final = "finish-create job budget is spent"
FINISH_HEALTH_UNRETAINED: Final = (
    "cleanup supervisor did not retain this cluster as healthy"
)


class ScheduledOperation(StrEnum):
    """Name the --operation value of each protected schedule job.

    .gitlab/ci/lifecycle.yml passes it as LIFECYCLE_OPERATION.
    """

    PROVIDERS = "scheduled-providers"
    RETIREMENT = "scheduled-retirement"
    RESERVATIONS = "scheduled-reservations"


SCHEDULED_OPERATIONS: Final = tuple(ScheduledOperation)


def observed_command(arguments, command, **options):
    """Run a native command and count only our own warning lines in its output.

    Lines another program wrote (ssh-keygen, oc, openshift-install) are counted
    in arguments.native_warnings and written to OTHER_PROGRAM_WARNINGS_NOTE.
    """
    result = run_command(command, **options)
    tally = getattr(arguments, "native_warnings", None)
    if tally is None:
        tally = arguments.native_warnings = WarningTally()
    arguments.smoke_warnings = getattr(arguments, "smoke_warnings", 0) + tally(
        result.stdout
    )
    return result


def lifecycle_required_jobs(action):
    """Select the existing required lifecycle evidence for one caller action."""
    required = [
        *DEPLOYMENT_REQUIRED_JOBS,
        NETWORK_PRESENT_JOB,
        *RUNTIME_JOBS,
        "cluster.request",
        "cluster.prepare",
    ]
    required.extend(
        (
            CLEANUP_ARM_JOB,
            "vip.allocate",
            "cluster.install",
            "cluster.state.readback",
            "cluster.cleanup",
        )
        if action == "create"
        else ("cluster.destroy", "vip.retire")
    )
    return required


def allocation_dependency_for_pipeline(
    arguments, environment, api, submitted, resolved, pipeline_id
):
    """Bind one native allocation producer for current or referenced acceptance."""
    jobs = [
        job
        for job in api.collection(f"/pipelines/{pipeline_id}{NON_RETRIED_JOBS_QUERY}")
        if job.get("name") == "vip.allocate"
    ]
    if len(jobs) != 1:
        raise StateError("allocation native producer is missing or duplicated")
    client = client_from_environment(environment)
    return AllocationDependency(
        str(pipeline_id),
        jobs[0]["id"],
        None,
        submitted,
        resolved,
        selected_pool_config(arguments.inventory, environment, client=client),
        client,
    )


def observe_pipeline_dns(
    arguments, environment, context, resolved, pipeline_id, provider_context=None
):
    """Reuse native DNS observation for the current or explicit reference pipeline."""
    api = project_api(environment)
    if provider_context is None:
        provider_context = context["dns_provider"]
    deadline = time.monotonic() + max(1, context["deadline_epoch"] - time.time())
    provider = GitLabProjectApi.from_project_path(
        required_env(environment, "CI_API_V4_URL"),
        provider_context["project_path"],
        Path(required_env(environment, "STATE_WRITE_AUTH_FILE")).read_text().strip(),
        deadline=deadline,
    )
    target = PipelineTarget(
        provider_context["project_id"],
        provider_context["ref"],
        provider_context["sha"],
        PipelineSource.PIPELINE,
    )
    return observe_native_dns(
        api,
        provider,
        pipeline_id=pipeline_id,
        commit=context["source_sha"],
        ref=required_env(environment, "CI_COMMIT_REF_NAME"),
        target=target,
        resolved=resolved,
        action=DNS_UPSERT_ACTION
        if context["action"] == "create"
        else DNS_DELETE_ACTION,
        ttl=arguments.ttl,
        require_absent=REPLAY_REVISION in context,
        deadline=deadline,
    )


def lifecycle_aggregate(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    context: Mapping[str, object],
    resolved: Mapping[str, object],
    identity: RunIdentity,
    submitted: Mapping[str, object],
) -> tuple[dict[str, object], CollectorEvidence | None]:
    """Return the aggregate summary and retain installer evidence for the caller.

    :param arguments: Lifecycle paths and operation limits.
    :param environment: Native job configuration.
    :param context: Verified preparation and pipeline identity.
    :param resolved: Original resolved installer input.
    :param identity: Independently verified runner and Standards identity.
    :param submitted: Original caller input before allocation.
    :returns: Published aggregate fields and in-memory verified installer evidence.
    """
    from scripts.lib.k8s.cluster_cleanup import RESUME_PIPELINE_INPUT

    api = project_api(environment)
    pipeline_id = str(context["pipeline_id"])
    required = lifecycle_required_jobs(context["action"])
    if RESUME_PIPELINE_INPUT in context:
        required.append(CLEANUP_ARM_JOB)
    allocation = (
        allocation_dependency_for_pipeline(
            arguments, environment, api, submitted, resolved, pipeline_id
        )
        if context["action"] == "create"
        else None
    )
    result = aggregate_pipeline(
        api,
        read_yaml(arguments.root / "inventory/ci/smoke-tests.yaml"),
        pipeline_id=pipeline_id,
        commit=context["source_sha"],
        standards_revision=identity.standards_revision,
        expected_runner_digest=required_env(
            environment, "K8S_DEPLOYER_TOOLBOX_BOOTSTRAP_IMAGE"
        ).rsplit("@", 1)[-1],
        required_jobs=required,
        output=arguments.output / "aggregate",
        allocation=allocation,
        installer=(
            InstallerEvidenceContext(
                arguments.root, resolved, arguments.operation_limits
            )
            if context["action"] == "create"
            else None
        ),
    )
    if result.status != "passed" or result.candidate_digest != identity.runner_digest:
        raise StateError("required lifecycle job evidence was not accepted")
    dns = observe_pipeline_dns(
        arguments, environment, context, resolved, context["pipeline_id"]
    )
    write_json(arguments.output / "dns-native.json", dns)
    if REPLAY_REVISION in context and any(
        item["records"]["dns-operation"]["result"] != "ABSENT"
        for item in dns["operations"]
    ):
        raise StateConflict("repeat delete DNS reported a provider write")
    return (
        {
            "status": result.status,
            "required_jobs": required,
            "accepted_jobs": result.job_count,
            "candidate_digest": result.candidate_digest,
            "dns_bridge_job_id": dns["bridge_job_id"],
        },
        result.installer_evidence,
    )


def verify_configured_lifecycle(arguments, environment, project):
    """Bind both lifecycle routes to the configured state and DNS authorities."""
    if (
        arguments.state_project_id
        != required_positive_integer(environment, ci_key(project, "STATE_PROJECT_ID"))
        or arguments.ttl
        != required_positive_integer(environment, ci_key(project, "DNS_TTL"))
        or arguments.provider_project
        != required_env(environment, ci_key(project, "DNS_PROJECT"))
    ):
        raise StateError(
            "lifecycle arguments differ from their configured CI authority"
        )


def run_registered_phase(arguments, environment):
    """Publish the existing registered envelope from actual phase observations."""
    job = required_env(environment, "CI_JOB_NAME")
    project = project_name(arguments.root)
    arguments.operation_limits = OperationLimits.from_environment(environment, project)
    registered_timeout(arguments.root, environment, job)
    verify_configured_lifecycle(arguments, environment, project)
    registry = read_yaml(arguments.root / "inventory/ci/smoke-tests.yaml")
    expectation = _inventory_expectations(registry, (job,))[job]
    selected = next(
        record for record in registry["spec"]["tests"] if record["name"] == job
    )
    tools = all(shutil.which(tool) for tool in selected["requiredTools"])
    arguments.smoke_warnings = 0
    arguments.native_warnings = WarningTally()
    arguments.installer_warning_counts = (0, 0)
    accepted_warnings = 0
    arguments.smoke_temporary = []
    error = None
    checks = dict.fromkeys(
        ("startup", "tools", "entrypoint", "negative_path", "readback", "cleanup"),
        False,
    )
    checks["tools"] = tools
    try:
        if not tools:
            raise StateError("registered lifecycle tools are unavailable")
        rejected = dict(environment)
        digest = rejected.get(REQUEST_ENV_KEYS[1], "")
        rejected[REQUEST_ENV_KEYS[1]] = ("1" if digest == "0" * 64 else "0") * 64
        try:
            caller(arguments.root, rejected)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError):
            checks["negative_path"] = True
        if not checks["negative_path"]:
            raise StateError("caller digest rejection did not fail closed")
        if arguments.operation in ("arm-cleanup", "cleanup"):
            from scripts.lib.k8s.cluster_cleanup import (
                arm_supervisor,
                collect_supervisor,
            )

            (
                arm_supervisor
                if arguments.operation == "arm-cleanup"
                else collect_supervisor
            )(arguments, environment)
        else:
            if arguments.operation == "finish-create":
                from scripts.lib.k8s.cluster_cleanup import finish_failed_create

                finish_failed_create(arguments, environment)
            (prepare if arguments.operation == "prepare" else execute)(
                arguments, environment
            )
        checks["entrypoint"] = True
        if arguments.operation == "create":
            phases = [
                validate_smoke_record(
                    decode_json(
                        (
                            arguments.output / COLLECTOR_SMOKE_DIRECTORY / filename
                        ).read_bytes()
                    )
                )
                for _, filename in COLLECTOR_PHASES
            ]
            checks["readback"] = all(
                smoke_record_accepted(record, accepted_warning_count=count)
                and record["checks"]["readback"]
                for record, count in zip(
                    phases, arguments.installer_warning_counts, strict=True
                )
            )
            accepted_warnings = sum(arguments.installer_warning_counts)
            arguments.smoke_warnings += sum(record["warnings"] for record in phases)
            checks["cleanup"] = all(
                record["checks"]["cleanup"] and not record["remaining_resources"]
                for record in phases
            )
        else:
            filename = {
                "arm-cleanup": "cleanup-arm.json",
                "cleanup": "cleanup.json",
                "prepare": "context.json",
                "verify": "state.json",
                "destroy": "deletion.json",
            }.get(arguments.operation, "result.json")
            observed = decode_json((arguments.output / filename).read_bytes())
            checks["readback"] = (
                observed.get("source_sha") == environment["CI_COMMIT_SHA"]
                and observed.get("pipeline_id") == int(environment["CI_PIPELINE_ID"])
                and observed.get("submitted_sha256") == environment[REQUEST_ENV_KEYS[1]]
                and (
                    arguments.operation == "prepare"
                    or observed.get("status") == "passed"
                )
            )
            if arguments.operation == "prepare" and observed["action"] == "create":
                private = Path(observed["private_input"])
                checks["readback"] = (
                    checks["readback"]
                    and hashlib.sha256(private.read_bytes()).hexdigest()
                    == observed["resolved_sha256"]
                )
            elif arguments.operation == "prepare":
                _, submitted = caller(arguments.root, environment)
                selected = observed["delete_network"]
                network = parse_request({**submitted, **selected}, explicit=True)
                checks["readback"] = (
                    checks["readback"]
                    and set(selected) == set(_DELETE_NETWORK_FIELDS)
                    and network.cluster == observed["cluster"]
                )
            elif arguments.operation == "destroy":
                proof = observed["deletionObservation"]
                checks["readback"] = checks["readback"] and (
                    (
                        proof.get("allInstallerOwnedResourceKindsVerified") is True
                        and proof.get("observedOwnedVMCount") == 0
                        and proof.get("observedOwnedImageCount") == 0
                    )
                    or never_started_absence(proof)
                )
            elif arguments.operation in ("finish-create", "finish-delete"):
                checks["readback"] = (
                    checks["readback"]
                    and observed.get("aggregate", {}).get("status") == "passed"
                )
            checks["cleanup"] = all(
                not path.exists() for path in arguments.smoke_temporary
            )
            if arguments.operation == "finish-create":
                context = decode_json((arguments.output / "context.json").read_bytes())
                checks["cleanup"] = (
                    checks["cleanup"] and not Path(context["private_input"]).exists()
                )
        if not checks["readback"] or not checks["cleanup"]:
            raise StateError(
                "lifecycle read-back or owned cleanup evidence is incomplete"
            )
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        KeyboardInterrupt,
        SystemExit,
    ) as failure:
        error = failure
    finally:
        delivery_input = getattr(arguments, "verified_delivery_input", None)
        if delivery_input is not None:
            try:
                delivery_input.unlink(missing_ok=True)
            except OSError as failure:
                error = error or failure
        identity = getattr(arguments, "native_identity", None)
        if identity is not None:
            checks["startup"] = bool(getattr(arguments, "native_pod_uid", ""))
            remaining = [
                "directory/" + str(path)
                for path in arguments.smoke_temporary
                if path.exists()
            ]
            arguments.output.mkdir(parents=True, exist_ok=True)
            (arguments.output / OTHER_PROGRAM_WARNINGS_NOTE).write_text(
                arguments.native_warnings.note_text(),
                encoding="utf-8",
            )
            sanitized, warnings = _scan(
                arguments.output,
                timeout=required_positive_integer(
                    environment, ci_key(project, EVIDENCE_SCAN_TIMEOUT)
                ),
            )
            record = make_smoke_record(
                job=job,
                smoke_class=expectation.smoke_class,
                identity=identity,
                job_id=environment["CI_JOB_ID"],
                run_id=environment["CI_PIPELINE_ID"] + "-" + environment["CI_JOB_ID"],
                candidate_digest=identity.runner_digest,
                checks=checks,
                warnings=arguments.smoke_warnings + warnings,
                accepted_warning_count=accepted_warnings,
                skipped_required_tests=0,
                remaining_resources=remaining,
                evidence_sanitized=sanitized,
            )
            write_smoke(arguments.root / expectation.evidence, record)
            if (
                not smoke_record_accepted(
                    record, accepted_warning_count=accepted_warnings
                )
                and error is None
            ):
                error = StateError(
                    "registered lifecycle smoke evidence was not accepted"
                )
    if error is not None:
        raise error


def caller(root: Path, environment: Mapping[str, str]):
    """Decode the existing exact-source transport without a checkout fallback."""
    request = decode_request(
        environment, binding=RequestBinding("CLUSTER_ACTION", *REQUEST_ENV_KEYS)
    )
    return request, _decode_caller_document(root, request)


def _decode_caller_document(
    root: Path, request: RequestDocument
) -> Mapping[str, object]:
    """Validate original caller bytes through the existing deployment schema."""
    submitted = decode_json(request.submitted_document)
    validate_input(submitted, load_schema(root / "spec.schema"), mode=InputMode.CALLER)
    return submitted


def scheduled_original_caller(
    root: Path,
    api: GitLabProjectApi,
    *,
    pipeline_id: int,
    cluster: str,
    source: str,
    deadline: float,
) -> tuple[RequestDocument, Mapping[str, object]]:
    """Recover the caller from verified native pipeline inputs after job expiry.

    :param api: Original project transport after checking the native pipeline.
    :param pipeline_id: Exact original create selected from retained state.
    :param cluster: Original FQDN selected from the immutable snapshot.
    :param source: Source commit independently verified on the original pipeline.
    :param deadline: Scheduled recovery API deadline.
    :returns: Original request transport and validated caller input.
    :raises StateError: Original transport is missing, ambiguous, or mismatched.
    """
    from scripts.lib.k8s.cluster_admission_route import original_pipeline_variables

    file_key, digest_key, source_key = REQUEST_ENV_KEYS
    expected = {
        "CLUSTER_ACTION": VariableType.ENVIRONMENT,
        file_key: VariableType.FILE,
        digest_key: VariableType.ENVIRONMENT,
        source_key: VariableType.ENVIRONMENT,
    }
    original: dict[str, str] = {}
    for record in original_pipeline_variables(api, pipeline_id, deadline):
        key = record.get("key")
        if key not in expected:
            continue
        value = record.get("value")
        if (
            key in original
            or record.get("variable_type") != expected[key]
            or not isinstance(value, str)
        ):
            raise StateError("scheduled original caller variable identity differs")
        original[key] = value
    if (
        original.keys() != expected.keys()
        or original["CLUSTER_ACTION"] != "create"
        or original[source_key] != source
    ):
        raise StateError("scheduled original caller transport differs")
    try:
        request = _validated_document(
            "create",
            source,
            base64.b64decode(original[file_key], validate=True),
            original[digest_key],
        )
        submitted = _decode_caller_document(root, request)
    except (RuntimeError, TypeError, ValueError, KeyError):
        raise StateError("scheduled original caller cannot be validated") from None
    target = submitted["cluster"]
    if target["name"] + "." + target["baseDomain"] != cluster:
        raise StateError("scheduled original caller names a different cluster")
    return request, submitted


def scheduled_original_pair(
    api: GitLabProjectApi,
    config: PoolConfig,
    submitted: Mapping[str, object],
    resolved: Mapping[str, object],
    *,
    pipeline_id: int,
    source: str,
    deadline: float,
    retained: Callable[[Path], bytes] | None = None,
) -> Mapping[str, int]:
    """Recover the original pair IDs from the exact native allocation receipt."""
    from scripts.lib.k8s.cluster_cleanup import original_artifact_bytes

    job = native_job(api, pipeline_id, ALLOCATION_JOB, source, deadline)
    endpoint = f"/jobs/{job['id']}/artifacts/{ALLOCATION_RECEIPT}"
    payload = original_artifact_bytes(api, endpoint, deadline, retained)
    allocation = accepted_allocation_receipt(decode_json(payload), config).to_dict()
    selected = parse_request(resolved, explicit=True)
    completed = complete_request(
        submitted, selected.network, selected.api, selected.ingress
    )
    expected_addresses = dict(zip(ROLES, (selected.api, selected.ingress), strict=True))
    if (
        allocation["sourceCommit"] != source
        or allocation["pipelineId"] != str(pipeline_id)
        or allocation["jobId"] != str(job["id"])
        or allocation["clusterFqdn"] != selected.cluster
        or allocation["submittedInputSha256"] != fingerprint(submitted)
        or allocation["resolvedInputSha256"] != fingerprint(completed)
        or any(
            allocation[role]["address"] != str(expected_addresses[role]) + "/32"
            for role in ROLES
        )
    ):
        raise StateError("scheduled original allocation and resolved input differ")
    return {role: allocation[role]["objectId"] for role in ROLES}


def scheduled_original_inputs(
    config: StateRun,
    api: GitLabProjectApi,
    attempt: ScheduledAttempt,
    snapshot: StateSnapshot,
    mount: Path,
    *,
    dns_ttl: int,
    deadline: float,
) -> tuple[ScheduledOriginalSource, Mapping[str, object], Mapping[str, object]]:
    """Read the exact original resolved bytes and native preparation on retry."""
    from scripts.lib.k8s.cluster_cleanup import (
        ScheduledOriginalSource,
        _read_original_create_input,
        original_preparation,
        retained_original_artifact,
    )

    original, submitted = scheduled_original_caller(
        config.root,
        api,
        pipeline_id=attempt.pipeline_id,
        cluster=attempt.cluster,
        source=attempt.source_sha,
        deadline=deadline,
    )
    job = native_job(
        api, attempt.pipeline_id, "cluster.prepare", attempt.source_sha, deadline
    )
    ref = job.get("ref")
    if not isinstance(ref, str) or not ref or job.get("tag") is not False:
        raise StateError("scheduled original preparation lacks its native branch")
    directory = mount / "clusters" / attempt.cluster
    identity = ScheduledOriginalSource(
        workspace_root=mount,
        fqdn=attempt.cluster,
        source_sha=attempt.source_sha,
        submitted_sha256=original.submitted_sha256,
        pipeline_id=attempt.pipeline_id,
        api_origin=config.api_origin,
        project_id=api.project_id,
        project=project_name(config.root),
        ref=ref,
        dns_ttl=dns_ttl,
        token=config.token,
        submitted_document=original.submitted_document,
    )
    _prefix, preparation = original_preparation(
        api,
        identity,
        (job,),
        deadline,
        retained=partial(retained_original_artifact, directory, snapshot),
    )
    if (
        preparation.get("action") != "create"
        or preparation.get("run_id") != snapshot.manifest.document["run"]["runID"]
        or preparation.get("installation_directory") != str(directory)
    ):
        raise StateError("scheduled original preparation names a different attempt")

    def recover() -> bytes:
        """Rebuild only after an original destroy completion and recheck its digest."""
        if not (directory / _DESTROY_COMPLETION).is_file():
            raise StateError("scheduled original private input is unavailable")
        return reconstruct_deleted_installer_input(
            config.root,
            submitted,
            directory,
            fqdn=attempt.cluster,
            source=attempt.source_sha,
        )

    resolved = _read_original_create_input(preparation, identity, recover=recover)
    validate_input(
        resolved,
        load_schema(config.root / "spec.schema"),
        mode=InputMode.RESOLVED,
        expected_action="create",
    )
    if parse_request(resolved, explicit=True).cluster != attempt.cluster:
        raise StateError("scheduled original resolved input names a different cluster")
    return identity, submitted, resolved


def complete_caller_input(
    request: RequestDocument,
    submitted: Mapping[str, object],
    inventory_path: Path | None,
    allocation_path: Path | None,
    environment: Mapping[str, str],
    *,
    directory: Path | None = None,
    retired_allocation: Callable[[PoolConfig], AllocationReceipt] | None = None,
    require_absent: bool = False,
) -> dict[str, object]:
    """Complete the verified caller through the existing allocation/read-back owner.

    :param request: Exact-source decoded caller transport.
    :param submitted: Schema-validated original caller mapping.
    :param inventory_path: Independently selected trusted pool inventory.
    :param allocation_path: Existing create allocation receipt, never a new claim.
    :param environment: Native job identity and existing NetBox credentials.
    :param directory: Verified original directory for retired-delete read-back.
    :param retired_allocation: Authenticated explicit-recovery allocation reader.
    :param require_absent: Require zero current claims for the original cluster after retirement.
    :returns: Detached completed caller with actual network and VIP values.
    """
    if request.action == "create":
        if allocation_path is None:
            raise StateError("create requires its existing allocation receipt")
        scope = (
            provider_phase("cluster.prepare.netbox")
            if inventory_path is None and ACTIVE_PHASE.get() is None
            else contextlib.nullcontext()
        )
        with scope:
            provider = client_from_environment(environment)
            client = (
                PoolReadObservation(provider) if inventory_path is None else provider
            )
            pool = selected_pool_config(inventory_path, environment, client=client)
            allocation = accepted_allocation_receipt(
                decode_json(allocation_path.read_bytes()), pool
            )
            document = allocation.to_dict()
            if document["sourceCommit"] != request.source_sha or document[
                "pipelineId"
            ] != str(int(required_env(environment, "CI_PIPELINE_ID"))):
                raise StateError("allocation belongs to another source or pipeline")
            return complete_verified_request(submitted, allocation, client)
    client = client_from_environment(environment)
    pool = selected_pool_config(inventory_path, environment, client=client)
    return retained_request(
        submitted,
        pool,
        client,
        directory=directory,
        retired_allocation=retired_allocation,
        require_absent=require_absent,
    )


def original_install_config(directory):
    """Read retained installer input without exposing malformed secret content."""
    try:
        original = read_yaml(directory / INSTALL_CONFIG_BACKUP)
    except yaml.YAMLError:
        raise StateError("original installer input is invalid") from None
    if not isinstance(original, Mapping):
        raise StateError("original installer input is invalid")
    return original


def _original_network(
    backup: Mapping[str, object],
) -> tuple[IPv4Network, IPv4Address, IPv4Address]:
    """Read the machine network, API VIP and ingress VIP from an installer backup.

    :param backup: Retained original installer configuration.
    :returns: Original network and ordered API and ingress addresses.
    """
    network = IPv4Network(backup["networking"]["machineNetwork"][0]["cidr"])
    nutanix = backup["platform"]["nutanix"]
    api = IPv4Interface(nutanix["apiVIPs"][0]).ip
    ingress = IPv4Interface(nutanix["ingressVIPs"][0]).ip
    return network, api, ingress


def retained_request(
    submitted: Mapping[str, object],
    config: PoolConfig,
    client: Client,
    *,
    directory: Path | None = None,
    retired_allocation: Callable[[PoolConfig], AllocationReceipt] | None = None,
    require_absent: bool = False,
) -> dict[str, object]:
    """Resolve deletion from existing ownership or authenticated returned originals.

    :param submitted: Original schema-validated caller document.
    :param config: Independently trusted current pool configuration.
    :param client: Read-only provider used for fresh ownership observations.
    :param directory: Original installer directory for ordinary completed delete.
    :param retired_allocation: Authenticated explicit-recovery allocation reader.
    :param require_absent: Require the original cluster assignment to be absent, allowing legitimate reuse.
    :returns: Detached completed caller, without allocation or metadata writes.
    :raises StateError: Neither original ownership nor authorized recovery exists.
    :raises IpamError: Original pair, caller or fresh provider identity differs.
    """
    request = parse_request(submitted)
    found = (
        []
        if require_absent
        else [
            (block, pair)
            for block in inventory(config, client).to_dict()["blocks"]
            for pair in block["pairs"]
            if pair["clusterFqdn"] == request.cluster
        ]
    )
    if not found and retired_allocation is not None:
        return complete_verified_request(
            submitted,
            retired_allocation(config),
            client,
            require_assignment=False,
        )
    if require_absent:
        raise StateError("absent assignment requires authenticated early recovery")
    if not found and directory is not None:
        original_native_identity(directory, request.cluster)
        network, api, ingress = _original_network(original_install_config(directory))
    elif len(found) != 1 or found[0][1]["state"] != "assigned":
        raise StateError("delete requires one independently verified retained pair")
    else:
        block, pair = found[0]
        network = IPv4Network(block["prefix"]["prefix"])
        api = IPv4Interface(pair["api"]["address"]).ip
        ingress = IPv4Interface(pair["ingress"]["address"]).ip
    if any(
        selected is not None and selected != observed
        for selected, observed in (
            (request.network, network),
            (request.api, api),
            (request.ingress, ingress),
        )
    ):
        raise StateError("delete caller differs from its retained NetBox assignment")
    return complete_request(submitted, network, api, ingress)


def original_native_identity(directory, fqdn):
    """Require the original native destroy completion and matching metadata."""
    retained = _receipt(directory / RETAINED_IDENTITY_FILE)
    metadata = _receipt(directory / INSTALLER_METADATA_FILE)
    completed = _receipt(directory / _DESTROY_COMPLETION)
    infrastructure = next(
        (metadata.get(key) for key in INSTALLER_INFRA_ID_KEYS if metadata.get(key)),
        None,
    )
    if (
        retained.get("clusterFQDN") != fqdn
        or retained.get("clusterName") != fqdn.split(".", 1)[0]
        or retained.get("clusterName") != metadata.get(INSTALLER_CLUSTER_NAME_KEY)
        or not isinstance(infrastructure, str)
        or not infrastructure
        or retained.get("infrastructureID") != infrastructure
        or completed.get("gate") != "installer.destroy.completed"
        or completed.get("status") != "passed"
        or completed.get("nativeDestroyCompleted") is not True
        or completed.get("vmAbsenceVerified") is not True
    ):
        raise StateError("original completed deletion identity is unproven")
    return retained, metadata


def completed_provider_absence(
    root, resolved, directory, fqdn, deadline, *, arguments=None
):
    """Read the original provider without modifying completed installer evidence."""
    retained, metadata = original_native_identity(directory, fqdn)
    central = {
        "address": resolved["PRISM_CENTRAL_ADDRESS"],
        "port": resolved["PRISM_CENTRAL_PORT"],
    }
    element = {
        "address": resolved["PRISM_ELEMENT_ADDRESS"],
        "port": resolved["PRISM_ELEMENT_PORT"],
        "uuid": resolved["PRISM_ELEMENT_UUID"],
    }
    if (
        retained.get("prismCentral") != central
        or retained.get("prismElement") != element
    ):
        raise StateError("completed deletion requires its original Prism target")
    runner = run_command if arguments is None else partial(observed_command, arguments)
    proof = read_provider_absence(
        root,
        resolved,
        metadata,
        retained["infrastructureID"],
        timeout=max(1, int(deadline - time.monotonic())),
        execute=runner,
        temporary_paths=getattr(arguments, "smoke_temporary", None),
    )
    return {**proof, "prismCentral": central, "prismElement": element}


def retire_owned_attempt_inputs(
    workspace_root: Path, fqdn: str, pipeline_id: int | str, source_commit: str
) -> bool:
    """Retire exact private inputs after the caller proves owned-resource absence.

    :param workspace_root: Existing verified PVC mount.
    :param fqdn: Full identity whose original resources were independently deleted.
    :param pipeline_id: Original create pipeline from native authority or its manifest.
    :param source_commit: Source bound by that same original authority.
    :returns: Whether matching private files were removed; absence is a no-op.
    :raises StateError: A private set is incomplete, changed or belongs to another run.
    """
    attempt_identity = {
        "clusterFQDN": fqdn,
        "pipelineID": str(pipeline_id),
        "sourceCommit": source_commit,
    }
    directory = attempt_access_directory(workspace_root, fqdn, pipeline_id)
    originals = read_attempt_credentials(
        fqdn, directory, expected_identity=attempt_identity, missing_ok=True
    )
    if originals is None:
        return False
    return retire_attempt_credentials(
        fqdn,
        directory,
        expected_identity=attempt_identity,
        expected=originals,
    )


def retire_private_input(
    mount: Path,
    fqdn: str,
    pipeline_id: int | str,
    source_commit: str,
    expected_sha256: str,
) -> None:
    """Retire one verified caller input, its private originals and empty directories.

    :param mount: Existing verified workspace mount, which is never pruned.
    :param fqdn: Caller identity authenticated before this cleanup.
    :param pipeline_id: Native producer owning this private run.
    :param source_commit: Source bound by the same native authority.
    :param expected_sha256: Authenticated resolved-input digest.
    :raises StateError: Input, path, run contents or independent absence differs.
    """
    try:
        access = attempt_access_directory(mount, fqdn, pipeline_id)
        private_input = access.parent / PRIVATE_INPUT_FILE
        directories = (access, *private_input.parents[:3])
        if (
            private_input.is_symlink()
            or any(
                path.is_symlink() or (path.exists() and not path.is_dir())
                for path in directories
            )
            or (private_input.exists() and not private_input.is_file())
        ):
            raise StateError("private caller input path is unsafe")
        if (
            not isinstance(expected_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None
        ):
            raise StateError("private caller input digest is invalid")
        run_directory = private_input.parent
        if not run_directory.exists():
            return
        if {path.name for path in run_directory.iterdir()} - {
            private_input.name,
            access.name,
        }:
            raise StateError("private caller input run contains unexpected files")
        if (
            private_input.exists()
            and hashlib.sha256(private_input.read_bytes()).hexdigest()
            != expected_sha256
        ):
            raise StateError("private caller input changed before retirement")
        retire_owned_attempt_inputs(mount, fqdn, pipeline_id, source_commit)
        if access.exists():
            access.rmdir()
        if private_input.exists():
            private_input.unlink()
        run_directory.rmdir()
        try:
            run_directory.parent.rmdir()
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
        if run_directory.exists() or run_directory.is_symlink():
            raise StateError("private caller input run directory remains")
    except StateError:
        raise
    except OSError:
        raise StateError("private caller input retirement failed") from None


def finish_failed_prepare_cleanup(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    request: RequestDocument,
    fqdn: str,
    mount: Path,
    proof: Mapping[str, object],
    *,
    deadline: float,
) -> None:
    """Authenticate the original prepare before retiring its private failed attempt.

    A successful original ``cluster.prepare`` publishes the private input and its
    digest, so the whole run directory is retired after a hash check. When that
    job is absent or ended without success (for example DNS configuration failed
    after the SSH originals were written), only the attempt's SSH originals are
    retired, as on main; on the ordinary delete path the cleanup supervisor
    removes ``resolved.json`` after the delete pipeline passes.

    :param arguments: Existing lifecycle and state-project selection.
    :param environment: Current native deletion environment.
    :param request: Validated current caller transport binding.
    :param fqdn: Exact caller cluster selected by the deletion.
    :param mount: Verified original workspace mount.
    :param proof: Fresh never-started proof following DNS and VIP acceptance.
    :param deadline: Existing deletion deadline, unchanged for artifact reads.
    :raises StateError: Original native authority, input or retirement is unproven.
    """
    from scripts.lib.k8s.cluster_cleanup import (
        PREPARE_JOB,
        UNSUCCESSFUL_TERMINAL_STATES,
        original_preparation,
        original_preparation_authority,
    )

    try:
        if not never_started_absence(proof):
            raise StateError("failed-prepare cleanup lacks never-started authority")
        original_id = proof["originalPipelineId"]
        api, identity, jobs = original_preparation_authority(
            arguments, environment, request, fqdn, mount, proof, deadline
        )
        preparation = [job for job in jobs if job.get("name") == PREPARE_JOB]
        if not preparation or (
            len(preparation) == 1
            and preparation[0].get("status") in UNSUCCESSFUL_TERMINAL_STATES
        ):
            retire_owned_attempt_inputs(
                mount, fqdn, original_id, proof["originalSourceCommit"]
            )
            return
        _prefix, original = original_preparation(api, identity, jobs, deadline)
        private_input = (
            attempt_access_directory(mount, fqdn, original_id).parent
            / PRIVATE_INPUT_FILE
        )
        digest = original.get("resolved_sha256")
        if (
            original.get("action") != "create"
            or original.get("private_input") != str(private_input)
            or not isinstance(digest, str)
        ):
            raise StateError("failed-prepare original private input identity differs")
        retire_private_input(
            mount, fqdn, original_id, proof["originalSourceCommit"], digest
        )
    except StateError:
        raise
    except STATE_FAILURES:
        raise StateError("failed-prepare cleanup authority is unproven") from None


def finish_original_generation(
    repository: StateRepository,
    directory: Path,
    fqdn: str,
    proof: Mapping[str, object],
    *,
    rotate: bool,
) -> str:
    """Finish a proven deletion; preserve its bytes when starting a fresh install."""
    infrastructure = proof["infrastructureID"]
    if not isinstance(infrastructure, str) or not infrastructure:
        raise StateError("completed deletion infrastructure identity is invalid")
    destination = directory.with_name(completed_directory_name(fqdn, infrastructure))
    if directory.is_symlink() or not directory.is_dir():
        raise StateConflict(
            "completed original directory is not ordinary retained state"
        )
    if rotate and (destination.exists() or destination.is_symlink()):
        raise StateConflict("completed native directory destination already exists")
    originals = repository.read_credential_receipt(fqdn)
    snapshot = repository.read(fqdn)
    if originals.state_commit is not None:
        if snapshot is None:
            raise StateError("completed access retirement requires original state")
        verify_original_installer_kubeconfig(directory, originals)
        repository.retire_credentials(fqdn, originals, expected_state=snapshot)
    if snapshot is not None:
        repository.remove(snapshot)
    if repository.read(fqdn) is not None:
        raise StateError("completed cluster state remains in GitLab")
    if rotate:
        directory.rename(destination)
    return str(destination) if rotate else str(directory)


def verify_scheduled_dhcp_exclusion(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    resolved: Mapping[str, object],
    deadline: float,
) -> None:
    """Read the live selected DHCP range before an exact scheduled VIP return."""
    from scripts.lib.dhcp.dhcp_access import (
        DHCP_LEASE_FILE,
        access_from_environment,
        preflight_from,
    )
    from scripts.lib.dhcp.dhcp_cleanup import capture_leases
    from scripts.lib.dhcp.dhcp_config import vips_outside_pool
    from scripts.lib.k8s.cluster_cleanup import bounded_cleanup_command

    project = project_name(arguments.root)
    preflight = preflight_from(environment, project, resolved)
    capture = capture_leases(
        access_from_environment(environment, project),
        config_file=preflight.config_file,
        lease_file=required_env(environment, ci_key(project, DHCP_LEASE_FILE)),
        vlan=preflight.vlan,
        nics=(),
        execute=partial(bounded_cleanup_command, arguments, deadline),
    )
    if len(preflight.vips) != len(ROLES) or not vips_outside_pool(
        capture.pool,
        IPv4Network(preflight.cidr),
        tuple(IPv4Address(vip) for vip in preflight.vips),
    ):
        raise StateError("scheduled original VIPs are not outside the live DHCP range")


def retire_verified_scheduled_attempts(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    repository: StateRepository,
    mount: Path,
    storage: StorageIdentity,
    *,
    resolve_original: Callable[
        [ScheduledAttempt, StateSnapshot, float], Mapping[str, object]
    ],
    verify_quiescence: Callable[[ScheduledAttempt, StateSnapshot, float], None],
    deadline: float,
) -> dict[int, ScheduledProviderResult]:
    """Return original VIPs under the native schedule, state and pool locks."""
    from scripts.lib.ipam.cli import (
        retire_scheduled_pair,
        scheduled_netbox_observations,
        verify_ci_context,
    )
    from scripts.lib.k8s.cluster_cleanup import (
        RecoveryProvider,
        read_scheduled_provider_receipt,
        read_scheduled_provider_results,
        run_scheduled_retirements,
        verify_original_worker_absence,
    )

    pool = selected_pool_config(arguments.inventory, environment)
    identity, context, _execution = verify_ci_context(
        arguments.root,
        environment,
        pool.manager,
        "retire",
        apply=True,
        scheduled_retirement=True,
    )
    if context is None:
        raise StateError("scheduled retirement lacks native resource-group authority")
    api = project_api(environment)
    report = read_scheduled_provider_receipt(
        arguments.root,
        api,
        source=identity.commit,
        ref=required_env(environment, "CI_COMMIT_REF_NAME"),
        pipeline_id=int(identity.pipeline_id),
        state_project_id=arguments.state_project_id,
        deadline=deadline,
    )
    attempts, provider_results = read_scheduled_provider_results(
        api, report, deadline=deadline
    )
    receipts = {row["originalPipelineId"]: row for row in report["attempts"]}
    client = client_from_environment(environment)
    project_path = required_env(environment, "CI_PROJECT_PATH")

    def retire(
        attempt: ScheduledAttempt,
        preceding: Mapping[RecoveryProvider, ScheduledProviderResult],
        attempt_deadline: float,
    ) -> Mapping[str, object]:
        row = receipts[attempt.pipeline_id]
        pair = row["pair"]
        prism = preceding[RecoveryProvider.PRISM].proof
        if not isinstance(pair, Mapping) or not isinstance(prism, Mapping):
            raise StateError("scheduled retirement lacks exact original pair or proof")
        directory = mount / "clusters" / attempt.cluster
        with operation_lock(directory):
            snapshot = repository.read(attempt.cluster)
            if snapshot is None or snapshot.commit != row["retainedStateCommit"]:
                raise StateConflict("scheduled retirement original checkpoint changed")
            original = snapshot.manifest.document
            if (
                snapshot.manifest.fqdn != attempt.cluster
                or snapshot.manifest.generation < attempt.generation
                or str(original["run"]["pipelineID"]) != str(attempt.pipeline_id)
                or str(original["run"]["jobID"]) != str(attempt.job_id)
                or original["identity"]["sourceCommit"] != attempt.source_sha
                or original["identity"]["inputFingerprint"] != attempt.input_fingerprint
                or original["identity"]["infrastructureID"]
                != prism.get("infrastructureID")
                or prism.get("originalSourceCommit") != attempt.source_sha
                or verify_workspace(mount, snapshot.manifest, storage) != directory
            ):
                raise StateError("scheduled retirement original identity differs")
            verify_quiescence(attempt, snapshot, attempt_deadline)
            verify_original_worker_absence(
                arguments.workspace_session, project_path, attempt.pipeline_id
            )
            original_input = resolve_original(attempt, snapshot, attempt_deadline)
            target = parse_request(original_input, explicit=True)
            if target.cluster != attempt.cluster:
                raise StateError("scheduled retirement resolved another cluster")
            dns = _dns_provider(arguments, environment, attempt_deadline)
            verify_scheduled_dns_quiescence(
                dns,
                required_env(environment, "DNS_PIPELINE_REF"),
                tuple(
                    DnsRequest(item.domain, item.host, item.target_ip, arguments.ttl)
                    for item in _dns_targets(original_input).selected
                ),
                attempt_deadline,
            )
            fresh = completed_provider_absence(
                arguments.root,
                original_input,
                directory,
                attempt.cluster,
                attempt_deadline,
                arguments=arguments,
            )
            if fresh.get("infrastructureID") != prism["infrastructureID"]:
                raise StateError("scheduled retirement Prism read-back differs")
            retired = retire_scheduled_pair(
                original_input,
                pool,
                client,
                context,
                fresh,
                pair,
                deadline=attempt_deadline,
                before_send=partial(
                    verify_scheduled_dhcp_exclusion,
                    arguments,
                    environment,
                    original_input,
                    attempt_deadline,
                ),
            )
            netbox = scheduled_netbox_observations(
                arguments.root, retired, pair, target
            )
            retire_owned_attempt_inputs(
                mount, attempt.cluster, attempt.pipeline_id, attempt.source_sha
            )
            finish_original_generation(
                repository, directory, attempt.cluster, fresh, rotate=False
            )
        return {
            "status": retired["status"],
            "outcome": retired["outcome"],
            "writes": retired["writes"],
            "clusterFqdn": attempt.cluster,
            "pair": dict(pair),
            "netBox": netbox,
        }

    return run_scheduled_retirements(
        attempts, provider_results, retire, deadline=deadline
    )


def prism_entities(
    environment: Mapping[str, str], project: str, deadline: float
) -> tuple[PrismEntity, ...]:
    """Read the complete Prism VM and image inventory through the shared client.

    :param environment: Protected CI Prism bindings.
    :param project: Project name for the configured request policy.
    :param deadline: Absolute monotonic deadline.
    :returns: Every VM with its categories, physical cluster, addresses,
        MACs and NIC subnets, then every image with its categories.
    :raises PrismError: A collection is incomplete or a response is invalid.
    """
    from nutanix_prism_common import (
        PrismClient,
        UrllibTransport,
        vm_addresses,
        vm_mac_addresses,
        vm_subnet_uuids,
    )

    from scripts.lib.nutanix.prism_connection import connection_options

    options = connection_options(environment, project, required_ca=True)
    client = PrismClient(options, transport=UrllibTransport(options, deadline=deadline))
    vms = tuple(
        PrismEntity(
            PrismKind.VM,
            vm.uuid,
            vm.name,
            vm.categories,
            vm.cluster_uuid,
            vm_addresses(vm),
            vm_mac_addresses(vm),
            vm_subnet_uuids(vm),
        )
        for vm in client.list_vm_inventory()
    )
    images = tuple(
        PrismEntity(PrismKind.IMAGE, image.uuid, image.name, image.categories)
        for image in client.list_image_inventory()
    )
    return (*vms, *images)


class RetainedStateField(StrEnum):
    """Name the evidence fields of one retained-state removal."""

    STATE_COMMIT = "stateCommit"
    REMOVAL_COMMIT = "removalCommit"
    ACCESS_RETIRED = "accessRetired"
    CLAIM_RELEASED = "claimReleased"


def remove_retained_state(
    repository: StateRepository,
    fqdn: str,
    *,
    verify_claim_owner_stopped: Callable[[Mapping[str, object], int], None],
) -> dict[str, object]:
    """Remove a dangling cluster's retained manifest, access files and dead claim.

    A create that fails before its release leaves its admission marker beside
    the access files, and only that owner may release it. Once the owner
    pipeline and its worker have stopped and no running request names the
    cluster, the collector binds the marker, re-checks the owner, retires the
    access files and releases the marker under its original commit. The
    manifest goes last, so a failure before it leaves the cluster listed for
    the next run.

    :param repository: Retained state repository.
    :param fqdn: Dangling cluster FQDN whose VMs, images and leases are gone.
    :param verify_claim_owner_stopped: Refuses the stored claim owner, given
        the pipeline that wrote the retained manifest, unless the owner and its
        worker have stopped and no running request names the cluster.
    :returns: The RetainedStateField evidence: the removed manifest commit, the
        removal commit, whether access files were retired and whether a dead
        claim was released.
    :raises StateError: The manifest is missing or a read-back fails.
    :raises StateConflict: The state or the claim changed, or its owner may
        still act.
    """
    snapshot = repository.read(fqdn)
    if snapshot is None:
        raise StateError("retained cluster directory has no state manifest")
    path = claim_path(fqdn)
    claim = repository.read_file(path)
    if claim is not None:
        retained_pipeline_id = snapshot.manifest.run_pipeline_id
        repository.bind_admission_claim(fqdn, path, *claim)
        verify_claim_owner_stopped(stored_claim(claim[0]), retained_pipeline_id)
    access = repository.read_credential_receipt(fqdn)
    if claim is not None:
        verify_claim_owner_stopped(stored_claim(claim[0]), retained_pipeline_id)
    retired = access.state_commit is not None and repository.retire_credentials(
        fqdn, access, expected_state=snapshot
    )
    if claim is not None:
        repository.release_admission_claim(
            path, claim[1], require_directory_absent=True
        )
    return {
        RetainedStateField.STATE_COMMIT: snapshot.commit,
        RetainedStateField.REMOVAL_COMMIT: repository.remove(snapshot),
        RetainedStateField.ACCESS_RETIRED: retired,
        RetainedStateField.CLAIM_RELEASED: claim is not None,
    }


def _deleted_owner_worker(
    api: GitLabProjectApi,
    owner: Mapping[str, object],
    retained_pipeline_id: int,
    deadline: float,
) -> int:
    """Prove the retained manifest's writer is the deleted claim owner's worker.

    A deleted owner pipeline can no longer name its worker, so the retained
    manifest's pipeline must prove the lineage itself: it is this project's
    pipeline at the claim's source and declares the owner as its admission
    parent (ADMISSION_PARENT_PIPELINE_ID). A manifest an earlier create wrote
    fails this, so a later create's live supervisor is never left unchecked.

    :param api: Deployment project that ran the owner pipeline.
    :param owner: Stored admission claim naming the deleted owner pipeline.
    :param retained_pipeline_id: Pipeline that wrote the retained manifest.
    :param deadline: Absolute monotonic deadline for the pipeline reads.
    :returns: The retained worker pipeline ID, whose objects are checked next.
    :raises StateError: The retained pipeline is gone, differs, or belongs to
        another owner, so the claim stays.
    :raises GitLabApiError: Another read of the retained pipeline fails.
    """
    from scripts.lib.k8s.cluster_admission_route import admission_parent_id

    try:
        worker = verified_native_pipeline(
            api,
            retained_pipeline_id,
            sha=owner[ClaimField.SOURCE_SHA],
            deadline=deadline,
        )
        parent_id = admission_parent_id(api, worker, deadline)
    except ValueError:
        raise StateError(
            "deleted claim owner's retained worker identity differs"
        ) from None
    except GitLabApiError as error:
        if error.status_code not in ARTIFACT_ABSENT:
            raise
        raise StateError(
            "deleted claim owner's retained worker is gone; its ownership is unproven"
        ) from None
    if parent_id != owner[ClaimField.PIPELINE_ID]:
        raise StateError("retained worker is not the deleted claim owner's child")
    return retained_pipeline_id


def verify_stopped_claim_owner(
    api: GitLabProjectApi,
    owner: Mapping[str, object],
    retained_pipeline_id: int,
    *,
    session: WorkspaceSession,
    project_path: str,
    running: Callable[[], frozenset[str]],
    deadline: float,
) -> None:
    """Refuse a claim owner pipeline that may still act on its cluster.

    A stopped create's cleanup supervisor may still be about to dispatch its
    delete, which needs the claim, so the owner's execution worker must have
    no live supervisor Job, Pod or input Secret. A deleted owner pipeline has
    stopped; the retained manifest's writer stands in for its worker only when
    that pipeline proves itself the owner's child (_deleted_owner_worker).

    :param api: Deployment project that ran the owner pipeline.
    :param owner: Stored admission claim naming the owner pipeline and cluster.
    :param retained_pipeline_id: Pipeline that wrote the retained manifest.
    :param session: Verified workspace session that reads the worker objects.
    :param project_path: Native project path that names the worker objects.
    :param running: Reads, now, the clusters that running requests name.
    :param deadline: Absolute monotonic deadline for the pipeline reads.
    :raises StateError: The pipeline is not the claim's owner, a deleted
        owner's worker is unproven, or the worker still has live objects.
    :raises StateConflict: The owner has not stopped, or a running request
        names the cluster.
    """
    from scripts.lib.k8s.cluster_admission_route import execution_pipeline
    from scripts.lib.k8s.cluster_cleanup import (
        FAILED_STATES,
        verify_original_worker_absence,
    )

    try:
        pipeline = verified_native_pipeline(
            api,
            owner[ClaimField.PIPELINE_ID],
            sha=owner[ClaimField.SOURCE_SHA],
            deadline=deadline,
        )
    except ValueError:
        raise StateError("cluster claim owner pipeline identity differs") from None
    except GitLabApiError as error:
        if error.status_code not in ARTIFACT_ABSENT:
            raise
        worker_id = _deleted_owner_worker(api, owner, retained_pipeline_id, deadline)
    else:
        if pipeline.get("status") not in FAILED_STATES:
            raise StateConflict("cluster claim owner pipeline has not stopped")
        try:
            worker = execution_pipeline(api, pipeline, deadline)
        except ValueError:
            raise StateError("cluster claim owner worker is unverified") from None
        worker_id = None if worker is None else worker["id"]
    if worker_id is not None:
        verify_original_worker_absence(session, project_path, worker_id)
    if owner[ClaimField.CLUSTER] in running():
        raise StateConflict("a running lifecycle request names the claimed cluster")


def _read_with_transient_retries(read: Callable[[], Any], *, deadline: float) -> Any:
    """Retry transient DNS read failures until the deadline, like _verify_queries.

    :param read: One complete read round; DnsReadTransientError is retried.
    :param deadline: Absolute monotonic deadline bounding the retries.
    :returns: The first successful round's value.
    :raises DnsReadTransientError: Transient failures outlasted the deadline.
    :raises PipelineObservationError: A read failed in a way a retry cannot fix.
    """
    started = None
    failures = 0
    while True:
        try:
            return read()
        except DnsReadTransientError as error:
            failures += 1
            now = time.monotonic()
            if now >= deadline:
                raise
            started = now if started is None else started
            print(
                DNS_READBACK_RETRY_LINE.format(
                    round=failures,
                    seconds=int(now - started),
                    cause=error,
                ),
                flush=True,
            )
            time.sleep(min(DNS_POLL_SECONDS, max(0.0, deadline - now)))


def _reservation_absence_proof(
    resolved: Mapping[str, object],
    *,
    deadline: float,
    zone_servers: bool = False,
) -> Mapping[str, object] | None:
    """Return the no-delete proof when every name is already absent.

    :param resolved: Cluster identity, both VIPs and the configured resolvers.
    :param deadline: Absolute monotonic deadline bounding transient retries.
    :param zone_servers: Read the zone's own name servers, as the scheduled
        reservation cleanup does, instead of the configured resolvers.
    :returns: Absence proof without provider operations, or None when any
        name still answers and the provider delete is required.
    :raises DnsReadTransientError: Transient read failures outlast the deadline.
    """
    plan = _scheduled_dns_plan(resolved, zone_servers=zone_servers)

    def round_reads() -> tuple[tuple[str, ...], tuple[DnsObservation, ...]]:
        """Read the wildcard answer and every record once per round."""
        return (
            _domain_wildcard_answer(plan.controls, plan.vip_addresses),
            _read_queries(plan.queries),
        )

    wildcard_answer, observed = _read_with_transient_retries(
        round_reads, deadline=deadline
    )
    if not _scheduled_dns_names_absent(observed, len(plan.queries), wildcard_answer):
        return None
    return {
        "status": "passed",
        "operations": [],
        "verifiedLookups": len(observed),
        "resolverFallback": list(wildcard_answer),
    }


def clear_reservation_dns(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    resolved: Mapping[str, object],
    *,
    deadline: float,
) -> Mapping[str, object]:
    """Prove a held pair's DNS names absent, deleting them through the provider first.

    :param arguments: Parsed lifecycle arguments naming the DNS provider.
    :param environment: Protected CI bindings.
    :param resolved: Cluster identity, both VIPs and the configured resolvers.
    :param deadline: Absolute monotonic deadline.
    :returns: Absence proof, with provider operations only when records existed.
    :raises StateError: The wildcard answer is unverified or the delete fails.
    :raises PipelineObservationError: A DNS read failed.
    """
    proof = _reservation_absence_proof(resolved, deadline=deadline, zone_servers=True)
    if proof is not None:
        return proof
    return delete_scheduled_dns(arguments, environment, resolved, deadline=deadline)


def begin_reservation_dns_cleanup(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    resolved: Mapping[str, object],
    *,
    deadline: float,
) -> DnsDispatch:
    """Prove a held pair's DNS absent, or dispatch its deletes without waiting.

    :param arguments: Parsed lifecycle arguments naming the DNS provider.
    :param environment: Protected CI bindings.
    :param resolved: Cluster identity, both VIPs and the configured resolvers.
    :param deadline: Absolute monotonic deadline.
    :returns: Completed proof, or the dispatched deletion for the shared wait.
    :raises StateError: The provider source is not the protected exact ref.
    :raises PipelineObservationError: A DNS read failed.
    """
    proof = _reservation_absence_proof(resolved, deadline=deadline, zone_servers=True)
    if proof is not None:
        return DnsDispatch(proof=proof)
    return DnsDispatch(
        pending=begin_scheduled_dns_deletion(
            arguments, environment, resolved, deadline=deadline
        )
    )


@dataclass(frozen=True, slots=True)
class DanglingSources:
    """Every source the dangling-object pass reads, bound once per run.

    :ivar pool: IPAM pool from the --inventory file.
    :ivar client: NetBox client from the NetBox bindings.
    :ivar repository: Retained state repository.
    :ivar environment: Job or operator environment with the source bindings.
    :ivar project: Project name, which selects the DHCP and Prism bindings.
    :ivar access: DHCP SSH access.
    :ivar dhcp_files: The DHCP configuration file, lease file and VLAN.
    :ivar execute: Native command runner charged to the deadline.
    :ivar active: Clusters that running lifecycle requests name, read once.
    :ivar booked: Infrastructure IDs each booked cluster recorded, read once.
    :ivar deployed: Booked clusters deployed with no delete attempt since.
    :ivar unrecorded: Booked clusters with an install that recorded no ID.
    :ivar subnet: Our Prism subnet UUID, from PRISM_SUBNET_VARIABLE.
    :ivar deadline: Absolute monotonic deadline.
    :ivar mount: The job's verified retained volume mount; None in plan mode,
        which then reports the installer directories unread.
    """

    pool: PoolConfig
    client: Client
    repository: StateRepository
    environment: Mapping[str, str]
    project: str
    access: DhcpAccess
    dhcp_files: Mapping[str, object]
    execute: NativeRunner
    active: frozenset[str]
    booked: Mapping[str, tuple[str, ...]]
    deployed: frozenset[str]
    unrecorded: frozenset[str]
    subnet: str
    deadline: float
    mount: Path | None = None

    def read_directories(self) -> tuple[InstallerDirectory, ...] | None:
        """List the installer directories on the retained volume.

        :returns: Every directory under the mount's clusters/ with the identity
            its metadata.json records; None without a mount.
        """
        return None if self.mount is None else list_installer_directories(self.mount)

    def read(self) -> Inventory:
        """Read NetBox, the DHCP pool, Prism, the state and the volume once each.

        A retained directory without a manifest has no recorded infrastructure
        ID; removing its state then fails on that cluster's row alone.

        :returns: The inventory with this run's requests and cluster book.
        """
        from scripts.lib.dhcp.dhcp_cleanup import read_pool_leases
        from scripts.lib.ipam.inventory import inspect_snapshot, read_snapshot

        netbox = read_snapshot(self.pool, self.client)
        pairs = held_pairs(inspect_snapshot(self.pool, netbox).to_dict())
        leases = read_pool_leases(self.access, **self.dhcp_files, execute=self.execute)
        entities = prism_entities(self.environment, self.project, self.deadline)
        retained = {}
        for fqdn in self.repository.retained_clusters():
            snapshot = self.repository.read(fqdn)
            retained[fqdn] = (
                None
                if snapshot is None
                else snapshot.manifest.document["identity"]["infrastructureID"]
            )
        known = (
            {pair.cluster for pair in pairs}
            | set(retained)
            | set(self.booked)
            | self.active
        )
        return Inventory(
            pairs,
            leases,
            entities,
            self.active,
            retained,
            self.booked,
            self.deployed,
            self.unrecorded,
            self.subnet,
            directories=self.read_directories(),
            tags=cluster_tags(self.pool.manager, netbox.tags, known),
        )


def dangling_sources(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    repository: StateRepository,
    pool: PoolConfig,
    *,
    pipeline_id: int | None,
    deadline: float,
    mount: Path | None = None,
) -> DanglingSources:
    """Bind every source once, reading the running requests and the book now.

    :param arguments: Lifecycle arguments with the checkout root.
    :param environment: Job or operator environment with the source bindings.
    :param repository: Retained state repository.
    :param pool: IPAM pool from the --inventory file.
    :param pipeline_id: The calling pipeline, skipped among running requests;
        None when the caller is not a pipeline.
    :param deadline: Absolute monotonic deadline.
    :param mount: The job's verified retained volume mount; None in plan mode.
    :returns: The bound sources.
    """
    from scripts.lib.dhcp.dhcp_access import (
        DHCP_CONFIG_FILE,
        DHCP_LEASE_FILE,
        access_from_environment,
        path_from_environment,
        vlan_from_environment,
    )
    from scripts.lib.k8s.cluster_cleanup import (
        active_cluster_requests,
        bounded_cleanup_command,
    )

    project = project_name(arguments.root)
    client = client_from_environment(environment)
    access = access_from_environment(environment, project)
    dhcp_files = {
        "config_file": path_from_environment(environment, project, DHCP_CONFIG_FILE),
        "lease_file": path_from_environment(environment, project, DHCP_LEASE_FILE),
        "vlan": vlan_from_environment(environment, project),
    }
    active = frozenset(
        active_cluster_requests(
            project_api(environment),
            project=project,
            pipeline_id=pipeline_id,
            deadline=deadline,
        )
    )
    book = cluster_book(arguments.root, repository).snapshot()
    booked = {
        cluster: tuple(sorted({entry.infrastructure_id for entry in entries} - {None}))
        for cluster, entries in book.items()
    }
    deployed = frozenset(
        cluster for cluster, entries in book.items() if in_service(entries)
    )
    unrecorded = frozenset(
        cluster for cluster, entries in book.items() if unrecorded_install(entries)
    )
    return DanglingSources(
        pool,
        client,
        repository,
        environment,
        project,
        access,
        dhcp_files,
        partial(bounded_cleanup_command, arguments, deadline),
        active,
        booked,
        deployed,
        unrecorded,
        required_env(environment, PRISM_SUBNET_VARIABLE),
        deadline,
        mount,
    )


def plan_dangling_objects(
    arguments: argparse.Namespace, sources: DanglingSources
) -> tuple[Inventory, Plan]:
    """Read every source once, decide every cluster and publish the plan.

    :param arguments: Lifecycle arguments with the --output directory.
    :param sources: Sources bound by dangling_sources.
    :returns: The inventory read and the plan written to DANGLING_PLAN_FILE.
    :raises PlanError: A source cannot attribute an object.
    """
    inventory = sources.read()
    plan = build_plan(inventory)
    write_json(arguments.output / DANGLING_PLAN_FILE, plan.to_dict())
    return inventory, plan


def plan_scheduled_reservations(
    arguments: argparse.Namespace, environment: Mapping[str, str]
) -> Plan:
    """Publish the plan the scheduled reservation job would apply, writing nothing else.

    The same reads and build_plan as collect_dangling_objects, from the same
    variables, without the resource group, the schedule check or any writer.
    The state project comes from --state-project-id, CI_API_V4_URL,
    STATE_WRITE_AUTH_FILE and STATE_REPOSITORY_REF.

    :param arguments: Lifecycle arguments with --inventory, --state-project-id
        and --output.
    :param environment: Operator or job environment with the job's bindings.
    :returns: The plan written to DANGLING_PLAN_FILE.
    :raises PlanError: A source cannot attribute an object.
    """
    from scripts.lib.ci_variables import configured_timeout
    from scripts.lib.ipam.cli import SCHEDULED_RESERVATION_JOB
    from scripts.lib.native_job import inventory_entry

    # The job's configured budget; its CI_JOB_TIMEOUT binding exists only in a job.
    _, seconds, _ = configured_timeout(
        arguments.root,
        environment,
        inventory_entry(arguments.root, SCHEDULED_RESERVATION_JOB),
    )
    deadline = time.monotonic() + seconds
    repository = project_state_repository(
        arguments.root,
        required_env(environment, "CI_API_V4_URL"),
        arguments.state_project_id,
        Path(required_env(environment, STATE_AUTH)).read_text().strip(),
        required_env(environment, STATE_REF_VARIABLE),
        deadline,
    )
    sources = dangling_sources(
        arguments,
        environment,
        repository,
        selected_pool_config(arguments.inventory, environment),
        pipeline_id=None,
        deadline=deadline,
    )
    return plan_dangling_objects(arguments, sources)[1]


def collect_dangling_objects(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    repository: StateRepository,
    *,
    mount: Path,
    deadline: float,
) -> tuple[dict[str, object], bool]:
    """Plan, delete and verify every object a dangling cluster left.

    The job holds the shared IPAM resource group, so no create gets past its
    VIP allocation while the pass runs. NetBox, the DHCP pool, Prism, the
    retained state and the volume's installer directories are read once
    before the first write and once again to verify; the running requests and
    the cluster book are read once, and the requests again under each
    directory's lock and at each check of a dead claim's owner. The plan is
    written to DANGLING_PLAN_FILE before the first write, by the same
    plan_dangling_objects the plan mode uses.
    Installer directories go after that second read, and a third listing
    verifies them.

    :param arguments: Parsed lifecycle arguments with the IPAM inventory path.
    :param environment: Protected CI bindings.
    :param repository: Retained state repository.
    :param mount: The job's verified retained volume mount.
    :param deadline: Absolute monotonic deadline.
    :returns: The plan, one result row per object and the verification, and
        whether every planned object is proved absent.
    :raises StateError: Native resource-group authority is unverified.
    :raises PlanError: A source cannot attribute an object.
    """
    from nutanix_prism_common import (
        ImageImportService,
        VmDeletionService,
        VmDeletionTarget,
        trust_sha256,
    )

    from scripts.lib.dhcp.dhcp_cleanup import (
        DELETED_VM_UUID,
        OwnedNic,
        capture_leases,
        release_leases,
    )
    from scripts.lib.ipam.cli import (
        retire_scheduled_pair,
        scheduled_netbox_observations,
        verify_ci_context,
    )
    from scripts.lib.k8s.cluster_cleanup import POLL_SECONDS, active_cluster_requests
    from scripts.lib.nutanix.prism_connection import connection_options
    from scripts.lib.nutanix.prism_stuck_upload import (
        cancel_stuck_uploads,
        delete_with_release,
    )
    from scripts.lib.ocp.installer_categories import installer_ownership

    pool = selected_pool_config(arguments.inventory, environment)
    identity, context, _execution = verify_ci_context(
        arguments.root,
        environment,
        pool.manager,
        "retire",
        apply=True,
        scheduled_reservation=True,
    )
    if context is None:
        raise StateError("scheduled reservation lacks native resource-group authority")
    resolvers = {
        key: required_env(environment, key)
        for key in (DnsInputField.RESOLVER_ONE, DnsInputField.RESOLVER_TWO)
    }
    sources = dangling_sources(
        arguments,
        environment,
        repository,
        pool,
        pipeline_id=int(identity.pipeline_id),
        deadline=deadline,
        mount=mount,
    )
    inventory, plan = plan_dangling_objects(arguments, sources)
    project, client, access = sources.project, sources.client, sources.access
    execute, dhcp_files = sources.execute, sources.dhcp_files
    options = connection_options(environment, project, required_ca=True)
    images = ImageImportService(options)
    source = required_env(environment, "CI_COMMIT_SHA")
    project_path = required_env(environment, "CI_PROJECT_PATH")
    trust = trust_sha256(options)

    def remaining() -> float:
        """Return the seconds left before the job deadline, at least one."""
        return max(1.0, deadline - time.monotonic())

    def capture(objects: ClusterObjects) -> LeaseCapture:
        """Capture a dangling cluster's leases before its VMs are deleted.

        :param objects: The cluster's objects from the plan.
        :returns: The capture of every lease the plan gave the cluster.
        """
        owners = {mac: vm.uuid for vm in objects.vms for mac in vm.macs}
        nics = tuple(
            OwnedNic(owners.get(lease.mac, DELETED_VM_UUID), lease.mac)
            for lease in objects.leases
        )
        return capture_leases(access, **dhcp_files, nics=nics, execute=execute)

    def delete_vms(targets: tuple[tuple[PrismEntity, str], ...]) -> VmDeletionResult:
        """Delete one cluster's VMs with every DELETE in flight at once.

        :param targets: Each VM with the infrastructure ID that owns it.
        :returns: One result per VM with its task and 404 read-back.
        :raises PrismError: A VM's identity or ownership read-back differs.
        """
        service = VmDeletionService(options)
        vm_plan = service.plan(
            tuple(
                VmDeletionTarget(
                    vm.uuid, vm.name, vm.cluster_uuid, installer_ownership(infra)
                )
                for vm, infra in targets
            ),
            source_revision=source,
            trust_sha256=trust,
            timeout_seconds=remaining(),
        )
        return service.apply_all(
            vm_plan,
            confirmation=vm_plan.fingerprint,
            source_revision=source,
            trust_sha256=trust,
            timeout_seconds=remaining(),
        )

    def delete_image(image: PrismEntity, infrastructure_id: str) -> dict[str, object]:
        """Delete one image that carries its installer ownership.

        An image whose delete waits behind an upload Prism left running is
        released first: that image's upload is cancelled, the waiting delete
        runs, and the image is read again until the library proves it absent.

        :param image: Image of a dangling cluster.
        :param infrastructure_id: Infrastructure ID that owns it.
        :returns: Prism deletion evidence with a 404 read-back, plus the
            cancelled uploads when a release was needed.
        :raises ImageDeletePendingError: The delete still waits and no upload of
            ours held it, or its wait after the release ran out.
        """
        return delete_with_release(
            lambda: images.delete_owned_image(
                image.uuid,
                image.name,
                installer_ownership(infrastructure_id),
                confirmation=image.uuid,
                timeout_seconds=remaining(),
            ).to_dict(),
            lambda: cancel_stuck_uploads(
                options,
                infrastructure_id,
                behind_delete=True,
                timeout_seconds=remaining(),
                image_ext_id=image.uuid,
            ),
            image.uuid,
            deadline=deadline,
            poll_seconds=POLL_SECONDS,
        )

    def begin_dns(pair: HeldPair) -> DnsDispatch:
        """Prove this pair's DNS names absent, or dispatch the deletes.

        :param pair: Held pair of a dangling cluster.
        :returns: Completed proof, or the dispatched deletion to await with
            every other cluster's in one shared DNS wait.
        """
        return begin_reservation_dns_cleanup(
            arguments, environment, {**pair.request(), **resolvers}, deadline=deadline
        )

    def finish_dns(
        pendings: tuple[object, ...],
    ) -> Sequence[Mapping[str, object] | str | BaseException]:
        """Await every dispatched deletion in one shared DNS wait.

        :param pendings: Dispatched deletions from begin_dns, in apply order.
        :returns: One absence proof, failure text or exception per deletion,
            in order.
        """
        deletions = tuple(
            item for item in pendings if isinstance(item, ScheduledDnsDeletion)
        )
        if len(deletions) != len(pendings):
            raise StateError("scheduled DNS pending deletion is unknown")
        return finish_scheduled_dns_deletions(deletions, deadline=deadline)

    def release(pair: HeldPair, proof: Mapping[str, object]) -> Mapping[str, object]:
        """Return this exact pair after fresh DHCP exclusion and read it back.

        :param pair: Held pair to return.
        :param proof: Absent-cluster proof from dangling_objects.absence_proof.
        :returns: NetBox observations of the returned pair.
        """
        request = pair.request()
        retired = retire_scheduled_pair(
            request,
            pool,
            client,
            context,
            proof,
            pair.object_ids,
            deadline=deadline,
            before_send=partial(
                verify_scheduled_dhcp_exclusion,
                arguments,
                environment,
                request,
                deadline,
            ),
        )
        return scheduled_netbox_observations(
            arguments.root,
            retired,
            pair.object_ids,
            parse_request(request, explicit=True),
        )

    def running() -> frozenset[str]:
        """Read, now, the clusters that running lifecycle requests name."""
        return frozenset(
            active_cluster_requests(
                project_api(environment),
                project=project,
                pipeline_id=int(identity.pipeline_id),
                deadline=deadline,
            )
        )

    def remove_directory(
        cluster: str, directory: InstallerDirectory
    ) -> Mapping[str, object]:
        """Delete one dead cluster's installer directory and read it back.

        :param cluster: Dangling cluster FQDN proved gone by the fresh read.
        :param directory: One of the cluster's planned directories.
        :returns: The removed path and its absence read-back.
        """
        return remove_installer_directory(mount, cluster, directory, running)

    def claim_owner_stopped(
        owner: Mapping[str, object], retained_pipeline_id: int
    ) -> None:
        """Refuse a dead create's claim while its owner or worker may still act.

        :param owner: Stored admission claim left beside the retained state.
        :param retained_pipeline_id: Pipeline that wrote the retained manifest.
        """
        verify_stopped_claim_owner(
            project_api(environment),
            owner,
            retained_pipeline_id,
            session=arguments.workspace_session,
            project_path=project_path,
            running=running,
            deadline=deadline,
        )

    def delete_tag(tag: ClusterTag) -> Mapping[str, object]:
        """Delete one unused cluster tag under the shared IPAM resource group.

        :param tag: Planned tag that no NetBox object carried.
        :returns: The deleted tag, proved absent by a fresh NetBox read.
        """
        return sweep_cluster_tag(pool, client, context, tag.slug, deadline=deadline)

    actions = CleanupActions(
        capture_leases=capture,
        delete_vms=delete_vms,
        delete_image=delete_image,
        release_leases=partial(release_leases, access, execute=execute),
        remove_state=partial(
            remove_retained_state,
            repository,
            verify_claim_owner_stopped=claim_owner_stopped,
        ),
        begin_dns=begin_dns,
        finish_dns=finish_dns,
        release_pair=release,
        remove_directory=remove_directory,
        delete_tag=delete_tag,
        # Prism, DHCP, NetBox and DNS errors are RuntimeError subclasses.
        failures=STATE_FAILURES,
    )
    rows = apply_cleanup(plan, inventory, actions)
    try:
        fresh = sources.read()
        rows = (*rows, *remove_directories(plan, rows, fresh, actions))
        verification = verify_cleanup(
            plan, rows, replace(fresh, directories=sources.read_directories())
        )
    except STATE_FAILURES as error:
        verification = unverified(error)
    report = {
        "plan": plan.to_dict(),
        "results": list(rows),
        "verification": verification,
        "changedCount": sum(row[ReportField.OUTCOME] in CHANGED for row in rows),
    }
    return report, verification[ReportField.COMPLETE] is True


def verify_scheduled_original_directory(
    repository: StateRepository,
    cluster: str,
    snapshot: StateSnapshot,
    *,
    mount: Path,
    storage: StorageIdentity,
) -> Path:
    """Require the unchanged original and its retained directory under the lock.

    The caller holds operation_lock on the returned directory. A retained
    identity file bound from metadata.json before its inventory checkpoint is
    accepted; the scheduled Prism pass records it.

    :param repository: Existing original state backend.
    :param cluster: Scheduled attempt cluster FQDN.
    :param snapshot: Original selected by the scheduled scan.
    :param mount: Mounted original retained volume.
    :param storage: Actual current PVC/PV UIDs.
    :returns: The verified original installer directory.
    :raises StateConflict: The original changed after the scan.
    :raises StateError: The retained directory differs from the original.
    """
    directory = mount / CLUSTERS_SUBDIRECTORY / cluster
    if repository.read(cluster) != snapshot:
        raise StateConflict("scheduled original changed before input read")
    if (
        verify_workspace(mount, snapshot.manifest, storage, unrecorded_bind=True)
        != directory
    ):
        raise StateError("scheduled original retained directory differs")
    return directory


def run_scheduled_providers(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    config: StateRun,
    identity: RunIdentity,
    repository: StateRepository,
    mount: Path,
    storage: StorageIdentity,
) -> Path:
    """Read the original scan and publish every attempt's provider result."""
    from scripts.lib.k8s.cluster_cleanup import (
        ScheduledAttemptContext,
        ScheduledProviderAttempt,
        ScheduledProviderSession,
        retained_original_artifact,
        run_scheduled_provider_passes,
        scan_scheduled_originals,
        verify_scheduled_original_quiescence,
        verify_scheduled_provider_job,
        write_scheduled_provider_receipt,
    )

    api = project_api(environment)
    deadline = config.deadline
    job_id = verify_scheduled_provider_job(
        api,
        identity,
        environment,
        runner_tag=required_env(
            environment, ci_key(project_name(arguments.root), "RUNNER_TAG")
        ),
        deadline=deadline,
    )
    revision, selected = scan_scheduled_originals(
        cluster_book(arguments.root, repository),
        repository,
        api,
        workspace_root=mount,
        storage=storage,
        deadline=deadline,
    )
    pool = selected_pool_config(arguments.inventory, environment)
    originals = {}
    pairs = {}
    sources = {}
    dns_provider = _dns_provider(arguments, environment, deadline) if selected else None
    for attempt, snapshot in selected:
        directory = mount / CLUSTERS_SUBDIRECTORY / attempt.cluster
        try:
            with operation_lock(directory):
                verify_scheduled_original_directory(
                    repository, attempt.cluster, snapshot, mount=mount, storage=storage
                )
                source, submitted, resolved = scheduled_original_inputs(
                    config,
                    api,
                    attempt,
                    snapshot,
                    mount,
                    dns_ttl=arguments.ttl,
                    deadline=deadline,
                )
                pairs[attempt.pipeline_id] = scheduled_original_pair(
                    api,
                    pool,
                    submitted,
                    resolved,
                    pipeline_id=attempt.pipeline_id,
                    source=attempt.source_sha,
                    deadline=deadline,
                    retained=partial(retained_original_artifact, directory, snapshot),
                )
                originals[attempt.pipeline_id] = ScheduledAttemptContext(
                    attempt, snapshot, resolved
                )
                sources[attempt.pipeline_id] = source
        except STATE_FAILURES:
            # Missing original authority is recorded against this attempt only.
            continue

    def verify_stopped(original, attempt_deadline):
        """Recheck producer quiescence while the existing state lock is held."""
        verify_scheduled_original_quiescence(
            api,
            sources[original.attempt.pipeline_id],
            original.attempt,
            original.snapshot,
            attempt_deadline,
            dns_project_id=dns_provider.project_id,
            resolved=original.resolved,
        )

    def delete_dns(original, attempt_deadline):
        """Use the provider's exact-owner delete, then read absence at the zone servers."""
        return delete_scheduled_dns(
            arguments, environment, original.resolved, deadline=attempt_deadline
        )

    session = ScheduledProviderSession(
        arguments,
        environment,
        repository,
        mount,
        storage,
        originals,
        verify_stopped=verify_stopped,
        delete_dns=delete_dns,
    )
    results = run_scheduled_provider_passes(
        tuple(attempt for attempt, _snapshot in selected),
        session.handlers(),
        deadline=deadline - CLEANUP_RESERVE_SECONDS,
        attempt_seconds=config.limits.total_seconds - CLEANUP_RESERVE_SECONDS,
    )
    rows = [
        ScheduledProviderAttempt(
            attempt,
            (
                originals[attempt.pipeline_id].snapshot.commit
                if attempt.pipeline_id in originals
                else snapshot.commit
            ),
            pairs.get(attempt.pipeline_id),
        )
        for attempt, snapshot in selected
    ]
    return write_scheduled_provider_receipt(
        arguments.root,
        arguments.output,
        source=identity.commit,
        project_id=api.project_id,
        pipeline_id=int(identity.pipeline_id),
        job_id=job_id,
        state_project_id=arguments.state_project_id,
        state_revision=revision,
        attempts=rows,
        results=results,
    )


def require_scheduled_operation(
    environment: Mapping[str, str], *, expected_job: str
) -> None:
    """Admit only the exact protected native job with no alternate caller input."""
    if (
        environment.get("CI_PIPELINE_SOURCE") != PipelineSource.SCHEDULE
        or environment.get("CI_COMMIT_REF_PROTECTED") != "true"
        or environment.get("CI_JOB_NAME") != expected_job
        or any(
            key in environment
            for key in ("CLUSTER_ACTION", "IPAM_ACTION", *REQUEST_ENV_KEYS)
        )
    ):
        raise StateError("lifecycle recovery requires its protected schedule job")


def run_scheduled_phase(
    arguments: argparse.Namespace, environment: Mapping[str, str]
) -> None:
    """Execute one registered native schedule phase and publish observed evidence."""
    from scripts.lib.ipam.cli import SCHEDULED_RESERVATION_JOB, SCHEDULED_RETIREMENT_JOB
    from scripts.lib.k8s.cluster_cleanup import (
        SCHEDULED_PROVIDER_JOB,
        verify_scheduled_original_quiescence,
    )
    from scripts.lib.native_job import publish_registered_record, registered_job

    if arguments.operation not in SCHEDULED_OPERATIONS:
        raise StateError("scheduled lifecycle operation is not registered")
    operation = ScheduledOperation(arguments.operation)
    is_provider = operation is ScheduledOperation.PROVIDERS
    is_reservation = operation is ScheduledOperation.RESERVATIONS
    job = {
        ScheduledOperation.PROVIDERS: SCHEDULED_PROVIDER_JOB,
        ScheduledOperation.RETIREMENT: SCHEDULED_RETIREMENT_JOB,
        ScheduledOperation.RESERVATIONS: SCHEDULED_RESERVATION_JOB,
    }[operation]
    require_scheduled_operation(environment, expected_job=job)
    root = arguments.root
    project = project_name(root)
    verify_configured_lifecycle(arguments, environment, project)
    seconds = registered_timeout(root, environment, job)
    config, identity, uid, storage, mount = configuration(
        root,
        arguments,
        environment,
        {
            "deadline_epoch": int(time.time()) + seconds,
            "run_id": required_env(environment, "CI_PIPELINE_ID"),
        },
    )
    native = registered_job(
        root, environment, job, resolve_identity=lambda *_args: (identity, uid)
    )
    if any(not shutil.which(tool) for tool in native.tools):
        raise StateError("scheduled recovery required tools are unavailable")
    try:
        require_scheduled_operation(
            {**environment, "CI_PIPELINE_SOURCE": PipelineSource.API}, expected_job=job
        )
    except StateError:
        negative_passed = True
    else:
        raise StateError("scheduled recovery admitted a non-scheduled source")
    repository = state_repository(config)
    arguments.smoke_temporary = []
    arguments.native_warnings = WarningTally()
    if is_provider:
        receipt = run_scheduled_providers(
            arguments, environment, config, identity, repository, mount, storage
        )
        report = decode_json(receipt.read_bytes())
        complete = report["scanComplete"] is True
        observation = {
            "scanRevision": report["stateRevision"],
            "attemptCount": len(report["attempts"]),
            "receiptSha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
        }
    elif is_reservation:
        observation, complete = collect_dangling_objects(
            arguments, environment, repository, mount=mount, deadline=config.deadline
        )
    else:
        api = project_api(environment)

        def read_original(attempt, snapshot, deadline):
            """Resolve original caller and retained preparation during this phase."""
            return scheduled_original_inputs(
                config,
                api,
                attempt,
                snapshot,
                mount,
                dns_ttl=arguments.ttl,
                deadline=deadline,
            )

        def verify_original(attempt, snapshot, deadline):
            """Read and verify the original closure before NetBox or state writes."""
            source, _submitted, resolved = read_original(attempt, snapshot, deadline)
            verify_scheduled_original_quiescence(
                api,
                source,
                attempt,
                snapshot,
                deadline,
                dns_project_id=_dns_provider(
                    arguments, environment, deadline
                ).project_id,
                resolved=resolved,
            )

        results = retire_verified_scheduled_attempts(
            arguments,
            environment,
            repository,
            mount,
            storage,
            resolve_original=lambda *inputs: read_original(*inputs)[2],
            verify_quiescence=verify_original,
            deadline=config.deadline,
        )
        observation = {
            "attempts": {
                str(pipeline): result.proof or {"failure": result.failure}
                for pipeline, result in results.items()
            },
            "attemptCount": len(results),
        }
        complete = all(result.passed for result in results.values())
    remaining = [
        "directory/" + str(path) for path in arguments.smoke_temporary if path.exists()
    ]
    record = publish_registered_record(
        root,
        environment,
        native,
        arguments.output,
        observation,
        {
            "entrypoint": True,
            "negative_path": negative_passed,
            "readback": complete,
            "cleanup": not remaining,
        },
        remaining_resources=remaining,
    )
    if not complete or not smoke_record_accepted(record, accepted_warning_count=0):
        raise StateError("scheduled recovery phase has incomplete verified results")


def publish_deletion(arguments, environment, context, proof):
    """Publish the original caller's native, independently observed deletion."""
    document = {
        "status": "passed",
        "action": "delete",
        "cluster": context["cluster"],
        "project_id": int(required_env(environment, "CI_PROJECT_ID")),
        "pipeline_id": context["pipeline_id"],
        "job_id": int(required_env(environment, "CI_JOB_ID")),
        "source_sha": context["source_sha"],
        "submitted_sha256": context["submitted_sha256"],
        "deletionObservation": proof,
    }
    write_json(arguments.output / "deletion.json", document)


def retain_lifecycle_artifact(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    context: Mapping[str, Any],
    deadline: float,
    *,
    deletion: Mapping[str, Any] | None = None,
) -> None:
    """Keep only the accepted native proof needed by the original generation."""
    if REPLAY_REVISION in context or context.get(_INSTALLER_NEVER_STARTED) is not None:
        return
    if deletion is None:
        artifact = decode_json(arguments.allocation.read_bytes())
        name, path = ALLOCATION_JOB, ALLOCATION_RECEIPT
        fields = ("clusterFqdn", "sourceCommit", "pipelineId", "jobId")
    else:
        if never_started_absence(deletion.get("deletionObservation")):
            return
        artifact = deletion
        name, path = DESTROY_JOB, DELETION_RECEIPT
        fields = ("cluster", "source_sha", "pipeline_id", "job_id")
    if not isinstance(artifact, Mapping) or any(
        str(artifact.get(key)) != str(context[expected])
        for key, expected in zip(
            fields[:3], ("cluster", "source_sha", "pipeline_id"), strict=True
        )
    ):
        raise StateError("artifact retention receipt belongs to another lifecycle")
    api = project_api(environment)
    keep_job_artifacts(
        api,
        job_id=int(artifact[fields[3]]),
        job_name=name,
        pipeline_id=context["pipeline_id"],
        commit=context["source_sha"],
        artifact_path=path,
        expected=artifact,
        deadline=deadline,
    )


def finish_create_deadline(
    root: Path, environment: Mapping[str, str], context: Mapping[str, object]
) -> int:
    """Give finish-create its own job budget once the supervisor retained health.

    The original create deadline belongs to the cleanup supervisor: past it, a
    create not yet verified healthy is cancelled and deleted. Measured against
    finish-create it also counts every queue and resource_group wait before
    this job, so a healthy cluster finished late was reported failed. Finish
    instead requires the collected supervisor outcome healthy-retained, after
    which no supervisor acts on the cluster, and runs on this job's own budget:
    GitLab's start time and timeout of this job, less the evidence scan and
    job finish margin that still run after the work.

    :param root: Checkout supplying the project name of the margin variables.
    :param environment: Native job variables of this finish-create job.
    :param context: Original lifecycle context prepare published.
    :returns: Absolute epoch deadline of this job's work.
    :raises StateError: The budget is spent, or the supervisor did not retain
        this exact cluster as healthy.
    """
    from scripts.lib.k8s.cluster_cleanup import (
        CleanupOutcome,
        collected_supervisor_outcome,
    )

    project = project_name(root)
    started = observed_time(required_env(environment, JOB_STARTED))
    deadline_epoch = int(
        started
        + required_positive_integer(environment, JOB_TIMEOUT)
        - required_positive_integer(environment, ci_key(project, EVIDENCE_SCAN_TIMEOUT))
        - required_positive_integer(environment, ci_key(project, JOB_FINISH_MARGIN))
    )
    remaining = deadline_epoch - time.time()
    if remaining <= 0:
        raise StateError(FINISH_BUDGET_SPENT)
    collected_supervisor_outcome(
        project_api(environment),
        pipeline_id=context["pipeline_id"],
        fqdn=context["cluster"],
        source_sha=context["source_sha"],
        submitted_sha256=context["submitted_sha256"],
        outcome=CleanupOutcome.HEALTHY,
        refusal=FINISH_HEALTH_UNRETAINED,
        deadline=time.monotonic() + remaining,
    )
    return deadline_epoch


def configuration(root, arguments, environment, context):
    """Bind native identity, original deadline and existing retained storage."""
    remaining = context["deadline_epoch"] - time.time()
    if remaining <= 0:
        raise StateError("original lifecycle deadline expired")
    print("LIFECYCLE: resolve native configuration", flush=True)
    config = StateRun(
        root,
        arguments.workspace,
        required_env(environment, "K8S_DEPLOYER_CI_NAMESPACE"),
        Path(required_env(environment, "K8S_DEPLOYER_BOOTSTRAP_KUBECONFIG")),
        arguments.output / "workspace",
        context["run_id"],
        required_env(environment, "TOOLBOX_CANDIDATE_IMAGE"),
        required_env(environment, "K8S_DEPLOYER_REGISTRY_SECRET"),
        environment.get("POD_NAME") or required_env(environment, "HOSTNAME"),
        arguments.state_project_id,
        required_env(environment, STATE_REF_VARIABLE),
        required_env(environment, "CI_API_V4_URL"),
        Path(required_env(environment, "STATE_WRITE_AUTH_FILE")).read_text().strip(),
        time.monotonic() + remaining,
        context["deadline_epoch"],
        environment,
        limits=OperationLimits.from_environment(environment, project_name(root)),
    )
    print("LIFECYCLE: verify native runner identity", flush=True)
    identity, uid = resolve_run_identity(
        root,
        environment,
        project_name(root),
        config.kubeconfig,
        config.namespace,
        config.image,
        deadline=config.deadline,
    )
    arguments.native_identity = identity
    arguments.native_pod_uid = uid
    observed = StateQualification(config)
    print("LIFECYCLE: verify original storage", flush=True)
    storage = observed.observe_storage()
    workspace = WorkspaceSession(
        WorkspaceConfig(
            root,
            config.kubeconfig,
            config.namespace,
            "",
            config.image,
            config.registry_secret,
            required_env(environment, "CI_PROJECT_PATH"),
            required_env(environment, "CI_COMMIT_REF_NAME"),
            config.pod_name,
            uid,
            required_env(environment, "CI_RUNNER_ID"),
            config.run_id,
            config.output,
            config.deadline_epoch,
        ),
        observed.documents,
        identity,
        project_api(environment),
    )
    print("LIFECYCLE: verify retained filesystem mount", flush=True)
    _pod, mount = workspace.verify_job_mount()
    arguments.workspace_session = workspace
    return config, identity, uid, storage, Path(mount)


def _dns_provider(arguments, environment, deadline: float) -> GitLabProjectApi:
    """Open the selected provider with the existing native credential owner."""
    return GitLabProjectApi.from_project_path(
        required_env(environment, "CI_API_V4_URL"),
        arguments.provider_project,
        Path(required_env(environment, "STATE_WRITE_AUTH_FILE")).read_text().strip(),
        deadline=deadline,
    )


def dns_configuration(
    resolved, arguments, environment, action, *, deadline, require_absent=False
):
    """Render native provider bridges using existing DNS request derivation."""
    provider = _dns_provider(arguments, environment, deadline)
    provider_ref = required_env(environment, "DNS_PIPELINE_REF")
    provider_sha = _source_revision(provider, provider_ref, deadline)
    targets = _dns_targets(resolved)
    declarations = targets.selected
    jobs = {"stages": ["dns"]}
    for number, request in enumerate(declarations):
        variables = native_request_variables(
            DnsRequest(request.domain, request.host, request.target_ip, arguments.ttl),
            action,
            provider_sha,
            require_absent=require_absent,
        )
        jobs[dns_record_bridge_name(number)] = {
            "stage": "dns",
            "inherit": {"variables": False},
            "variables": variables,
            "trigger": {
                "project": arguments.provider_project,
                "branch": provider_ref,
                "strategy": "mirror",
                "forward": {"yaml_variables": True, "pipeline_variables": False},
            },
        }
        if number and (action == DNS_DELETE_ACTION or request == targets.apps_wildcard):
            jobs[dns_record_bridge_name(number)]["needs"] = [
                dns_record_bridge_name(number - 1)
            ]
    destination = arguments.output / "dns.yml"
    destination.write_text(yaml.safe_dump(jobs, sort_keys=False), encoding="utf-8")
    return {
        "project_id": provider.project_id,
        "project_path": arguments.provider_project,
        "ref": provider_ref,
        "sha": provider_sha,
    }


def verify_scheduled_dns_quiescence(
    api: GitLabProjectApi,
    ref: str,
    requests: Sequence[DnsRequest],
    deadline: float,
) -> None:
    """Refuse an exact active provider delete across revisions of the same ref."""
    observation = api.request("GET", "", deadline=deadline)
    if (
        not isinstance(observation.data, Mapping)
        or observation.data.get("id") != api.project_id
    ):
        raise StateError("scheduled DNS provider project read-back differs")
    try:
        scan_started = parsedate_to_datetime(observation.headers["date"])
        if scan_started.tzinfo is None:
            raise ValueError("missing provider timezone")
    except (KeyError, TypeError, ValueError, OverflowError):
        raise StateError("scheduled DNS provider scan time is unverified") from None

    def candidates() -> Iterator[Mapping[str, object]]:
        """Cover nonterminal states and any transition between separate status reads."""
        query = {"ref": ref, "source": PipelineSource.API}
        for status in PipelineStatus:
            if not status.terminal:
                yield from api.collection(
                    "/pipelines?" + urlencode({**query, "status": status}),
                    deadline=deadline,
                )
        # Include the preceding whole second because HTTP Date has second precision.
        overlap = (scan_started - timedelta(seconds=1)).isoformat()
        yield from api.collection(
            "/pipelines?" + urlencode({**query, "updated_after": overlap}),
            deadline=deadline,
        )

    checked = set()
    for pipeline in candidates():
        sha = pipeline.get("sha")
        pending_id = pipeline.get("id")
        if (
            not isinstance(sha, str)
            or re.fullmatch(r"[0-9a-f]{40}", sha) is None
            or type(pending_id) is not int
            or pending_id <= 0
            or not _identity_matches(pipeline, PipelineTarget(api.project_id, ref, sha))
        ):
            raise StateError("scheduled DNS provider pipeline search differs")
        if PipelineStatus(pipeline.get("status")).terminal or pending_id in checked:
            continue
        checked.add(pending_id)
        variables = api.collection(
            f"/pipelines/{pending_id}/variables", deadline=deadline
        )
        for request in requests:
            expected = native_request_variables(request, DNS_DELETE_ACTION, sha)
            # The exact write target remains the same after a source ref advances.
            del expected[DNS_PRODUCER_SHA]
            if _expected_variables_match(variables, expected, required_subset=True):
                raise StateError(
                    "scheduled DNS matching provider operation is still active"
                )


@dataclass(frozen=True, slots=True)
class _DnsDeleteDispatch:
    """One provider delete pipeline created for a scheduled deletion.

    :ivar request: Exact record/IP pair the pipeline deletes.
    :ivar pipeline_id: Native identifier the provider returned.
    :ivar native: Pipeline record the dispatch returned, with its first status.
    """

    request: DnsRequest
    pipeline_id: int
    native: Mapping[str, object]


def _scheduled_dns_batch(
    api: GitLabProjectApi,
    target: PipelineTarget,
    requests: Sequence[DnsRequest],
    deadline: float,
) -> tuple[_DnsDeleteDispatch, ...]:
    """Prove the complete owned target set is quiet, then dispatch every delete.

    The deletes run concurrently in the provider and
    _await_scheduled_dns_operations awaits them. A failed dispatch stops the
    later ones; deletes already created keep running, and the next run's
    quiescence check refuses their records until they finish.
    """
    verify_scheduled_dns_quiescence(api, target.ref, requests, deadline)
    return tuple(
        _dispatch_scheduled_dns(api, target, request, deadline) for request in requests
    )


def _dispatch_scheduled_dns(
    api: GitLabProjectApi,
    target: PipelineTarget,
    request: DnsRequest,
    deadline: float,
) -> _DnsDeleteDispatch:
    """Create one exact delete pipeline and verify its identity, without waiting."""
    expected = native_request_variables(request, DNS_DELETE_ACTION, target.sha)
    native = api.request(
        "POST",
        "/pipeline",
        {
            "ref": target.ref,
            "variables": [
                {"key": key, "value": value, "variable_type": VariableType.ENVIRONMENT}
                for key, value in expected.items()
            ],
        },
        deadline=deadline,
    ).data
    if not isinstance(native, Mapping) or not _identity_matches(native, target):
        raise StateError("scheduled DNS provider dispatch identity differs")
    pipeline_id = native.get("id")
    if type(pipeline_id) is not int or pipeline_id <= 0:
        raise StateError("scheduled DNS provider did not return a native identifier")
    return _DnsDeleteDispatch(request, pipeline_id, native)


def _await_scheduled_dns_operations(
    deletions: Sequence[ScheduledDnsDeletion], deadline: float
) -> list[list[Mapping[str, object]] | BaseException]:
    """Poll every dispatched delete in shared rounds, then verify each receipt.

    The pipelines of every cluster run concurrently in the provider, so one
    round reads each unfinished pipeline and one sleep covers them all: the
    wait is the slowest pipeline, not the sum. A failure stays on its own
    deletion, whose other pipelines are then no longer read. The deadline is
    shared, so a pipeline that never finishes also leaves the other
    deletions no time for their receipt and absence reads.

    :param deletions: Dispatched deletions from begin_scheduled_dns_deletion.
    :param deadline: Absolute monotonic deadline shared by every pipeline.
    :returns: Per deletion, in order, its verified operations in dispatch
        order, or the exception that stopped them.
    """
    failures: dict[int, BaseException] = {}
    unfinished = {
        (index, number): item.native
        for index, deletion in enumerate(deletions)
        for number, item in enumerate(deletion.dispatched)
    }
    while True:
        for key, native in list(unfinished.items()):
            try:
                finished = key[0] in failures or (
                    PipelineStatus(native.get("status")).terminal
                )
            except ValueError as error:
                failures[key[0]] = error
                finished = True
            if finished:
                del unfinished[key]
        if not unfinished:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            for index, _number in unfinished:
                failures.setdefault(
                    index, StateError("scheduled DNS provider deadline expired")
                )
            break
        time.sleep(min(DNS_POLL_SECONDS, remaining))
        for index, number in list(unfinished):
            if index in failures:
                continue
            deletion = deletions[index]
            item = deletion.dispatched[number]
            try:
                native = deletion.api.request(
                    "GET", f"/pipelines/{item.pipeline_id}", deadline=deadline
                ).data
                if (
                    not isinstance(native, Mapping)
                    or native.get("id") != item.pipeline_id
                    or not _identity_matches(native, deletion.target)
                ):
                    raise StateError(
                        "scheduled DNS provider read-back identity differs"
                    )
            except STATE_FAILURES as error:
                failures[index] = error
                continue
            unfinished[index, number] = native
    awaited: list[list[Mapping[str, object]] | BaseException] = []
    for index, deletion in enumerate(deletions):
        if index in failures:
            awaited.append(failures[index])
            continue
        try:
            awaited.append(
                [
                    {
                        "pipelineId": item.pipeline_id,
                        "providerResult": verify_native_dns_operation(
                            deletion.api,
                            item.pipeline_id,
                            deletion.target,
                            item.request,
                            DNS_DELETE_ACTION,
                            deadline=deadline,
                        ),
                    }
                    for item in deletion.dispatched
                ]
            )
        except STATE_FAILURES as error:
            awaited.append(error)
    return awaited


def _domain_wildcard_answer(
    controls: tuple[_DnsQuery, ...], vip_addresses: frozenset[str]
) -> tuple[str, ...]:
    """Read the addresses the base domain's wildcard record returns.

    A deleted cluster name still resolves through ``*.<baseDomain>``, so
    absence means the name returns nothing or exactly this answer.

    :param controls: dig reads of ``*.<baseDomain>`` and a random
        never-created name at each server the plan reads.
    :param vip_addresses: The cluster's API and ingress VIPs.
    :returns: The one answer every control read returned.
    :raises StateError: The reads differ or the answer contains a VIP.
    :raises PipelineObservationError: A DNS read failed.
    """
    observed = _read_queries(controls)
    answers = {item.observed for item in observed}
    if len(observed) != len(controls) or len(answers) != 1:
        raise StateError("scheduled DNS wildcard controls are incomplete or differ")
    (wildcard_answer,) = answers
    if vip_addresses.intersection(wildcard_answer):
        raise StateError("scheduled DNS wildcard includes an original VIP")
    return wildcard_answer


def _scheduled_dns_names_absent(
    observed: tuple[DnsObservation, ...],
    count: int,
    wildcard_answer: tuple[str, ...],
) -> bool:
    """Accept empty answers or the wildcard answer with per-name resolver agreement.

    :param observed: Fresh reads of the cluster's names.
    :param count: Number of reads the plan expects.
    :param wildcard_answer: Result of _domain_wildcard_answer.
    :returns: Whether every name is absent and every resolver agrees.
    """
    if not observed or len(observed) != count:
        return False
    per_name: dict[str, tuple[str, ...]] = {}
    for item in observed:
        if item.observed not in (
            (),
            wildcard_answer,
        ) or item.observed != per_name.setdefault(item.query, item.observed):
            return False
    return True


@dataclass(frozen=True, slots=True)
class _ScheduledDnsPlan:
    """Hold one cluster's DNS records, their reads and the wildcard controls.

    :ivar declarations: The cluster's records from _dns_targets.
    :ivar queries: One dig per record and read server.
    :ivar controls: ``*.<baseDomain>`` and a random never-created name at
        each read server, read to learn the domain's wildcard answer.
    :ivar vip_addresses: The cluster's API and ingress VIPs.
    """

    declarations: Any
    queries: tuple[_DnsQuery, ...]
    controls: tuple[_DnsQuery, ...]
    vip_addresses: frozenset[str]


def _zone_server_queries(
    zone: str, queries: tuple[_DnsQuery, ...]
) -> tuple[_DnsQuery, ...]:
    """Move one resolver's reads to every address of the zone's own servers.

    A deleted record leaves the zone's servers at once, while a recursive
    resolver may keep serving it until its TTL expires. When the zone's
    servers are not found, the configured resolvers are read as before.

    :param zone: Base domain whose NS records name the servers.
    :param queries: Reads planned for the configured resolvers.
    :returns: name_server_queries for the found servers, or queries.
    """
    resolvers = tuple(dict.fromkeys(query.resolver for query in queries))
    servers = authoritative_name_servers(zone, resolvers, time.monotonic())
    return name_server_queries(servers, queries) or queries


def _scheduled_dns_plan(
    resolved: Mapping[str, object], *, zone_servers: bool
) -> _ScheduledDnsPlan:
    """Plan the reads that prove one cluster's DNS names absent.

    :param resolved: Cluster name and base domain, both VIPs and the
        resolvers from DNS_RESOLVER_1 and DNS_RESOLVER_2.
    :param zone_servers: Read the base domain's own name servers, found
        through the resolvers, instead of the resolvers themselves.
    :returns: Records, their reads, the wildcard controls and the VIPs.
    :raises PipelineObservationError: A DNS input field is malformed.
    """
    declarations = _dns_targets(resolved)
    queries = _dns_queries(resolved, declarations)
    domain = resolved[DnsInputField.CLUSTER][DnsInputField.BASE_DOMAIN]
    if zone_servers:
        queries = _zone_server_queries(domain, queries)
    wildcard = "*." + domain
    sibling = DNS_PROBE_PREFIX + uuid.uuid4().hex + "." + domain
    controls = tuple(
        _DnsQuery(resolver, wildcard, DnsLookup.WILDCARD_PROBE, name, ())
        for resolver in dict.fromkeys(query.resolver for query in queries)
        for name in (wildcard, sibling)
    )
    return _ScheduledDnsPlan(
        declarations,
        queries,
        controls,
        frozenset(item.target_ip for item in declarations.selected),
    )


@dataclass(frozen=True, slots=True)
class ScheduledDnsDeletion:
    """One cluster's dispatched provider deletes awaiting their pipelines and absence.

    :ivar api: Provider project transport bound during dispatch.
    :ivar source: Protected provider revision the deletes run on.
    :ivar plan: Records, reads, wildcard controls and VIPs of the cluster.
    :ivar wildcard_answer: Domain wildcard answer observed before deletion.
    :ivar target: Provider project, ref, revision and source of every delete.
    :ivar dispatched: Created provider delete pipelines, in dispatch order.
    """

    api: GitLabProjectApi
    source: str
    plan: _ScheduledDnsPlan
    wildcard_answer: tuple[str, ...]
    target: PipelineTarget
    dispatched: tuple[_DnsDeleteDispatch, ...]


def begin_scheduled_dns_deletion(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    resolved: Mapping[str, object],
    *,
    deadline: float,
) -> ScheduledDnsDeletion:
    """Verify the protected provider source and dispatch the exact deletes.

    Nothing waits here: the deletes run while later clusters are processed,
    and finish_scheduled_dns_deletion(s) awaits them.

    :param arguments: Parsed lifecycle arguments naming the DNS provider.
    :param environment: Protected CI bindings.
    :param resolved: Cluster identity, both VIPs and the configured resolvers.
    :param deadline: Absolute monotonic deadline.
    :returns: The dispatched deletion for finish_scheduled_dns_deletion(s).
    :raises StateError: The provider source is not the protected exact ref.
    """
    api = _dns_provider(arguments, environment, deadline)
    ref = required_env(environment, "DNS_PIPELINE_REF")
    source = _source_revision(api, ref, deadline)
    branch = api.request(
        "GET", "/repository/branches/" + quote(ref, safe=""), deadline=deadline
    ).data
    if (
        not isinstance(branch, Mapping)
        or branch.get("name") != ref
        or branch.get("protected") is not True
        or not isinstance(branch.get("commit"), Mapping)
        or branch["commit"].get("id") != source
    ):
        raise StateError("scheduled DNS provider source is not protected and exact")
    plan = _scheduled_dns_plan(resolved, zone_servers=True)
    wildcard_answer = _read_with_transient_retries(
        lambda: _domain_wildcard_answer(plan.controls, plan.vip_addresses),
        deadline=deadline,
    )
    target = PipelineTarget(api.project_id, ref, source, PipelineSource.API)
    dispatched = _scheduled_dns_batch(
        api,
        target,
        tuple(
            DnsRequest(item.domain, item.host, item.target_ip, arguments.ttl)
            for item in plan.declarations.selected
        ),
        deadline,
    )
    return ScheduledDnsDeletion(api, source, plan, wildcard_answer, target, dispatched)


def finish_scheduled_dns_deletions(
    deletions: Sequence[ScheduledDnsDeletion],
    *,
    deadline: float,
) -> list[Mapping[str, object] | str]:
    """Await every deletion's provider pipelines, then the absence of its names.

    Every cluster's pipelines are polled together, then every cluster whose
    deletes verified is read in one shared loop until its names are absent at
    the servers its plan reads. One cluster's failure never hides another's
    proof, but every cluster shares the one deadline.

    :param deletions: Dispatched deletions from begin_scheduled_dns_deletion.
    :param deadline: Absolute monotonic deadline shared by every cluster.
    :returns: One absence proof, failure text or the cluster's own exception
        per deletion, in order.
    """
    outcomes: list[Mapping[str, object] | str | BaseException | None] = [None] * len(
        deletions
    )
    pending: dict[int, ScheduledDnsDeletion] = {}
    operations: dict[int, list[Mapping[str, object]]] = {}
    awaited = _await_scheduled_dns_operations(deletions, deadline)
    for index, (deletion, result) in enumerate(zip(deletions, awaited, strict=True)):
        if isinstance(result, BaseException):
            outcomes[index] = result
        else:
            operations[index] = result
            pending[index] = deletion
    transient: dict[int, DnsReadTransientError] = {}
    rounds: dict[int, int] = {}
    started: float | None = None
    while pending and time.monotonic() < deadline:
        for index, deletion in list(pending.items()):
            try:
                observed = _read_queries(deletion.plan.queries)
                if not _scheduled_dns_names_absent(
                    observed, len(deletion.plan.queries), deletion.wildcard_answer
                ):
                    continue
                wildcard = _domain_wildcard_answer(
                    deletion.plan.controls, deletion.plan.vip_addresses
                )
            except DnsReadTransientError as error:
                # A transient read is retried next cycle, like _verify_queries.
                transient[index] = error
                rounds[index] = rounds.get(index, 0) + 1
                now = time.monotonic()
                started = now if started is None else started
                print(
                    DNS_READBACK_RETRY_LINE.format(
                        round=rounds[index],
                        seconds=int(now - started),
                        cause=error,
                    ),
                    flush=True,
                )
                continue
            except STATE_FAILURES as error:
                # One cluster's read failure never hides another's proof.
                outcomes[index] = error
                del pending[index]
                continue
            if wildcard != deletion.wildcard_answer:
                outcomes[index] = "scheduled DNS wildcard changed after deletion"
            else:
                outcomes[index] = {
                    "status": "passed",
                    "projectId": deletion.api.project_id,
                    "sourceCommit": deletion.source,
                    "operations": operations[index],
                    "verifiedLookups": len(observed),
                    "resolverFallback": list(deletion.wildcard_answer),
                }
            del pending[index]
        if pending:
            time.sleep(min(DNS_POLL_SECONDS, max(0.0, deadline - time.monotonic())))
    for index in pending:
        outcomes[index] = transient.get(index) or SCHEDULED_DNS_RECORDS_REMAIN
    return [outcome for outcome in outcomes if outcome is not None]


def finish_scheduled_dns_deletion(
    deletion: ScheduledDnsDeletion, *, deadline: float
) -> Mapping[str, object]:
    """Await one deletion, raising its classified failure as before.

    :param deletion: Dispatched deletion from begin_scheduled_dns_deletion.
    :param deadline: Absolute monotonic deadline.
    :returns: Absence proof with the verified provider operations.
    :raises StateError: A delete failed, the wildcard changed or names still
        answer.
    """
    (outcome,) = finish_scheduled_dns_deletions((deletion,), deadline=deadline)
    if isinstance(outcome, BaseException):
        raise outcome
    if isinstance(outcome, str):
        raise StateError(outcome)
    return outcome


def delete_scheduled_dns(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    resolved: Mapping[str, object],
    *,
    deadline: float,
) -> Mapping[str, object]:
    """Delete only original record/IP pairs and independently verify their absence."""
    return finish_scheduled_dns_deletion(
        begin_scheduled_dns_deletion(
            arguments, environment, resolved, deadline=deadline
        ),
        deadline=deadline,
    )


def render_installer_input(root, completed, directory, action, public_key):
    """Run the shared renderer and return its validated output in memory."""
    public = directory / "ssh_public_key"
    public.write_bytes(public_key)
    source = directory / "caller.json"
    write_json(source, completed)
    rendered = run_command(
        (
            "env",
            "SSH_PUBLIC_KEY_FILE=" + str(public),
            "bash",
            str(root / "scripts/render_input_spec.sh"),
            "--input-spec",
            str(source),
            "--schema",
            str(root / "spec.schema"),
            "--action",
            action,
        ),
        timeout=120,
    )
    resolved = decode_json(rendered.stdout.encode())
    validate_input(
        resolved,
        load_schema(root / "spec.schema"),
        mode=InputMode.RESOLVED,
        expected_action=action,
    )
    return resolved


def reconstruct_deleted_installer_input(
    root: Path,
    submitted: Mapping[str, object],
    directory: Path,
    *,
    fqdn: str,
    source: str,
) -> bytes:
    """Reconstruct candidate input from the original completed native generation.

    :param root: Exact source that rendered the native preparation.
    :param submitted: Verified original caller input.
    :param directory: Original installation path on the independently observed mount.
    :param fqdn: Caller-bound original cluster name.
    :param source: Approved original create source commit.
    :returns: Canonical resolved bytes to be checked against the original digest.
    :raises StateError: The retained native input or deletion identity is invalid.
    """
    if (
        directory.is_symlink()
        or directory.parent.is_symlink()
        or (directory / INSTALL_CONFIG_BACKUP).is_symlink()
    ):
        raise StateError("completed installer input path is invalid")
    original, _metadata = original_native_identity(directory, fqdn)
    if original.get("sourceCommit") != source:
        raise StateError("completed installer input source differs")
    backup = original_install_config(directory)
    network, api, ingress = _original_network(backup)
    completed = complete_request(submitted, network, api, ingress)
    public_key = backup.get(INSTALLER_SSH_KEY)
    if not isinstance(public_key, str) or not public_key:
        raise StateError("completed original SSH public key is unavailable")
    with tempfile.TemporaryDirectory(prefix="deleted-installer-input-") as temporary:
        temporary_root = Path(temporary)
        resolved = render_installer_input(
            root, completed, temporary_root, "create", public_key.encode()
        )
        canonical = temporary_root / PRIVATE_INPUT_FILE
        write_json(canonical, resolved)
        return canonical.read_bytes()


def retire_completed_workspace(
    arguments: argparse.Namespace,
    repository: StateRepository,
    completed: Mapping[str, object],
    directory: Path,
    fqdn: str,
    deadline: float,
) -> tuple[str, Mapping[str, object]]:
    """Archive the verified deleted generation while holding its workspace lock.

    :param arguments: Parsed lifecycle arguments; root and output select the
        repository checkout and the evidence directory.
    :param repository: Retained state repository of the deleted cluster.
    :param completed: Verified destroy completion receipt of the generation.
    :param directory: Original retained installation directory on the volume.
    :param fqdn: Exact cluster FQDN whose generation is retired.
    :param deadline: Absolute monotonic deadline for the archive writes.
    :returns: The archive outcome name and the archived generation's receipt.
    :raises StateError: Retained GitLab state still exists after the recorded
        destroy completion, or the archived generation differs; nothing is
        created or resumed from a completed generation.
    """
    if (
        repository.read(fqdn) is not None
        or repository.read_credential_receipt(fqdn).state_commit is not None
    ):
        raise StateError(
            "previous deletion has not retired the original state and access"
        )
    with tempfile.TemporaryDirectory(prefix="cluster-deleted-workspace-") as temporary:
        private = Path(temporary)
        getattr(arguments, "smoke_temporary", []).append(private)
        resolved = render_installer_input(
            arguments.root, completed, private, "delete", b""
        )
        proof = completed_provider_absence(
            arguments.root, resolved, directory, fqdn, deadline, arguments=arguments
        )
    completion = _receipt(directory / _DESTROY_COMPLETION)
    observation = completion.get("deletionObservation")
    if (
        not isinstance(observation, Mapping)
        or observation.get("infrastructureID") != proof["infrastructureID"]
    ):
        raise StateError("destroy completion belongs to a different infrastructure")
    archived = finish_original_generation(
        repository, directory, fqdn, proof, rotate=True
    )
    return archived, proof


def retired_allocation_resolver(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    request: RequestDocument,
    fqdn: str,
    mount: Path,
    authority: object,
    deadline: float,
) -> Callable[[PoolConfig], AllocationReceipt] | None:
    """Select original allocation recovery only for an authenticated early resume.

    :param arguments: Existing lifecycle and workspace selection.
    :param environment: Current native caller and explicit recovery selector.
    :param request: Exact validated caller transport.
    :param fqdn: Selected full original cluster name.
    :param mount: Verified original workspace mount.
    :param authority: Authenticated original preparation or absent ordinary delete.
    :param deadline: Current bounded phase deadline.
    :returns: Lazy original-allocation reader, or no ordinary-delete fallback.
    """
    from scripts.lib.k8s.cluster_cleanup import (
        original_allocation_receipt,
        resume_pipeline_id,
    )

    if (
        resume_pipeline_id(arguments.root, environment) is None
        or not isinstance(authority, Mapping)
        or authority.get("originalNativeAuthorityVerified") is not True
        or authority.get("installerNeverStarted") is not True
    ):
        return None
    return partial(
        original_allocation_receipt,
        arguments=arguments,
        environment=environment,
        request=request,
        fqdn=fqdn,
        mount=mount,
        authority=authority,
        deadline=deadline,
    )


def delete_input(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    request: RequestDocument,
    submitted: Mapping[str, object],
    context: Mapping[str, object],
    directory: Path,
    *,
    retired_allocation: Callable[[PoolConfig], AllocationReceipt] | None = None,
    replay_input: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build transient delete inputs from the caller and verified network.

    :param arguments: Existing native lifecycle operation and inventory selection.
    :param environment: Current caller bindings and provider access references.
    :param request: Validated immutable delete transport.
    :param submitted: Original schema-validated caller document.
    :param context: Native preparation containing independently selected network.
    :param directory: Selected original installer directory.
    :param retired_allocation: Authenticated explicit-recovery allocation reader.
    :returns: Rendered private input with no retained temporary renderer files.
    :raises StateError: Current network or original installer input differs.
    :raises IpamError: Fresh pair or caller verification fails.
    """
    network = context["delete_network"]
    if not isinstance(network, Mapping) or set(network) != set(_DELETE_NETWORK_FIELDS):
        raise StateError("delete preparation lacks its exact network observations")
    completed = {**submitted, **network}
    parse_request(completed, explicit=True)
    if replay_input is not None:
        if completed != replay_input:
            raise StateConflict("repeat delete no longer matches its prepared network")
    elif arguments.operation == "destroy" or (
        arguments.operation == "finish-delete" and retired_allocation is not None
    ):
        observed = complete_caller_input(
            request,
            submitted,
            arguments.inventory,
            arguments.allocation,
            environment,
            directory=directory,
            retired_allocation=retired_allocation,
            require_absent=arguments.operation == "finish-delete",
        )
        if any(observed[key] != value for key, value in network.items()):
            raise StateError("retained VIPs differ from delete's prepared DNS targets")
    public_key = b""
    if (
        arguments.operation == "destroy"
        and replay_input is None
        and context.get(_INSTALLER_NEVER_STARTED) is None
    ):
        original = original_install_config(directory)
        value = original.get(INSTALLER_SSH_KEY, "")
        if not isinstance(value, str):
            raise StateError("original installer SSH public key is invalid")
        public_key = value.encode("utf-8")
    with tempfile.TemporaryDirectory(prefix="cluster-delete-input-") as temporary:
        private = Path(temporary)
        getattr(arguments, "smoke_temporary", []).append(private)
        return render_installer_input(
            arguments.root, completed, private, request.action, public_key
        )


def prepare(arguments: argparse.Namespace, environment: Mapping[str, str]) -> None:
    """Complete the caller and prepare the native DNS and installer inputs."""
    from scripts.lib.k8s.cluster_cleanup import (
        ARM_RECEIPT_FILE,
        CLEANUP_DEADLINE_SUFFIX,
        RESUME_PIPELINE_INPUT,
        SUPERVISOR_UID_SUFFIX,
        original_create_authority,
        reject_conflicting_recovery,
        resume_pipeline_id,
    )
    from scripts.lib.project_config import ci_key

    from .kubernetes_jobs import CLEANUP_RESERVE_SECONDS

    root = arguments.root
    request, submitted = caller(root, environment)
    resume = resume_pipeline_id(root, environment)
    if resume is not None and request.action != "delete":
        raise StateError("cleanup recovery requires confirmed deletion")
    creating = request.action == "create"
    context = {
        "cluster": submitted["cluster"]["name"]
        + "."
        + submitted["cluster"]["baseDomain"],
        "source_sha": request.source_sha,
        "submitted_sha256": request.submitted_sha256,
        "pipeline_id": int(required_env(environment, "CI_PIPELINE_ID")),
        "run_id": required_env(environment, "CI_PIPELINE_ID"),
        "deadline_epoch": int(time.time())
        + OperationLimits.from_environment(
            environment, project_name(root)
        ).total_seconds,
        "action": request.action,
    }
    if creating or resume is not None:
        arm = decode_json((arguments.output / ARM_RECEIPT_FILE).read_bytes())
        if (
            arm.get("status") != "passed"
            or arm.get("cluster") != context["cluster"]
            or arm.get("pipeline_id") != context["pipeline_id"]
            or arm.get("source_sha") != request.source_sha
            or arm.get("submitted_sha256") != request.submitted_sha256
            or arm.get(RESUME_PIPELINE_INPUT) != resume
            or (resume is not None and arm.get("action") != "delete")
        ):
            raise StateError("preparation lacks its matching cleanup arm")
        context["deadline_epoch"] = arm["deadline_epoch"]
        if resume is not None:
            context[RESUME_PIPELINE_INPUT] = resume
            context["deadline_epoch"] -= CLEANUP_RESERVE_SECONDS
    elif environment.get(ci_key(project_name(root), SUPERVISOR_UID_SUFFIX)):
        context["deadline_epoch"] = int(
            required_env(
                environment, ci_key(project_name(root), CLEANUP_DEADLINE_SUFFIX)
            )
        )
    arguments.output.mkdir(parents=True, exist_ok=True)
    config, _identity, _uid, _storage, mount = configuration(
        root, arguments, environment, context
    )
    repository = state_repository(config)
    original_authority = None
    if request.action == "delete":
        original_authority = original_create_authority(
            arguments, environment, mount=mount, deadline=config.deadline
        )
        if original_authority is None:
            reject_conflicting_recovery(
                arguments,
                environment,
                request,
                context["cluster"],
                mount,
                config.deadline,
            )
    directory = mount / "clusters" / context["cluster"]
    print("LIFECYCLE: verify retained VIP ownership", flush=True)
    context["installation_directory"] = str(directory)
    replay = None
    if not creating and original_authority is None and resume is None:
        replay = completed_delete(
            root,
            environment,
            request,
            submitted,
            directory,
            repository,
            config.deadline,
            arguments.inventory,
        )
    completed = (
        replay.completed
        if replay
        else complete_caller_input(
            request,
            submitted,
            arguments.inventory,
            arguments.allocation,
            environment,
            directory=directory,
            retired_allocation=retired_allocation_resolver(
                arguments,
                environment,
                request,
                context["cluster"],
                mount,
                original_authority,
                config.deadline,
            ),
        )
    )
    (mount / "clusters").mkdir(mode=0o700, exist_ok=True)
    if request.action == "delete":
        with operation_lock(directory):
            selected_state = repository.read(context["cluster"])
            if replay is not None:
                if selected_state is not None:
                    raise StateConflict(
                        "new installer generation appeared during repeat delete"
                    )
                context[REPLAY_REVISION] = replay.revision
            if resume is not None and selected_state is not None:
                raise StateError("cleanup recovery found retained installer state")
            if original_authority is not None:
                if selected_state is not None and str(
                    selected_state.manifest.document["run"]["pipelineID"]
                ) != str(original_authority["originalPipelineId"]):
                    raise StateError(
                        "automatic cleanup cannot select another original generation"
                    )
                if (
                    original_authority["installerNeverStarted"]
                    and selected_state is None
                ):
                    if any(
                        (directory / name).exists()
                        for name in (INSTALLER_METADATA_FILE, RETAINED_IDENTITY_FILE)
                    ):
                        if not (directory / _DESTROY_COMPLETION).is_file():
                            raise StateError(
                                "early cleanup found original installer state"
                            )
                        retire_completed_workspace(
                            arguments,
                            repository,
                            completed,
                            directory,
                            context["cluster"],
                            config.deadline,
                        )
                    context[_INSTALLER_NEVER_STARTED] = original_authority
        context["delete_network"] = {
            key: completed[key] for key in _DELETE_NETWORK_FIELDS
        }
        context["dns_provider"] = dns_configuration(
            completed,
            arguments,
            environment,
            DNS_DELETE_ACTION,
            deadline=config.deadline,
            require_absent=replay is not None,
        )
        write_json(arguments.output / "context.json", context)
        return

    with (
        operation_lock(directory),
        tempfile.TemporaryDirectory(prefix="cluster-originals-") as temporary,
    ):
        print("LIFECYCLE: read original cluster credentials", flush=True)
        private = Path(temporary)
        getattr(arguments, "smoke_temporary", []).append(private)
        if (directory / _DESTROY_COMPLETION).is_file():
            archived, proof = retire_completed_workspace(
                arguments,
                repository,
                completed,
                directory,
                context["cluster"],
                config.deadline,
            )
            context["completed_original_directory"] = archived
            context["prior_deletion"] = proof
        selected_state = repository.read(context["cluster"])
        attempt_identity = {
            "clusterFQDN": context["cluster"],
            "pipelineID": str(context["pipeline_id"]),
            "sourceCommit": context["source_sha"],
        }
        key_tools = NativeKeyTools(
            private,
            execute=lambda command, **options: observed_command(
                arguments, command, **options
            ),
        )
        originals = prepare_credentials(
            repository,
            context["cluster"],
            allow_generation=(
                selected_state is None
                and not directory.exists()
                and not directory.is_symlink()
            ),
            attempt_directory=attempt_access_directory(
                mount, context["cluster"], attempt_identity["pipelineID"]
            ),
            expected_identity=attempt_identity,
            key_tools=key_tools,
        )
        context["sshKeyGenerationCalls"] = key_tools.generated
        resolved = render_installer_input(
            root, completed, private, request.action, originals.ssh_public_key or b""
        )
    print("LIFECYCLE: retain private request and native DNS configuration", flush=True)
    private_directory = (
        mount / ".caller-requests" / context["cluster"] / str(context["pipeline_id"])
    )
    write_json(private_directory / PRIVATE_INPUT_FILE, resolved)
    context["private_input"] = str(private_directory / PRIVATE_INPUT_FILE)
    context["resolved_sha256"] = hashlib.sha256(
        (private_directory / PRIVATE_INPUT_FILE).read_bytes()
    ).hexdigest()
    context["dns_provider"] = dns_configuration(
        resolved,
        arguments,
        environment,
        "upsert-a",
        deadline=config.deadline,
    )
    write_json(arguments.output / "context.json", context)


def destroy_original_prism(
    arguments: argparse.Namespace,
    context: Mapping[str, Any],
    resolved: object,
    *,
    original_source: str,
    deadline: float,
    lock_descriptor: int,
    completed: bool,
    temporary: Path,
    scheduled: bool = False,
) -> Mapping[str, object]:
    """Run supported native destruction and independently verify Prism absence.

    :param arguments: Native lifecycle process and diagnostics owner.
    :param context: Verified cluster, installation directory and execution identity.
    :param resolved: Exact original deployment input.
    :param original_source: Source commit of the retained generation.
    :param deadline: Existing operation deadline.
    :param lock_descriptor: Held per-cluster operation lock inherited by destroy.
    :param completed: Original workspace already contains a native destroy receipt.
    :param temporary: Caller-owned scratch for the native result.
    :param scheduled: Refuse an expired scheduled mutation allowance at launch.
    :returns: Independently observed provider absence for the selected generation.
    :raises StateError: Native destroy or provider read-back failed.
    """
    fqdn = context["cluster"]
    directory = Path(context["installation_directory"])
    if completed:
        return completed_provider_absence(
            arguments.root, resolved, directory, fqdn, deadline, arguments=arguments
        )
    script = str(arguments.root / INSTALLER_SHELL_LIBRARY)
    result_path = temporary / "result.json"
    remaining = int(deadline - time.monotonic())
    if scheduled and remaining <= 0:
        raise StateError("scheduled Prism mutation deadline exhausted")
    timeout = max(1, remaining)
    observed_command(
        arguments,
        (
            "env",
            "CI_RUN_ID=" + context["run_id"],
            "bash",
            "-c",
            (
                'source "$1"; input=$(cat); ocp_nutanix_destroy_original "$input" "$2" "$3" "$4" >"$5"'
            ),
            "cluster-destroy",
            script,
            str(directory),
            str(timeout) + "s",
            original_source,
            str(result_path),
        ),
        input_text=json.dumps(resolved),
        timeout=timeout,
        pass_fds=(lock_descriptor,),
    )
    receipt = decode_json(result_path.read_bytes())
    if (
        receipt.get("status") not in ("succeeded", "no-op")
        or receipt.get("action") != "destroy"
        or receipt.get("cluster") != fqdn
    ):
        raise StateError("official deletion did not produce a successful receipt")
    absence = observed_command(
        arguments,
        (
            "bash",
            "-c",
            'source "$1"; input=$(cat); ocp_nutanix_verify_provider_absence "$input" "$2"',
            "cluster-deletion-readback",
            script,
            str(directory),
        ),
        input_text=json.dumps(resolved),
        timeout=max(1, int(deadline - time.monotonic())),
    )
    return decode_json(absence.stdout.encode())


def destroy_cluster(
    arguments: argparse.Namespace,
    environment: Mapping[str, str],
    context: dict[str, Any],
    resolved: object,
    repository: StateRepository,
    config: StateRun,
    storage: StorageIdentity,
    mount: Path,
) -> None:
    """Run the official destroy for the original directory and publish absence.

    :param arguments: Parsed lifecycle adapter arguments.
    :param environment: Native CI environment.
    :param context: Original prepare context for this pipeline.
    :param resolved: Private resolved deployment input.
    :param repository: State backend bound to the state project and its ref.
    :param config: Workspace configuration with the original deadline.
    :param storage: Independently observed original PVC/PV identities.
    :param mount: Existing retained filesystem mount.
    :raises StateError: Retained state, official deletion or absence fails.
    """
    fqdn = context["cluster"]
    directory = Path(context["installation_directory"])
    if context.get(_INSTALLER_NEVER_STARTED) is not None:
        from scripts.lib.k8s.cluster_cleanup import (
            RESUME_PIPELINE_INPUT,
            cleanup_never_started_dhcp,
            verify_never_started_absence,
        )

        with operation_lock(directory):
            proof = verify_never_started_absence(
                arguments,
                environment,
                context=context,
                resolved=resolved,
                repository=repository,
                mount=mount,
                deadline=config.deadline,
            )
            if RESUME_PIPELINE_INPUT in context:
                proof = {
                    **proof,
                    _DHCP_CLEANUP: cleanup_never_started_dhcp(
                        arguments,
                        environment,
                        resolved=resolved,
                        provider_absence=proof,
                        deadline=config.deadline,
                    ),
                }
        publish_deletion(arguments, environment, context, proof)
        return
    snapshot = repository.read(context["cluster"])
    completed = (directory / _DESTROY_COMPLETION).exists()
    if snapshot is None and not completed:
        raise StateError("destroy requires independently retained original state")
    original_source = (
        snapshot.manifest.document["identity"]["sourceCommit"]
        if snapshot is not None
        else original_native_identity(directory, fqdn)[0]["sourceCommit"]
    )
    with (
        operation_lock(directory) as lock_descriptor,
        tempfile.TemporaryDirectory(prefix="cluster-destroy-") as temporary,
    ):
        from scripts.lib.k8s.cluster_cleanup import original_create_authority

        authority = original_create_authority(
            arguments, environment, mount=mount, deadline=config.deadline
        )
        current = repository.read(context["cluster"])
        if current != snapshot:
            raise StateConflict("original generation changed before deletion exclusion")
        if (
            authority is not None
            and snapshot is not None
            and str(snapshot.manifest.document["run"]["pipelineID"])
            != str(authority["originalPipelineId"])
        ):
            raise StateError(
                "automatic cleanup cannot delete another original generation"
            )
        from scripts.lib.k8s.cluster_cleanup import (
            bind_installer_infrastructure,
            capture_owned_dhcp,
            checkpoint_cleanup_inventory,
            release_owned_dhcp,
        )

        if snapshot is not None:
            verify_workspace(mount, snapshot.manifest, storage, unrecorded_bind=True)
            snapshot = bind_installer_infrastructure(
                arguments,
                repository,
                snapshot,
                directory=directory,
                mount=mount,
                storage=storage,
                deadline=config.deadline,
            )
        capture = capture_owned_dhcp(
            arguments,
            environment,
            resolved=resolved,
            directory=directory,
            deadline=config.deadline,
            original_run_id=(
                snapshot.manifest.document["run"]["runID"]
                if snapshot is not None
                else None
            ),
        )
        if snapshot is not None:
            snapshot = checkpoint_cleanup_inventory(
                repository, snapshot, mount=mount, storage=storage
            )
        getattr(arguments, "smoke_temporary", []).append(Path(temporary))
        try:
            proof = destroy_original_prism(
                arguments,
                context,
                resolved,
                original_source=original_source,
                deadline=config.deadline,
                lock_descriptor=lock_descriptor,
                completed=completed,
                temporary=Path(temporary),
            )
            deletion = {
                **proof,
                "originalSourceCommit": original_source,
                "deletionSourceCommit": context["source_sha"],
            }
            deletion[_DHCP_CLEANUP] = release_owned_dhcp(
                arguments,
                environment,
                capture,
                provider_absence=deletion,
                deadline=config.deadline,
            )
            publish_deletion(arguments, environment, context, deletion)
        finally:
            if snapshot is not None:
                checkpoint_cleanup_inventory(
                    repository, snapshot, mount=mount, storage=storage
                )


def execute(arguments: argparse.Namespace, environment: Mapping[str, str]) -> None:
    """Run the existing official collector or destroy using the original directory."""
    from scripts.lib.k8s.cluster_cleanup import (
        RESUME_PIPELINE_INPUT,
        resume_pipeline_id,
    )

    request, submitted = caller(arguments.root, environment)
    resume = resume_pipeline_id(arguments.root, environment)
    context = decode_json((arguments.output / "context.json").read_bytes())
    fqdn = submitted["cluster"]["name"] + "." + submitted["cluster"]["baseDomain"]
    if (
        context["cluster"] != fqdn
        or context["action"] != request.action
        or context["source_sha"] != request.source_sha
        or context["submitted_sha256"] != request.submitted_sha256
        or context["pipeline_id"] != int(required_env(environment, "CI_PIPELINE_ID"))
        or context.get(RESUME_PIPELINE_INPUT) != resume
        or (resume is not None and not context.get(_INSTALLER_NEVER_STARTED))
    ):
        raise StateError("lifecycle context differs from original caller")
    if arguments.operation == "finish-create":
        context["deadline_epoch"] = finish_create_deadline(
            arguments.root, environment, context
        )
    config, identity, uid, storage, mount = configuration(
        arguments.root, arguments, environment, context
    )
    repository = state_repository(config)
    directory = Path(context["installation_directory"])
    if directory != mount / "clusters" / fqdn:
        raise StateError("installer directory is outside original workspace")
    replay = None
    if REPLAY_REVISION in context:
        if request.action != "delete" or resume is not None:
            raise StateConflict("repeat delete conflicts with the current action")
        with operation_lock(directory):
            replay = completed_delete(
                arguments.root,
                environment,
                request,
                submitted,
                directory,
                repository,
                config.deadline,
                arguments.inventory,
            )
            if replay is None or replay.revision != context[REPLAY_REVISION]:
                raise StateConflict(
                    "repeat delete generation changed after preparation"
                )
    if request.action == "create":
        private_input = Path(context["private_input"])
        expected_input = (
            mount
            / ".caller-requests"
            / fqdn
            / str(context["pipeline_id"])
            / PRIVATE_INPUT_FILE
        )
        if private_input != expected_input or private_input.is_symlink():
            raise StateError("private resolved input differs from its original request")
        payload = private_input.read_bytes()
        if hashlib.sha256(payload).hexdigest() != context["resolved_sha256"]:
            raise StateError("private resolved input differs from its original request")
        resolved = decode_json(payload)
        if arguments.operation == "finish-create":
            arguments.verified_delivery_input = private_input
    else:
        resolved = delete_input(
            arguments,
            environment,
            request,
            submitted,
            context,
            directory,
            **({"replay_input": replay.completed} if replay else {}),
            retired_allocation=retired_allocation_resolver(
                arguments,
                environment,
                request,
                fqdn,
                mount,
                context.get(_INSTALLER_NEVER_STARTED),
                config.deadline,
            ),
        )
    if arguments.operation == "create":

        def never_started(line: str) -> None:
            """Record that this create failed before the native installer started."""
            write_json(
                arguments.output / Path(LIFECYCLE_RESULT).name,
                {
                    "status": "failed",
                    "action": request.action,
                    "cluster": fqdn,
                    "project_id": int(required_env(environment, "CI_PROJECT_ID")),
                    "pipeline_id": context["pipeline_id"],
                    "job_id": int(required_env(environment, "CI_JOB_ID")),
                    "source_sha": request.source_sha,
                    "submitted_sha256": request.submitted_sha256,
                    _INSTALLER_NEVER_STARTED: True,
                },
            )
            print(line, flush=True)

        try:
            dns_budget = max(
                DNS_DEFAULT_TIMEOUT_SECONDS, arguments.ttl + DNS_POLL_SECONDS
            )
            verify_bootstrap_dns(
                resolved,
                min(config.deadline, time.monotonic() + dns_budget),
            )
        except PipelineObservationError:
            never_started("LIFECYCLE: bootstrap DNS failed before installer invocation")
            raise
        attempt_directory = attempt_access_directory(
            mount, fqdn, context["pipeline_id"]
        )
        attempt_identity = {
            "clusterFQDN": fqdn,
            "pipelineID": str(context["pipeline_id"]),
            "sourceCommit": context["source_sha"],
        }
        # The collector seals this evidence only in its "creating" checkpoint,
        # right before the native installer runs. An earlier create's cluster in
        # this directory is verified instead, so this run never reaches it.
        installer_reached = installed_candidate(directory)

        def preserve_original_evidence(original_directory: Path) -> None:
            """Seal verified upstream artifacts before the native installer starts."""
            nonlocal installer_reached
            from scripts.lib.k8s.cluster_cleanup import (
                preserve_original_native_evidence,
            )

            preserve_original_native_evidence(
                project_api(environment),
                request.source_sha,
                context["pipeline_id"],
                config.deadline,
                original_directory,
            )
            installer_reached = True

        def collect() -> None:
            """Keep verified warning counts in memory across the thin adapter."""
            arguments.installer_warning_counts = run_cluster_smokes(
                arguments.root,
                resolved,
                directory,
                arguments.output / "operations",
                environment,
                deadline_epoch=context["deadline_epoch"],
                run_id=context["run_id"],
                workspace_root=mount,
                storage=storage,
                repository=repository,
                limits=config.limits,
                identity=identity,
                pod_uid=uid,
                preserve_original_evidence=preserve_original_evidence,
            )

        try:
            saved = record_create(
                cluster_book(arguments.root, repository),
                fqdn,
                entry_factory(
                    environment, request.source_sha, Operation.DEPLOY, directory
                ),
                install=collect,
                retain=partial(
                    retain_installed_credentials,
                    repository,
                    context["cluster"],
                    directory,
                    context["run_id"],
                    attempt_directory=attempt_directory,
                    attempt_identity=attempt_identity,
                ),
                store=partial(
                    store_installed_credentials,
                    repository,
                    context["cluster"],
                    directory,
                    attempt_directory=attempt_directory,
                    attempt_identity=attempt_identity,
                ),
                operations=arguments.output / "operations",
                installation_dir=directory,
                run_id=context["run_id"],
            )
        except STATE_FAILURES:
            # A pre-installer smoke or prepare failure: the cleanup delete may only
            # release VIPs and DNS after it proves Prism holds nothing of this run.
            if not installer_reached:
                never_started("LIFECYCLE: create failed before installer invocation")
            raise
        context["credentials"] = document_from_receipt(saved)
        generation = context.get("sshKeyGenerationCalls")
        if type(generation) is not int or generation not in (0, 1):
            raise StateError("SSH key generation evidence is missing or invalid")
        ssh_operations = {
            "generationCalls": generation,
            "repositoryWrites": int(saved.changed),
        }
    elif arguments.operation == "verify":
        state_arguments = [
            "--state-project-id",
            str(arguments.state_project_id),
            "--workspace",
            str(arguments.workspace),
            "--namespace",
            config.namespace,
            "--workspace-root",
            str(mount),
            "--directory",
            directory.relative_to(mount).as_posix(),
            "--output",
            str(arguments.output / "state"),
            "--run-id",
            context["run_id"],
            "--deadline-epoch",
            str(context["deadline_epoch"]),
            "--apply",
            "--confirm-commit",
            request.source_sha,
        ]
        health = None

        def observe_health(manifest: StateManifest, deadline: float) -> None:
            """Verify stored access and the live cluster against the locked original."""
            nonlocal health
            if manifest.fqdn != fqdn:
                raise StateError(
                    "verified original state belongs to a different cluster"
                )
            deadline = min(deadline, repository.deadline)
            repository.deadline = deadline
            _, install = native_install_result(
                project_api(environment),
                pipeline_id=context["pipeline_id"],
                cluster=fqdn,
                source_sha=request.source_sha,
                submitted_sha256=request.submitted_sha256,
                deadline=deadline,
            )
            health = verify_stored_cluster_health(
                arguments.root,
                repository,
                fqdn,
                directory,
                resolved,
                locations=install.get("credentials"),
                original_source=manifest.document["identity"]["sourceCommit"],
                run_id=context["run_id"],
                deadline=deadline,
                execute=partial(observed_command, arguments),
            )

        diagnostics = io.StringIO()
        with contextlib.redirect_stdout(diagnostics):
            status = state_main(
                ["--operation", "verify", *state_arguments],
                environment=environment,
                observe_health=observe_health,
            )
        if health is None:
            raise StateError(
                "fresh native job could not verify original state or live health"
            )
        if status:
            raise StateError("fresh health observations could not be checkpointed")
        arguments.smoke_warnings = getattr(
            arguments, "smoke_warnings", 0
        ) + warning_count(diagnostics.getvalue())
        write_json(
            arguments.output / "state.json",
            {
                "status": "passed",
                "cluster": fqdn,
                "source_sha": request.source_sha,
                "pipeline_id": context["pipeline_id"],
                "job_id": int(required_env(environment, "CI_JOB_ID")),
                "submitted_sha256": request.submitted_sha256,
                **health,
            },
        )
        return
    elif arguments.operation == "finish-create":
        context["aggregate"], installer_evidence = lifecycle_aggregate(
            arguments, environment, context, resolved, identity, submitted
        )
        snapshot = repository.read(fqdn)
        if snapshot is None:
            raise StateError("created cluster original state is missing")
        with operation_lock(directory):
            verify_workspace(mount, snapshot.manifest, storage)
        state = decode_json((arguments.output / "state.json").read_bytes())
        if (
            state.get("status") != "passed"
            or state.get("cluster") != fqdn
            or state.get("submitted_sha256") != request.submitted_sha256
            or state.get("source_sha") != request.source_sha
            or state.get("pipeline_id") != context["pipeline_id"]
        ):
            raise StateError("fresh state result differs from original caller")
        api = project_api(environment)
        native = api.request("GET", "/jobs/" + str(state["job_id"])).data
        if (
            native.get("name") != "cluster.state.readback"
            or native.get("status") != "success"
            or native.get("commit", {}).get("id") != request.source_sha
            or native.get("pipeline", {}).get("id") != context["pipeline_id"]
        ):
            raise StateError("fresh state verification lacks native success")
        observed_state = decode_json(
            api.raw_get(
                f"/jobs/{state['job_id']}/artifacts/reports/cluster-lifecycle/state.json"
            )
        )
        if observed_state != state:
            raise StateError("fresh state artifact differs from its native producer")
        _, install = native_install_result(
            api,
            pipeline_id=context["pipeline_id"],
            cluster=fqdn,
            source_sha=request.source_sha,
            submitted_sha256=request.submitted_sha256,
            deadline=config.deadline,
        )
        locations = document_from_receipt(
            repository.read_credential_receipt(fqdn, for_delivery=True)
        )
        if (
            install.get("credentials") != locations
            or state.get("credentials") != locations
            or state.get("storedKubeconfigSHA256")
            != locations["files"]["kubeconfig"]["sha256"]
            or state.get("healthGates") != list(TARGET_GATE_IDS)
            or state.get("accessFileGates") != list(ACCESS_FILE_GATE_IDS)
        ):
            raise StateError(
                "fresh state access publication differs from final read-back"
            )
        context["credentials"] = locations

    elif arguments.operation == "destroy":
        if replay is not None:
            with operation_lock(directory):
                proof = replay_provider_absence(
                    arguments,
                    environment,
                    resolved,
                    replay.observation,
                    config.deadline,
                    execute=partial(observed_command, arguments),
                )
                if (
                    _reservation_absence_proof(resolved, deadline=config.deadline)
                    is None
                ):
                    raise StateConflict("repeat delete found live DNS records")
                replay.verify_retired(arguments.root, repository, directory)
            publish_deletion(
                arguments,
                environment,
                context,
                {
                    **proof,
                    REPLAY_REVISION: replay.revision,
                    "deletionSourceCommit": request.source_sha,
                },
            )
            return
        destroy = partial(
            destroy_cluster,
            arguments,
            environment,
            context,
            resolved,
            repository,
            config,
            storage,
            mount,
        )
        if context.get(_INSTALLER_NEVER_STARTED) is not None:
            destroy()
        else:
            record_destroy(
                cluster_book(arguments.root, repository),
                fqdn,
                entry_factory(
                    environment, request.source_sha, Operation.DELETE, directory
                ),
                destroy,
            )
        return
    elif arguments.operation == "finish-delete":
        context["aggregate"], _installer_evidence = lifecycle_aggregate(
            arguments, environment, context, resolved, identity, submitted
        )
        api = project_api(environment)
        native = [
            job
            for job in api.collection(
                "/pipelines/" + str(context["pipeline_id"]) + "/jobs"
            )
            if job.get("name") == "vip.retire"
        ]
        if (
            len(native) != 1
            or native[0].get("status") != "success"
            or native[0].get("commit", {}).get("id") != request.source_sha
        ):
            raise StateError("successful exact-source VIP retirement is missing")
        retirement = decode_json(
            (arguments.output.parent / "ipam/retirement.json").read_bytes()
        )
        if (
            retirement.get("status") != "passed"
            or retirement.get("outcome")
            not in (AllocationOutcome.RETIRED, AllocationOutcome.NO_OP)
            or retirement.get("clusterFqdn") != fqdn
            or retirement.get("sourceCommit") != request.source_sha
            or str(retirement.get("pipelineId")) != str(context["pipeline_id"])
            or str(retirement.get("jobId")) != str(native[0]["id"])
        ):
            raise StateError("retirement receipt differs from its native producer")
        deletion = decode_json((arguments.output / "deletion.json").read_bytes())
        if (
            deletion.get("status") != "passed"
            or deletion.get("cluster") != fqdn
            or deletion.get("submitted_sha256") != request.submitted_sha256
        ):
            raise StateError("verified deletion belongs to another request")
        observation = deletion["deletionObservation"]
        with operation_lock(directory):
            if replay is not None:
                if (
                    observation.get(REPLAY_REVISION) != replay.revision
                    or observation.get("infrastructureID")
                    != replay.observation["infrastructureID"]
                    or retirement.get("writes") != 0
                    or retirement.get("outcome") != AllocationOutcome.NO_OP
                ):
                    raise StateConflict(
                        "repeat delete did not preserve the original generation"
                    )
                replay_provider_absence(
                    arguments,
                    environment,
                    resolved,
                    replay.observation,
                    config.deadline,
                    execute=partial(observed_command, arguments),
                )
                replay.verify_retired(arguments.root, repository, directory)
            elif never_started_absence(observation):
                from scripts.lib.k8s.cluster_cleanup import (
                    verify_never_started_absence,
                    verify_never_started_dhcp,
                )

                if resume is not None:
                    verify_never_started_dhcp(observation.get(_DHCP_CLEANUP))
                    observation = {
                        key: value
                        for key, value in observation.items()
                        if key != _DHCP_CLEANUP
                    }

                proof = verify_never_started_absence(
                    arguments,
                    environment,
                    context=context,
                    resolved=resolved,
                    repository=repository,
                    mount=mount,
                    deadline=config.deadline,
                )
                if proof != observation:
                    raise StateError("final early deletion authority differs")
                finish_failed_prepare_cleanup(
                    arguments,
                    environment,
                    request,
                    fqdn,
                    mount,
                    proof,
                    deadline=config.deadline,
                )
            else:
                if resume is not None:
                    raise StateError("cleanup recovery lacks its early deletion proof")
                proof = completed_provider_absence(
                    arguments.root,
                    resolved,
                    directory,
                    fqdn,
                    config.deadline,
                    arguments=arguments,
                )
                if (
                    proof["infrastructureID"]
                    != deletion["deletionObservation"]["infrastructureID"]
                ):
                    raise StateError("final deletion infrastructure identity differs")
                original_state = repository.read(fqdn)
                if original_state is not None:
                    original = original_state.manifest.document
                    if (
                        original["identity"]["infrastructureID"]
                        != proof["infrastructureID"]
                    ):
                        raise StateConflict(
                            "private cleanup differs from the deleted original"
                        )
                    retire_owned_attempt_inputs(
                        mount,
                        fqdn,
                        original["run"]["pipelineID"],
                        original["identity"]["sourceCommit"],
                    )
                retain_lifecycle_artifact(
                    arguments, environment, context, config.deadline, deletion=deletion
                )
                finish_original_generation(
                    repository, directory, fqdn, proof, rotate=False
                )
    result = {
        "status": "passed",
        "action": request.action,
        "cluster": context["cluster"],
        "project_id": int(required_env(environment, "CI_PROJECT_ID")),
        "pipeline_id": context["pipeline_id"],
        "job_id": int(required_env(environment, "CI_JOB_ID")),
        "source_sha": request.source_sha,
        "submitted_sha256": request.submitted_sha256,
        "dns_provider": context["dns_provider"],
        "credentials": context.get("credentials"),
        "aggregate": context.get("aggregate"),
    }
    if arguments.operation == "create":
        result[SSH_KEY_OPERATIONS] = ssh_operations
    if arguments.operation == "finish-create" and environment.get(
        CALLER_SMOKE_CREATE_PIPELINE
    ):
        api = project_api(environment)
        result["pairValidation"] = verify_caller_pair(
            api=api,
            root=arguments.root,
            inventory=read_yaml(arguments.root / "inventory/ci/smoke-tests.yaml"),
            current_result=result,
            current_state=state,
            identity=identity,
            required_jobs=lifecycle_required_jobs("create"),
            expected_runner_digest=required_env(
                environment, "K8S_DEPLOYER_TOOLBOX_BOOTSTRAP_IMAGE"
            ).rsplit("@", 1)[-1],
            output=arguments.output / "aggregate",
            resolved=resolved,
            allocation_factory=partial(
                allocation_dependency_for_pipeline,
                arguments,
                environment,
                api,
                submitted,
                resolved,
            ),
            reference_pipeline_id=environment[CALLER_SMOKE_CREATE_PIPELINE],
            deadline=config.deadline,
            limits=config.limits,
            current_installer_evidence=installer_evidence,
            dns_factory=partial(
                observe_pipeline_dns, arguments, environment, context, resolved
            ),
        )
    if arguments.operation == "finish-create":
        retain_lifecycle_artifact(arguments, environment, context, config.deadline)
    write_json(arguments.output / "result.json", result)
    if arguments.operation == "finish-create" and private_input.exists():
        private_input.unlink()
