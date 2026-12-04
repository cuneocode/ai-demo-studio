"""Aggregate an explicit required-job set from current native GitLab evidence."""

from __future__ import annotations

import json
import re
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

from scripts.lib.dns.dns_pipeline import PipelineStatus
from scripts.lib.http_api import (
    RESPONSE_LIMIT,
    HttpResponse,
    reject_constant,
    unique_object,
)
from scripts.lib.ipam import IpamError
from scripts.lib.ipam.models import Client, PoolConfig
from scripts.lib.ipam.pod_recovery_contract import (
    RECOVERY_RECORD_NAMES,
    RecoverySelection,
    validate_later_job_receipt,
    validate_pod_recovery_receipt,
)
from scripts.lib.ipam.resolution import (
    accepted_allocation_receipt,
    complete_verified_request,
)
from scripts.lib.ipam.selection import parse_request
from scripts.lib.ocp.installer_observation import (
    COLLECTOR_PHASES,
    MAX_EVIDENCE_BYTES,
    CollectorEvidence,
    InstallerEvidenceContext,
    read_collector_evidence,
)
from scripts.lib.project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    TOOLBOX_BOOTSTRAP_IMAGE,
    TOOLBOX_IMAGE,
    TOOLBOX_REPOSITORY,
    ci_key,
    project_name,
    read_yaml,
    required_env,
)
from scripts.lib.smoke.dns_smoke import validate_dns_phase_observations
from scripts.lib.smoke.smoke import validate_smoke_receipt
from scripts.lib.toolbox.toolbox_child import (
    TOOLBOX_PLAN_JOB,
    TOOLBOX_PROOF_SECONDS,
    TOOLBOX_REUSE_JOB,
    verified_child_job,
)
from scripts.lib.toolbox.toolbox_gates import SHA256, GateBlocked, RunIdentity
from scripts.lib.toolbox.toolbox_openshift import (
    CLEANUP_PASSED,
    PLAN_FINGERPRINT,
    ROUTED_BUILDER,
    VERIFIED_PROMOTED_RECIPE,
    VERIFIED_ROUTED_RECIPE,
    comparable_toolbox_recipe,
    resolve_run_identity,
    toolbox_fingerprint,
)
from scripts.lib.toolbox.toolbox_openshift_provider import (
    BUILD_REF,
    OwnedResourceReadback,
    ProviderError,
    native_list_resource_names,
    read_owned_resources_absent,
)
from scripts.lib.toolbox.toolbox_promotion import (
    PROMOTION_STEP_ERRORS,
    PromotionRefused,
    PromotionResult,
    PromotionStatus,
    project_api,
    promote_verified_image,
)

from .smoke_contract import (
    AGGREGATE_JOB,
    AGGREGATE_SMOKE,
    ALLOCATION_JOB,
    ALLOCATION_RECEIPT,
    COMMIT_REF_PROTECTED,
    DHCP_ACCESS_JOB,
    DNS_JOB,
    DNS_PHASES,
    HARBOR_ACCESS_JOB,
    IPAM_ACTION,
    NETWORK_PRESENT_JOB,
    PULL_SECRET_ACCESS_JOB,
    REQUEST_JOB,
    RUNTIME_JOBS,
    STATIC_JOB,
    TOOLBOX_BUILD_JOB,
    TOOLBOX_PRESENT_JOB,
    WORKSPACE_ACTION,
    WORKSPACE_JOB,
    WORKSPACE_RECONCILE,
    WORKSPACE_RECONCILE_JOB,
    WORKSPACE_VERIFY,
    DnsPhase,
    deployment_requested,
    request_requested,
    runtime_requested,
)
from .toolbox_smoke import (
    CLASSES,
    SmokeStatus,
    make_smoke_record,
    smoke_record_accepted,
    validate_smoke_record,
    write_smoke,
)

# Each access gate proves one system accepts this project's own key.
ACCESS_JOBS: Final = (DHCP_ACCESS_JOB, HARBOR_ACCESS_JOB, PULL_SECRET_ACCESS_JOB)
# Mutation gate over the setup.cfg [mutmut] scope (.gitlab/ci/static.yml).
UNIT_MUTATION_JOB: Final = "unit.mutation"
BASE_REQUIRED_JOBS: Final = (
    TOOLBOX_BUILD_JOB,
    TOOLBOX_PRESENT_JOB,
    STATIC_JOB,
    "installer.unit",
    "installer.ocp-workflow",
    UNIT_MUTATION_JOB,
    WORKSPACE_JOB,
    *ACCESS_JOBS,
)
DEPLOYMENT_REQUIRED_JOBS: Final = (TOOLBOX_PRESENT_JOB, *ACCESS_JOBS)
IPAM_JOBS: Final = {
    "inventory": "ipam.inventory",
    "pool": "ipam.pool",
    "smoke": "ipam.smoke",
    "recover-smoke": "ipam.recover-smoke",
}
TOOLBOX_OUTPUTS: Final = {
    TOOLBOX_BUILD_JOB: "reports/toolbox",
    TOOLBOX_PRESENT_JOB: "reports/toolbox-present",
}
# Lifecycle document each TOOLBOX_OUTPUTS directory holds.
TOOLBOX_LIFECYCLE_FILE: Final = "lifecycle.json"
PROBE_NAME: Final = re.compile(r"toolbox-readback-[0-9a-f]{12}")
BLOCKING_REASONS_ARTIFACT: Final = "blocking-reasons.txt"
# Reasons a failed or partial toolbox promotion records beside the aggregate.
PROMOTION_ERRORS_ARTIFACT: Final = "promotion-errors.txt"
# Promotion failures whose messages are fixed literals that carry no input value.
CONTROLLED_PROMOTION_ERRORS: Final = (GateBlocked, ProviderError)
PROMOTION_UNRESOLVED: Final = "toolbox promotion state is unresolved"
PROMOTION_RAISED: Final = "toolbox promotion raised "
# Remaining resource of a promotion that may have changed state and not restored it.
PARTIAL_PROMOTION: Final = "partial toolbox promotion"


class AggregateApi(Protocol):
    """Describe the bounded GitLab reads required by the aggregate."""

    project_id: int

    def request(
        self,
        method: str,
        endpoint: str,
        payload: Mapping[str, object] | None = None,
        *,
        deadline: float | None = None,
        max_attempts: int = 1,
    ) -> HttpResponse:
        """Read one bounded native GitLab document."""

    def collection(
        self, endpoint: str, *, deadline: float | None = None, max_attempts: int = 1
    ) -> tuple[Mapping[str, object], ...]:
        """Read the complete current-pipeline job collection."""

    def raw_get(self, endpoint: str, *, response_limit: int = RESPONSE_LIMIT) -> bytes:
        """Read one bounded individual artifact without archive extraction.

        :param endpoint: Project-relative path of the selected artifact.
        :param response_limit: Maximum response bytes for this read.
        :returns: Original artifact bytes within the selected bound.
        """


@dataclass(frozen=True, slots=True)
class AggregateResult:
    """Return the selected acceptance result and its exact evidence identity."""

    status: SmokeStatus
    candidate_digest: str | None
    job_count: int
    checks: Mapping[str, bool]
    blocking_reasons: tuple[str, ...]
    remaining_resources: tuple[str, ...] = ()
    owned_builds: tuple[str, ...] = ()
    owned_pods: tuple[str, ...] = ()
    installer_evidence: CollectorEvidence | None = None
    toolbox_checksums: Mapping[str, str] | None = None


@dataclass(frozen=True, slots=True)
class RequiredResult:
    """Return final selected-set acceptance and promotion outcomes."""

    status: SmokeStatus
    aggregate: AggregateResult
    cleanup: OwnedResourceReadback | None
    promotion: PromotionResult | None
    smoke: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class _SmokeExpectation:
    """Bind one selected job to its inventory evidence and smoke class."""

    evidence: str
    smoke_class: str


@dataclass(frozen=True, slots=True)
class _SmokeSource:
    """Bind phase validation to the caller's immutable pipeline identity."""

    pipeline_id: str
    commit: str
    standards_revision: str
    bootstrap_runner_digest: str


@dataclass(frozen=True, slots=True)
class AllocationDependency:
    """Bind allocation to its native producer and actual installer input.

    Original input precedes renderer defaults; resolved input stays private.
    Pool configuration is independently selected, never loaded from evidence.
    Raw transport-byte digests remain owned by request receipt validation.
    """

    producer_pipeline_id: str
    producer_job_id: int
    bridge_job_id: int | None
    submitted_input: Mapping[str, object]
    resolved_input: Mapping[str, object]
    config: PoolConfig
    client: Client


@dataclass(frozen=True, slots=True)
class _SmokeInspection:
    """Return one phase's validated envelope and classified acceptance result."""

    record: Mapping[str, object]
    identity_matches: bool
    accepted: bool
    reasons: tuple[str, ...]
    installer_evidence: CollectorEvidence | None = None


InstallerContext = (
    InstallerEvidenceContext
    | Callable[[Mapping[str, object]], InstallerEvidenceContext]
)


@dataclass(frozen=True, slots=True)
class _ToolboxCleanupEvidence:
    """Retain exact cleanup targets even when the producing job failed.

    ``writer`` is the smoke inspection of the build.toolbox job in the native
    child pipeline of a routed toolbox.present job, and None otherwise.
    """

    accepted: bool
    remaining_resources: tuple[str, ...]
    owned_builds: tuple[str, ...]
    owned_pods: tuple[str, ...]
    writer: _SmokeInspection | None = None
    checksums: Mapping[str, str] | None = None


def _inventory_expectations(
    inventory: object, required_jobs: Sequence[str]
) -> dict[str, _SmokeExpectation]:
    """Resolve declared evidence and smoke class for every required job."""
    if not isinstance(inventory, dict):
        raise TypeError("smoke inventory must be an object")
    if any(not isinstance(name, str) for name in required_jobs):
        raise TypeError("required smoke job names must be strings")
    if (
        not required_jobs
        or any(not name for name in required_jobs)
        or len(set(required_jobs)) != len(required_jobs)
    ):
        raise ValueError("required smoke selection is invalid")
    spec = inventory.get("spec")
    tests = spec.get("tests") if isinstance(spec, dict) else None
    if not isinstance(tests, list):
        raise TypeError("smoke inventory tests must be an array")
    expectations: dict[str, _SmokeExpectation] = {}
    for name in required_jobs:
        matches = [
            item
            for item in tests
            if isinstance(item, dict) and item.get("name") == name
        ]
        if len(matches) != 1:
            raise ValueError("required smoke inventory entry must be unique: " + name)
        evidence = matches[0].get("evidence")
        smoke_class = matches[0].get("smokeClass")
        if (
            not isinstance(evidence, str)
            or not evidence.startswith("reports/smoke/")
            or not evidence.endswith(".json")
            or ".." in Path(evidence).parts
        ):
            raise ValueError("required smoke evidence path is invalid: " + name)
        if not isinstance(smoke_class, str) or smoke_class not in CLASSES:
            raise ValueError("required smoke class is invalid: " + name)
        if name == DNS_JOB and evidence != DNS_PHASES[0].evidence:
            raise ValueError("required DNS primary artifact path differs")
        expectations[name] = _SmokeExpectation(evidence, smoke_class)
    return expectations


def _decode_record(raw: bytes) -> dict[str, object]:
    """Decode one bounded strict JSON artifact through the canonical validator."""
    try:
        document = json.loads(
            raw,
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
    except (TypeError, ValueError):
        raise ValueError("smoke artifact is not strict JSON") from None
    return validate_smoke_record(document)


def _decode_document(raw: bytes) -> dict[str, object]:
    """Decode a strict JSON object without adding an evidence wrapper."""
    try:
        document = json.loads(
            raw,
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
    except (TypeError, ValueError):
        raise ValueError("supporting artifact is not strict JSON") from None
    if not isinstance(document, dict):
        raise TypeError("supporting artifact is not an object")
    return {str(key): value for key, value in document.items()}


def _supporting_document(
    api: AggregateApi, job_id: int, path: str
) -> dict[str, object]:
    """Download one exact supporting artifact from the selected native job."""
    return _decode_document(
        api.raw_get(
            "/jobs/" + str(job_id) + "/artifacts/" + urllib.parse.quote(path, safe="/")
        )
    )


def _allocation_pipeline(
    api: AggregateApi,
    source: _SmokeSource,
    dependency: AllocationDependency,
) -> str:
    """Resolve the selected native producer, including same-project child flow."""
    producer = dependency.producer_pipeline_id
    if (
        not isinstance(producer, str)
        or re.fullmatch(r"[1-9][0-9]*", producer) is None
        or type(dependency.producer_job_id) is not int
        or dependency.producer_job_id <= 0
    ):
        raise ValueError("allocation native producer identity is invalid")
    if producer == source.pipeline_id:
        if dependency.bridge_job_id is not None:
            raise ValueError("same-pipeline allocation declares a child bridge")
        return producer
    bridge_id = dependency.bridge_job_id
    if type(bridge_id) is not int or bridge_id <= 0:
        raise ValueError("allocation parent-to-child bridge identity is missing")
    bridges = api.collection("/pipelines/" + producer + "/bridges")
    matches = [bridge for bridge in bridges if bridge.get("id") == bridge_id]
    if len(matches) != 1:
        raise ValueError("allocation parent-to-child bridge is not unique")
    bridge = matches[0]
    downstream = bridge.get("downstream_pipeline")
    if (
        bridge.get("retried") is True
        or bridge.get("allow_failure") is not False
        or bridge.get("status") not in (PipelineStatus.RUNNING, PipelineStatus.SUCCESS)
        or not isinstance(downstream, Mapping)
        or str(downstream.get("id")) != source.pipeline_id
        or downstream.get("sha") != source.commit
    ):
        raise ValueError("allocation parent-to-child bridge read-back differs")
    # A mirror bridge remains running while this child aggregate executes.
    # The caller's final observer independently requires terminal success.
    return producer


def _validate_allocation_dependency(
    api: AggregateApi,
    source: _SmokeSource,
    job_id: int,
    dependency: AllocationDependency,
) -> Mapping[str, object]:
    """Verify native allocation provenance and fresh ownership before acceptance.

    The merged IPAM resolver owns receipt shape, canonical fingerprints and
    fresh NetBox reads. This consumer only adds native CI provenance and checks
    that the actual installer input uses that independently verified pair.
    """
    document = _supporting_document(api, job_id, ALLOCATION_RECEIPT)
    if (
        document.get("sourceCommit") != source.commit
        or document.get("pipelineId") != source.pipeline_id
        or document.get("jobId") != str(job_id)
    ):
        raise ValueError("allocation receipt native identity differs")
    accepted = accepted_allocation_receipt(document, dependency.config)
    completed = complete_verified_request(
        dependency.submitted_input, accepted, dependency.client
    )
    if parse_request(completed, explicit=True) != parse_request(
        dependency.resolved_input, explicit=True
    ):
        raise ValueError("installer input differs from verified allocation")
    return accepted.to_dict()


def _inspect_smoke(
    api: AggregateApi,
    source: _SmokeSource,
    name: str,
    job_id: int,
    expectation: _SmokeExpectation,
    phase: DnsPhase | None,
    recovery_selection: RecoverySelection | None = None,
    *,
    installer: InstallerContext | None = None,
    native_job: Mapping[str, object] | None = None,
) -> _SmokeInspection:
    """Apply the same envelope checks to each required native-job phase.

    :param api: Existing bounded native-job artifact reader.
    :param source: Exact caller-selected pipeline and source identity.
    :param name: Required native job name.
    :param job_id: Unique current native job identifier.
    :param expectation: Single canonical inventory record for that job.
    :param phase: Registered DNS phase, or the existing single-artifact mode.
    :param recovery_selection: Native pipeline recovery selectors, when selected.
    :param installer: Installer validation context or loader bound to the selected job.
    :param native_job: Current native producer selected by the aggregate.
    :returns: Validated envelope, identity/acceptance booleans and rejection reasons.
    """
    evidence = phase.evidence if phase is not None else expectation.evidence
    label = "job " + name + (" phase " + phase.name if phase is not None else "")
    try:
        record = _decode_record(
            api.raw_get(
                "/jobs/"
                + str(job_id)
                + "/artifacts/"
                + urllib.parse.quote(evidence, safe="/")
            )
        )
    except (OSError, RuntimeError, TypeError, ValueError, KeyError) as error:
        return _SmokeInspection(
            {}, False, False, (label + " smoke artifact is invalid: " + str(error),)
        )
    candidate = record.get("candidate_digest")
    expected_runner = (
        source.bootstrap_runner_digest if name in TOOLBOX_OUTPUTS else candidate
    )
    identity_matches = (
        record.get("job") == name
        and record.get("class") == expectation.smoke_class
        and record.get("job_id") == str(job_id)
        and record.get("pipeline_id") == source.pipeline_id
        and record.get("commit") == source.commit
        and record.get("standards_revision") == source.standards_revision
        and record.get("runner_digest") == expected_runner
        and (phase is None or record.get("run_id") == str(job_id) + "-" + phase.name)
    )
    reasons: list[str] = []
    accepted_warnings = 0
    installer_evidence = None
    installer_valid = True
    if name == "cluster.install" and (installer is not None or record["warnings"]):
        try:
            if installer is None or native_job is None:
                raise ValueError("installer evidence context is missing")
            installer_evidence, accepted_warnings = _verify_installer_evidence(
                api,
                source,
                native_job,
                record,
                installer(native_job) if callable(installer) else installer,
            )
        except (OSError, RuntimeError, TypeError, ValueError, KeyError) as error:
            reasons.append(label + " installer evidence rejected: " + str(error))
            installer_valid = False
    accepted = (
        installer_valid
        and smoke_record_accepted(record, accepted_warning_count=accepted_warnings)
        and isinstance(candidate, str)
        and SHA256.fullmatch(candidate) is not None
    )
    if not identity_matches:
        reasons.append(label + " smoke identity differs")
    if not accepted:
        reasons.append(label + " smoke result is not accepted")
    if phase is not None:
        try:
            validate_dns_phase_observations(
                _supporting_document(api, job_id, phase.observations), record, phase
            )
        except (OSError, RuntimeError, TypeError, ValueError, KeyError) as error:
            reasons.append(label + " supporting evidence rejected: " + str(error))
            accepted = False
    if name == IPAM_JOBS["smoke"] and phase is None:
        try:
            smoke_receipt = _supporting_document(api, job_id, "reports/ipam/smoke.json")
            validate_smoke_receipt(
                smoke_receipt,
                commit=source.commit,
                pipeline_id=source.pipeline_id,
                job_id=str(job_id),
            )
        except (ValueError, IpamError):
            reasons.append(label + " supporting IPAM receipt is invalid")
            accepted = False
        except (OSError, RuntimeError, TypeError, KeyError):
            reasons.append(label + " supporting IPAM receipt is unavailable")
            accepted = False
    if name == IPAM_JOBS["recover-smoke"] and phase is None:
        if (
            recovery_selection is not None
            and recovery_selection.parent_loss is not None
        ):
            reasons.append(
                label + " parent-loss producer evidence cannot satisfy recovery"
            )
            accepted = False
            return _SmokeInspection(record, identity_matches, accepted, tuple(reasons))
        try:
            if recovery_selection is None:
                raise ValueError("native recovery selection is missing")
            if not isinstance(candidate, str):
                raise TypeError("recovery candidate identity is invalid")
            if recovery_selection.origin_job_id is not None:
                validate_later_job_receipt(
                    _supporting_document(
                        api, job_id, "reports/ipam/recover-smoke.json"
                    ),
                    candidate_digest=candidate,
                    commit=source.commit,
                    pipeline_id=source.pipeline_id,
                    job_id=str(job_id),
                    origin_job_id=recovery_selection.origin_job_id,
                    api=api,
                    records={
                        record_name: _supporting_document(
                            api,
                            job_id,
                            "reports/ipam/recovery/" + record_name + ".json",
                        )
                        for record_name in RECOVERY_RECORD_NAMES
                    },
                )
            else:
                smoke_receipt = _supporting_document(
                    api, job_id, "reports/ipam/smoke.json"
                )
                validate_smoke_receipt(
                    smoke_receipt,
                    commit=source.commit,
                    pipeline_id=source.pipeline_id,
                    job_id=str(job_id),
                )
                validate_pod_recovery_receipt(
                    _supporting_document(
                        api, job_id, "reports/ipam/recover-smoke.json"
                    ),
                    smoke_receipt,
                    candidate_digest=candidate,
                )
        except (ValueError, IpamError):
            reasons.append(label + " supporting IPAM receipt is invalid")
            accepted = False
        except (OSError, RuntimeError, TypeError, KeyError):
            reasons.append(label + " supporting IPAM receipt is unavailable")
            accepted = False
    return _SmokeInspection(
        record, identity_matches, accepted, tuple(reasons), installer_evidence
    )


def _verify_installer_evidence(
    api: AggregateApi,
    source: _SmokeSource,
    job: Mapping[str, object],
    record: Mapping[str, object],
    context: InstallerEvidenceContext,
) -> tuple[CollectorEvidence, int]:
    """Replay native operations instead of trusting an exception claim in JSON."""
    evidence = read_collector_evidence(
        lambda path: api.raw_get(
            f"/jobs/{job['id']}/artifacts/" + urllib.parse.quote(path, safe="/"),
            response_limit=MAX_EVIDENCE_BYTES,
        ),
        context,
        job,
        pipeline_id=source.pipeline_id,
        source=source.commit,
    )
    counts = (evidence.initial[2], evidence.repeat[2])
    accepted_count = sum(counts)
    if accepted_count or record["warnings"]:
        for (_, filename), count in zip(COLLECTOR_PHASES, counts, strict=True):
            phase_record = validate_smoke_record(
                _supporting_document(
                    api,
                    job["id"],
                    "reports/cluster-lifecycle/smoke/" + filename,
                )
            )
            if (
                any(
                    phase_record[key] != record[key]
                    for key in (
                        "job",
                        "class",
                        "commit",
                        "standards_revision",
                        "pipeline_id",
                        "job_id",
                        "runner_digest",
                        "candidate_digest",
                    )
                )
                or phase_record["run_id"] != source.pipeline_id
                or not smoke_record_accepted(phase_record, accepted_warning_count=count)
            ):
                raise ValueError("installer phase smoke differs from native evidence")
    return evidence, accepted_count


def _toolbox_cleanup(
    api: AggregateApi,
    job_id: int,
    job_name: str,
    pipeline_id: str,
    commit: str,
    *,
    reuse_fingerprint: str | None = None,
    require_route: bool = False,
    candidate_digest: object = None,
    source: _SmokeSource | None = None,
    writer_expectation: _SmokeExpectation | None = None,
) -> _ToolboxCleanupEvidence:
    """Verify run-owned probe and Build absence from their exact native job.

    When toolbox.present is routed to a child build.toolbox job, that job's
    smoke record is inspected with the child pipeline ID and the standards
    revision and bootstrap runner digest of ``source``, against
    ``writer_expectation``. A routed writer without both raises ValueError.
    """
    directory = TOOLBOX_OUTPUTS[job_name]
    lifecycle = _supporting_document(
        api, job_id, directory + "/" + TOOLBOX_LIFECYCLE_FILE
    )
    readback = _supporting_document(api, job_id, directory + "/readback.json")
    observed_checksums = readback.get("checksums")
    checksums = (
        dict(observed_checksums)
        if isinstance(observed_checksums, dict)
        and all(
            isinstance(name, str) and isinstance(value, str)
            for name, value in observed_checksums.items()
        )
        else None
    )
    cleanup = _supporting_document(api, job_id, directory + "/cleanup.json")
    lifecycle_status = lifecycle.get("status")
    cleanup_status = lifecycle.get("cleanup_status")
    cleanup_errors = cleanup.get("errors")
    if (
        lifecycle_status not in ("passed", "failed")
        or cleanup_status not in ("passed", "failed")
        or lifecycle.get("commit") != commit
        or lifecycle.get("pipeline_id") != pipeline_id
        or lifecycle.get("job_id") != str(job_id)
        or set(cleanup) != set(CLEANUP_PASSED)
        or type(cleanup.get("container_absent")) is not bool
        or type(cleanup.get("auth_directory_absent")) is not bool
        or not isinstance(cleanup_errors, list)
        or any(not isinstance(error, str) or not error for error in cleanup_errors)
    ):
        raise ValueError("toolbox lifecycle cleanup identity differs")
    routed = lifecycle.get(VERIFIED_ROUTED_RECIPE) is True
    if require_route and not routed:
        raise ValueError("toolbox presence lost its required child proof")
    if reuse_fingerprint is not None and (
        (
            job_name == TOOLBOX_PRESENT_JOB
            and not (routed or lifecycle.get(VERIFIED_PROMOTED_RECIPE) is True)
        )
        or lifecycle.get(PLAN_FINGERPRINT) != reuse_fingerprint
        or not isinstance(candidate_digest, str)
        or SHA256.fullmatch(candidate_digest) is None
        or lifecycle.get("digest") != candidate_digest
    ):
        raise ValueError("toolbox reuse evidence differs from the selected recipe")
    build_ref = lifecycle.get("build_ref")
    reused = lifecycle.get("reused")
    if type(reused) is not bool:
        raise ValueError("toolbox lifecycle reuse state is invalid")
    probe_name = readback.get("pod_name")
    probe_uid = readback.get("pod_uid")
    owned_pods: tuple[str, ...] = ()
    if (
        isinstance(probe_name, str)
        and PROBE_NAME.fullmatch(probe_name) is not None
        and isinstance(probe_uid, str)
        and probe_uid
    ):
        owned_pods = (probe_name,)
    elif (
        lifecycle_status == SmokeStatus.PASSED
        or probe_name is not None
        or probe_uid is not None
    ):
        raise ValueError("toolbox probe cleanup identity differs")
    cleanup_accepted = (
        lifecycle_status == SmokeStatus.PASSED
        and cleanup_status == SmokeStatus.PASSED
        and cleanup == CLEANUP_PASSED
    )
    if job_name == TOOLBOX_PRESENT_JOB or reused:
        if build_ref is not None:
            raise ValueError("reused toolbox lifecycle declares an owned Build")
        if routed:
            if (
                job_name != TOOLBOX_PRESENT_JOB
                or reuse_fingerprint is None
                or lifecycle.get(VERIFIED_PROMOTED_RECIPE) is True
            ):
                raise ValueError("toolbox routing has contradictory source evidence")
            child_id, child_name, child_job = verified_child_job(
                api, int(pipeline_id), commit, time.monotonic() + TOOLBOX_PROOF_SECONDS
            )
            routed_builder = lifecycle.get(ROUTED_BUILDER)
            expected_builder = (
                None if child_name == TOOLBOX_REUSE_JOB else [child_id, child_job]
            )
            if routed_builder != expected_builder:
                raise ValueError("toolbox routed writer differs from current child")
            if child_name == TOOLBOX_BUILD_JOB:
                if source is None or writer_expectation is None:
                    raise ValueError("toolbox routed writer lacks its smoke identity")
                child_cleanup = _toolbox_cleanup(
                    api,
                    child_job,
                    TOOLBOX_BUILD_JOB,
                    str(child_id),
                    commit,
                    reuse_fingerprint=reuse_fingerprint,
                    candidate_digest=candidate_digest,
                )
                writer = _inspect_smoke(
                    api,
                    _SmokeSource(
                        str(child_id),
                        commit,
                        source.standards_revision,
                        source.bootstrap_runner_digest,
                    ),
                    TOOLBOX_BUILD_JOB,
                    child_job,
                    writer_expectation,
                    None,
                )
                return _ToolboxCleanupEvidence(
                    cleanup_accepted and child_cleanup.accepted,
                    child_cleanup.remaining_resources,
                    child_cleanup.owned_builds,
                    owned_pods + child_cleanup.owned_pods,
                    writer,
                    checksums,
                )
        elif lifecycle.get(ROUTED_BUILDER) is not None:
            raise ValueError("toolbox writer identity lacks its route")
        return _ToolboxCleanupEvidence(
            cleanup_accepted,
            (),
            (),
            owned_pods,
            checksums=checksums,
        )
    if not isinstance(build_ref, str):
        if lifecycle_status == SmokeStatus.PASSED:
            raise ValueError("built toolbox lifecycle lacks its owned Build")
        return _ToolboxCleanupEvidence(False, (), (), owned_pods)
    match = BUILD_REF.fullmatch(build_ref)
    if match is None:
        raise ValueError("built toolbox lifecycle Build identity is invalid")
    build_name = match.group(1)
    remaining: list[str] = []
    native_evidence_valid = True
    try:
        builds = _supporting_document(
            api, job_id, directory + "/build-cleanup/builds.json"
        )
        remaining.extend(
            native_list_resource_names(
                builds,
                "build",
                expected_name=build_name,
            )
        )
    except (OSError, RuntimeError, TypeError, ValueError):
        native_evidence_valid = False
    try:
        pods = _supporting_document(api, job_id, directory + "/build-cleanup/pods.json")
        remaining.extend(
            native_list_resource_names(
                pods,
                "pod",
                owner_label=("openshift.io/build.name", build_name),
            )
        )
    except (OSError, RuntimeError, TypeError, ValueError):
        native_evidence_valid = False
    return _ToolboxCleanupEvidence(
        cleanup_accepted and native_evidence_valid and not remaining,
        tuple(remaining),
        (build_name,),
        owned_pods,
    )


def _negative_path_probe() -> bool:
    """Exercise the real strict validator with a deliberately incomplete record."""
    try:
        validate_smoke_record({"version": 1})
    except ValueError:
        return True
    return False


def aggregate_pipeline(
    api: AggregateApi,
    inventory: object,
    *,
    pipeline_id: str,
    commit: str,
    standards_revision: str,
    expected_runner_digest: str,
    required_jobs: Sequence[str],
    output: Path,
    allocation: AllocationDependency | None = None,
    installer: InstallerContext | None = None,
    reuse_fingerprint: str | None = None,
) -> AggregateResult:
    """Verify each caller-selected job and its exact individual smoke artifact."""
    if (
        not pipeline_id.isdigit()
        or re.fullmatch(r"[0-9a-f]{40}", commit) is None
        or re.fullmatch(r"[0-9a-f]{40}", standards_revision) is None
        or SHA256.fullmatch(expected_runner_digest) is None
    ):
        raise ValueError("aggregate source identity is invalid")
    expectations = _inventory_expectations(inventory, required_jobs)
    if allocation is not None and ALLOCATION_JOB not in required_jobs:
        raise ValueError("allocation context requires its selected native job")
    if installer is not None and "cluster.install" not in required_jobs:
        raise ValueError("installer context requires its selected native job")
    source = _SmokeSource(
        pipeline_id, commit, standards_revision, expected_runner_digest
    )
    recovery_selection = (
        RecoverySelection.from_pipeline(api, pipeline_id)
        if IPAM_JOBS["recover-smoke"] in required_jobs
        else None
    )
    jobs = api.collection("/pipelines/" + pipeline_id + "/jobs?include_retried=false")
    verify_reuse = (
        reuse_fingerprint is not None
        and TOOLBOX_BUILD_JOB in required_jobs
        and TOOLBOX_PRESENT_JOB in required_jobs
        and not any(job.get("name") == TOOLBOX_BUILD_JOB for job in jobs)
    )
    if verify_reuse:
        required_jobs = tuple(
            name for name in required_jobs if name != TOOLBOX_BUILD_JOB
        )
    output.mkdir(parents=True, exist_ok=True)
    reasons: list[str] = []
    rows = ["job\tjob_id\tnative_status\tsmoke_status\tcandidate_digest"]
    candidates: list[str] = []
    accepted = 0
    native_ok = True
    evidence_ok = True
    cleanup_ok = True
    remaining_resources: list[str] = []
    owned_builds: list[str] = []
    owned_pods: list[str] = []
    installer_evidence = None
    observed_toolbox_checksums = None

    for name in required_jobs:
        selected_source = source
        selected_jobs = jobs
        if name == ALLOCATION_JOB:
            try:
                if allocation is None:
                    raise ValueError("required allocation context is missing")
                producer_pipeline = _allocation_pipeline(api, source, allocation)
                selected_source = _SmokeSource(
                    producer_pipeline,
                    commit,
                    standards_revision,
                    expected_runner_digest,
                )
                if producer_pipeline != pipeline_id:
                    selected_jobs = api.collection(
                        "/pipelines/"
                        + producer_pipeline
                        + "/jobs?include_retried=false"
                    )
            except (OSError, RuntimeError, TypeError, ValueError) as error:
                reasons.append("job " + name + " dependency rejected: " + str(error))
                evidence_ok = False
                rows.append(name + "\t\tinvalid\tmissing\t")
                continue
        matches = [job for job in selected_jobs if job.get("name") == name]
        if not matches:
            reasons.append("required job " + name + " is missing")
            native_ok = False
            rows.append(name + "\t\tmissing\tmissing\t")
            continue
        if len(matches) != 1:
            reasons.append("required job " + name + " is duplicated")
            native_ok = False
            rows.append(name + "\t\tduplicated\tmissing\t")
            continue
        job = matches[0]
        job_id = job.get("id")
        native_status = job.get("status")
        pipeline = job.get("pipeline")
        if native_status != "success":
            reasons.append(
                "required job " + name + " native status is " + str(native_status)
            )
            native_ok = False
        if (
            not isinstance(job_id, int)
            or isinstance(job_id, bool)
            or job_id <= 0
            or not isinstance(pipeline, Mapping)
            or str(pipeline.get("id")) != selected_source.pipeline_id
            or pipeline.get("sha") != commit
            or (
                name == ALLOCATION_JOB
                and (
                    allocation is None
                    or job_id != allocation.producer_job_id
                    or job.get("allow_failure") is not False
                )
            )
        ):
            reasons.append("required job " + name + " native identity differs")
            evidence_ok = False
            rows.append(name + "\t\t" + str(native_status) + "\tmissing\t")
            continue
        phases: tuple[DnsPhase | None, ...] = DNS_PHASES if name == DNS_JOB else (None,)
        inspections = tuple(
            _inspect_smoke(
                api,
                selected_source,
                name,
                job_id,
                expectations[name],
                phase,
                recovery_selection,
                installer=installer,
                native_job=job,
            )
            for phase in phases
        )
        allocation_accepted = True
        if name == ALLOCATION_JOB:
            try:
                if allocation is None:
                    raise ValueError("required allocation context is missing")
                _validate_allocation_dependency(
                    api, selected_source, job_id, allocation
                )
            except (OSError, RuntimeError, TypeError, ValueError, KeyError) as error:
                reasons.append(
                    "job " + name + " supporting evidence rejected: " + str(error)
                )
                evidence_ok = False
                allocation_accepted = False
        for inspection in inspections:
            reasons.extend(inspection.reasons)
            record = inspection.record
            candidate = record.get("candidate_digest")
            if isinstance(candidate, str):
                candidates.append(candidate)
            remaining = record.get("remaining_resources")
            if isinstance(remaining, list):
                remaining_resources.extend(
                    name + ":" + value for value in remaining if isinstance(value, str)
                )
            phase_checks = record.get("checks")
            if (
                not isinstance(phase_checks, dict)
                or phase_checks.get("cleanup") is not True
                or remaining != []
            ):
                cleanup_ok = False
        identity_matches = all(item.identity_matches for item in inspections)
        accepted_smoke = (
            all(item.accepted for item in inspections) and allocation_accepted
        )
        smoke_status = ",".join(
            str(item.record.get("status", "invalid")) for item in inspections
        )
        candidate = inspections[0].record.get("candidate_digest")
        if not identity_matches or not accepted_smoke:
            evidence_ok = False
        native_cleanup_accepted = True
        if name in TOOLBOX_OUTPUTS:
            try:
                native_cleanup = _toolbox_cleanup(
                    api,
                    job_id,
                    name,
                    pipeline_id,
                    commit,
                    reuse_fingerprint=(
                        reuse_fingerprint
                        if verify_reuse and name == TOOLBOX_PRESENT_JOB
                        else None
                    ),
                    require_route=name == TOOLBOX_PRESENT_JOB
                    and any(job.get("name") == TOOLBOX_PLAN_JOB for job in jobs),
                    candidate_digest=candidate,
                    source=source,
                    # verify_reuse removed build.toolbox from required_jobs
                    # after expectations were resolved, so its entry remains.
                    writer_expectation=expectations.get(TOOLBOX_BUILD_JOB),
                )
            except (OSError, RuntimeError, TypeError, ValueError):
                reasons.append("job " + name + " native cleanup evidence is invalid")
                evidence_ok = False
                cleanup_ok = False
                native_cleanup_accepted = False
            else:
                if name == TOOLBOX_PRESENT_JOB:
                    observed_toolbox_checksums = native_cleanup.checksums
                writer = native_cleanup.writer
                if writer is not None:
                    reasons.extend(writer.reasons)
                    # The routed writer must have published the same image the
                    # presence job verified.
                    writer_candidate = (
                        writer.record.get("candidate_digest") == candidate
                    )
                    if not writer_candidate:
                        reasons.append(
                            "job "
                            + TOOLBOX_BUILD_JOB
                            + " candidate differs from "
                            + TOOLBOX_PRESENT_JOB
                        )
                    identity_matches = (
                        identity_matches
                        and writer.identity_matches
                        and writer_candidate
                    )
                    accepted_smoke = accepted_smoke and writer.accepted
                    if not (
                        writer.identity_matches and writer.accepted and writer_candidate
                    ):
                        evidence_ok = False
                remaining_resources.extend(
                    name + ":" + value for value in native_cleanup.remaining_resources
                )
                owned_builds.extend(native_cleanup.owned_builds)
                owned_pods.extend(native_cleanup.owned_pods)
                if native_cleanup.remaining_resources:
                    reasons.append("job " + name + " retains owned resources")
                    cleanup_ok = False
                    native_cleanup_accepted = False
                elif not native_cleanup.accepted:
                    reasons.append(
                        "job " + name + " native cleanup evidence is invalid"
                    )
                    cleanup_ok = False
                    native_cleanup_accepted = False
        accepted_smoke = accepted_smoke and native_cleanup_accepted
        if not native_cleanup_accepted:
            reasons.append("job " + name + " smoke result is not accepted")
            evidence_ok = False
        if native_status == "success" and identity_matches and accepted_smoke:
            accepted += 1
            if name == "cluster.install":
                installer_evidence = inspections[0].installer_evidence
        rows.append(
            "\t".join(
                (
                    name,
                    str(job_id),
                    str(native_status),
                    smoke_status,
                    str(candidate or ""),
                )
            )
        )

    candidate_matches = bool(candidates) and len(set(candidates)) == 1
    if not candidate_matches and not reasons:
        reasons.append("required smoke candidate identities differ")
    checks = {
        "startup": True,
        "tools": bool(expectations),
        "entrypoint": native_ok and accepted == len(required_jobs),
        "negative_path": _negative_path_probe(),
        "readback": evidence_ok and candidate_matches,
        "cleanup": cleanup_ok,
    }
    status = (
        SmokeStatus.PASSED
        if not reasons and all(checks.values())
        else SmokeStatus.FAILED
    )
    output.joinpath("results.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    _write_reasons(output.joinpath(BLOCKING_REASONS_ARTIFACT), reasons)
    return AggregateResult(
        status=status,
        candidate_digest=(candidates[0] if status == SmokeStatus.PASSED else None),
        job_count=accepted,
        checks=checks,
        blocking_reasons=tuple(reasons),
        remaining_resources=tuple(remaining_resources),
        owned_builds=tuple(owned_builds),
        owned_pods=tuple(owned_pods),
        installer_evidence=installer_evidence if status == SmokeStatus.PASSED else None,
        toolbox_checksums=observed_toolbox_checksums
        if status == SmokeStatus.PASSED
        else None,
    )


def _standards_revision(root: Path) -> str:
    """Read the exact Standards revision selected by the current source."""
    binding = read_yaml(root / "standards-binding.yaml")
    spec = binding.get("spec") if isinstance(binding, dict) else None
    source = spec.get("source") if isinstance(spec, dict) else None
    revision = source.get("revision") if isinstance(source, dict) else None
    if not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise ValueError("Standards binding revision is invalid")
    return revision


def current_required_jobs(environment: Mapping[str, str]) -> tuple[str, ...]:
    """Select the approved intermediate set without claiming later live acceptance."""
    selected = list(
        DEPLOYMENT_REQUIRED_JOBS
        if deployment_requested(environment)
        else BASE_REQUIRED_JOBS
    )
    if environment.get(COMMIT_REF_PROTECTED) == "true":
        selected.append(NETWORK_PRESENT_JOB)
    if runtime_requested(environment):
        selected.extend(RUNTIME_JOBS)
    if request_requested(environment):
        selected.append(REQUEST_JOB)
    if environment.get("CLUSTER_ACTION") == "create":
        selected.append(DNS_JOB)
    ipam_action = environment.get(IPAM_ACTION, "")
    if ipam_action:
        try:
            selected.append(IPAM_JOBS[ipam_action])
        except KeyError:
            raise ValueError(
                "IPAM action must be inventory, pool, smoke, or recover-smoke"
            ) from None
    workspace_action = environment.get(WORKSPACE_ACTION, WORKSPACE_VERIFY)
    if workspace_action not in (WORKSPACE_VERIFY, WORKSPACE_RECONCILE):
        raise ValueError("workspace action must be verify or reconcile")
    if workspace_action == WORKSPACE_RECONCILE:
        selected.append(WORKSPACE_RECONCILE_JOB)
    return tuple(selected)


def _write_reasons(path: Path, reasons: Sequence[str]) -> None:
    """Write one reason per line, as every reasons artifact here is read."""
    path.write_text("".join(reason + "\n" for reason in reasons), encoding="utf-8")


def _promotion_error(error: Exception) -> str:
    """Name a raised promotion failure without copying uncontrolled diagnostics."""
    reason = PROMOTION_RAISED + type(error).__name__
    if isinstance(error, CONTROLLED_PROMOTION_ERRORS):
        return reason + ": " + str(error)
    return reason


def execute_required_result(
    root: Path,
    inventory_path: Path,
    build_config: Path,
    output: Path,
    environment: Mapping[str, str],
    *,
    required_jobs: Sequence[str],
    api: AggregateApi | None = None,
    observe_cleanup: Callable[..., OwnedResourceReadback] | None = None,
    run_id: str,
    allocation: AllocationDependency | None = None,
) -> RequiredResult:
    """Aggregate the explicit set, then coordinate promotion only after acceptance."""
    if environment.get("CI_JOB_NAME") != AGGREGATE_JOB:
        raise ValueError("required result must run in its canonical CI job")
    project = project_name(root)
    commit = required_env(environment, "CI_COMMIT_SHA")
    pipeline_id = required_env(environment, "CI_PIPELINE_ID")
    job_id = required_env(environment, "CI_JOB_ID")
    if not job_id.isascii() or not job_id.isdecimal() or int(job_id) <= 0:
        raise ValueError("required result job identifier is invalid")
    namespace = required_env(environment, ci_key(project, CI_NAMESPACE))
    kubeconfig = Path(required_env(environment, ci_key(project, BOOTSTRAP_KUBECONFIG)))
    bootstrap_image = required_env(
        environment,
        TOOLBOX_IMAGE
        if allocation is not None
        else ci_key(project, TOOLBOX_BOOTSTRAP_IMAGE),
    )
    identity, _pod_uid = resolve_run_identity(
        root,
        environment,
        project,
        kubeconfig,
        namespace,
        bootstrap_image,
    )
    standards_revision = _standards_revision(root)
    if identity != RunIdentity(
        commit,
        standards_revision,
        pipeline_id,
        required_env(environment, "CI_RUNNER_ID"),
        identity.runner_digest,
    ):
        raise ValueError("required result execution identity differs")
    selected_api = api if api is not None else project_api(environment)
    reuse_fingerprint = None
    try:
        if (
            allocation is None
            and comparable_toolbox_recipe(environment)
            and TOOLBOX_BUILD_JOB in required_jobs
        ):
            reuse_fingerprint = toolbox_fingerprint(root)
        aggregate = aggregate_pipeline(
            selected_api,
            read_yaml(inventory_path),
            pipeline_id=pipeline_id,
            commit=commit,
            standards_revision=standards_revision,
            expected_runner_digest=identity.runner_digest,
            required_jobs=required_jobs,
            output=output,
            allocation=allocation,
            reuse_fingerprint=reuse_fingerprint,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        output.mkdir(parents=True, exist_ok=True)
        output.joinpath("results.tsv").write_text(
            "job\tjob_id\tnative_status\tsmoke_status\tcandidate_digest\n",
            encoding="utf-8",
        )
        aggregate = AggregateResult(
            status="failed",
            candidate_digest=None,
            job_count=0,
            checks={
                "startup": True,
                "tools": True,
                "entrypoint": False,
                "negative_path": True,
                "readback": False,
                "cleanup": True,
            },
            blocking_reasons=(str(error),),
        )
        _write_reasons(
            output.joinpath(BLOCKING_REASONS_ARTIFACT), aggregate.blocking_reasons
        )
    promotion: PromotionResult | None = None
    live_cleanup: OwnedResourceReadback | None = None
    candidate = aggregate.candidate_digest
    checks = dict(aggregate.checks)
    remaining = list(aggregate.remaining_resources)
    if aggregate.owned_builds or aggregate.owned_pods:
        observer = (
            observe_cleanup
            if observe_cleanup is not None
            else read_owned_resources_absent
        )
        try:
            live_cleanup = observer(
                kubeconfig,
                namespace,
                aggregate.owned_builds,
                aggregate.owned_pods,
                output / "live-cleanup",
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            live_cleanup = OwnedResourceReadback(
                False,
                (),
                ("live cleanup read-back failed",),
            )
        checks["cleanup"] = checks["cleanup"] and live_cleanup.passed
        remaining.extend(live_cleanup.remaining_resources)
        if live_cleanup.errors:
            _write_reasons(output.joinpath("cleanup-errors.txt"), live_cleanup.errors)
    if (
        aggregate.status == SmokeStatus.PASSED
        and checks["cleanup"]
        and isinstance(candidate, str)
    ):
        if allocation is None:
            repository = required_env(
                environment,
                ci_key(project, TOOLBOX_REPOSITORY),
            ).rstrip("/")
            image = repository + "@" + candidate
            try:
                promotion = promote_verified_image(
                    root,
                    environment,
                    image,
                    reuse_fingerprint or toolbox_fingerprint(root),
                    build_config,
                    output / "promotion",
                    checksums=aggregate.toolbox_checksums,
                )
            except PromotionRefused as error:
                # Refused before any promotion write: failed, but nothing partial.
                promotion = PromotionResult(
                    PromotionStatus.FAILED,
                    False,
                    False,
                    False,
                    (_promotion_error(error),),
                )
            except PROMOTION_STEP_ERRORS as error:
                promotion = PromotionResult(
                    PromotionStatus.FAILED,
                    False,
                    False,
                    True,
                    (PROMOTION_UNRESOLVED, _promotion_error(error)),
                )
            if promotion.status != PromotionStatus.PASSED:
                output.mkdir(parents=True, exist_ok=True)
                _write_reasons(
                    output.joinpath(PROMOTION_ERRORS_ARTIFACT),
                    promotion.blocking_reasons,
                )
            checks["readback"] = (
                checks["readback"] and promotion.status == PromotionStatus.PASSED
            )
            if promotion.partial:
                checks["cleanup"] = False
                remaining.append(PARTIAL_PROMOTION)
    else:
        checks["entrypoint"] = False
    smoke = make_smoke_record(
        job=AGGREGATE_JOB,
        smoke_class="status-reflection",
        identity=identity,
        job_id=job_id,
        run_id=run_id,
        candidate_digest=candidate,
        checks=checks,
        warnings=0,
        skipped_required_tests=0,
        remaining_resources=remaining,
        evidence_sanitized=True,
    )
    write_smoke(output.parent / Path(AGGREGATE_SMOKE).relative_to("reports"), smoke)
    status = SmokeStatus(smoke["status"])
    return RequiredResult(status, aggregate, live_cleanup, promotion, smoke)
