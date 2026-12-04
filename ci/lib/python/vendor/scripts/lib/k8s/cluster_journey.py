"""Replay native creation and repeated-caller evidence through shared validators.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final
from urllib.parse import quote

from scripts.lib.deployment_spec import load_schema
from scripts.lib.gitlab_api import GitLabProjectApi, decode_json
from scripts.lib.ipam.models import AllocationOutcome
from scripts.lib.k8s.cluster_observation import validate_target_proofs
from scripts.lib.k8s.cluster_state import StateError
from scripts.lib.k8s.cluster_state.contracts import CREDENTIAL_FIELDS, OWNER
from scripts.lib.ocp.installer_observation import (
    MAX_EVIDENCE_BYTES,
    STABLE_TARGET_FIELDS,
    CollectorEvidence,
    InstallerEvidenceContext,
    _time,
    read_collector_evidence,
)
from scripts.lib.project_config import OperationLimits
from scripts.lib.smoke.smoke_aggregate import (
    AggregateApi,
    AllocationDependency,
    _inspect_smoke,
    _inventory_expectations,
    _SmokeSource,
    _validate_allocation_dependency,
    aggregate_pipeline,
)
from scripts.lib.smoke.smoke_contract import (
    ACCESS_FILE_GATE_IDS,
    ALLOCATION_JOB,
    CALLER_SMOKE_CREATE_PIPELINE,
    CLI_ORIGIN,
    REQUEST_ENV_KEYS,
    REQUEST_ORIGIN,
    SSH_KEY_OPERATIONS,
    TARGET_GATE_IDS,
)
from scripts.lib.toolbox.toolbox_gates import RunIdentity

# Refusal of native_job for a job that is not one passed job of this source.
JOB_NOT_PASSED: Final = "caller journey native job has not passed for this source"
PAIR_ARTIFACT: Final = "reports/cluster-lifecycle/aggregate/caller-pair.json"
RESULT_ARTIFACT: Final = "reports/cluster-lifecycle/result.json"
STATE_ARTIFACT: Final = "reports/cluster-lifecycle/state.json"
PAIR_FIELDS: Final = frozenset(
    (
        "version",
        "status",
        "referencePipelineID",
        "currentPipelineID",
        "sourceSHA",
        "submittedSHA256",
        "inputFingerprint",
        "clusterFQDN",
        "infrastructureID",
        "toolboxDigest",
        "stateProjectID",
        "stateRef",
        "stateCommit",
        "accessSHA256",
        "referenceBranches",
        "currentBranches",
        "storedKubeconfigSHA256",
        "healthGates",
        "referenceAggregate",
        "currentAggregate",
        "remainingResources",
    )
)
POINTER_FIELDS: Final = frozenset(
    ("status", "path", "sha256", "referencePipelineID", "currentPipelineID")
)


def _object(value: object) -> Mapping[str, object]:
    """Require an evidence object without exposing rejected private contents."""
    if not isinstance(value, Mapping):
        raise StateError("caller journey evidence must be an object")
    return value


def _positive(value: object) -> int:
    """Normalize a positive native identifier without accepting booleans."""
    if isinstance(value, bool) or re.fullmatch(r"[1-9][0-9]*", str(value)) is None:
        raise StateError("caller journey native identifier is invalid")
    return int(str(value))


def _digest(value: object, length: int = 64) -> bool:
    """Recognize an exact lowercase source or artifact digest."""
    return (
        isinstance(value, str)
        and re.fullmatch(r"[0-9a-f]{" + str(length) + "}", value) is not None
    )


def validate_pair_document(document: object) -> Mapping[str, object]:
    """Validate the approved exact pair shape and its closed success conditions.

    :param document: Untrusted native pair artifact.
    :returns: Original mapping after strict semantic validation.
    :raises StateError: Any extra, missing, failed or mismatched field is present.
    """
    value = _object(document)
    access = _object(value.get("accessSHA256"))
    if (
        set(value) != PAIR_FIELDS
        or type(value.get("version")) is not int
        or value["version"] != 1
        or value.get("status") != "passed"
        or type(value.get("referencePipelineID")) is not int
        or type(value.get("currentPipelineID")) is not int
        or value["referencePipelineID"] <= 0
        or value["currentPipelineID"] <= value["referencePipelineID"]
        or type(value.get("stateProjectID")) is not int
        or value["stateProjectID"] <= 0
        or not _digest(value.get("sourceSHA"), 40)
        or not _digest(value.get("stateCommit"), 40)
        or any(
            not _digest(value.get(key))
            for key in ("submittedSHA256", "inputFingerprint", "storedKubeconfigSHA256")
        )
        or not isinstance(value.get("toolboxDigest"), str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", value["toolboxDigest"]) is None
        or any(
            not isinstance(value.get(key), str) or not value[key]
            for key in ("clusterFQDN", "infrastructureID", "stateRef")
        )
        or set(access) != set(CREDENTIAL_FIELDS)
        or any(not _digest(digest) for digest in access.values())
        or value["storedKubeconfigSHA256"] != access["kubeconfig"]
        or value.get("referenceBranches") != {"initial": "created", "repeat": "noop"}
        or value.get("currentBranches") != {"initial": "noop", "repeat": "noop"}
        or value.get("healthGates") != list(TARGET_GATE_IDS)
        or value.get("referenceAggregate") != "passed"
        or value.get("currentAggregate") != "passed"
        or value.get("remainingResources") != []
    ):
        raise StateError("caller pair does not satisfy its approved evidence contract")
    return value


def native_job(api, pipeline_id: int, name: str, commit: str, deadline: float):
    """Resolve one successful current job using its native pipeline association."""
    jobs = [
        item
        for item in api.collection(
            f"/pipelines/{pipeline_id}/jobs?include_retried=false", deadline=deadline
        )
        if item.get("name") == name
    ]
    if len(jobs) != 1:
        raise StateError("caller journey native job is missing or duplicated")
    job = jobs[0]
    if (
        job.get("status") != "success"
        or job.get("allow_failure") is not False
        or _object(job.get("pipeline")).get("id") != pipeline_id
        or _object(job.get("commit")).get("id") != commit
    ):
        raise StateError(JOB_NOT_PASSED)
    _positive(job.get("id"))
    return job


def read_artifact(api, job_id: int, path: str, deadline: float) -> Mapping[str, object]:
    """Read one strict JSON artifact from its independently selected native job."""
    return _object(
        decode_json(
            api.raw_get(
                f"/jobs/{job_id}/artifacts/" + quote(path, safe="/"), deadline=deadline
            )
        )
    )


def native_install_result(
    api: GitLabProjectApi,
    *,
    pipeline_id: int,
    cluster: str,
    source_sha: str,
    submitted_sha256: str,
    deadline: float,
) -> tuple[Mapping[str, object], Mapping[str, object]]:
    """Bind the install result to its exact caller, source and native producer."""
    job = native_job(api, pipeline_id, "cluster.install", source_sha, deadline)
    result = read_artifact(api, job["id"], RESULT_ARTIFACT, deadline)
    expected = {
        "status": "passed",
        "action": "create",
        "cluster": cluster,
        "project_id": api.project_id,
        "pipeline_id": pipeline_id,
        "job_id": job["id"],
        "source_sha": source_sha,
        "submitted_sha256": submitted_sha256,
    }
    if any(result.get(key) != value for key, value in expected.items()):
        raise StateError("cluster install result differs from its native caller")
    return job, result


def pipeline_variables(api, pipeline_id: int, deadline: float):
    """Read complete native input tuples, rejecting duplicate or missing types."""
    from scripts.lib.k8s.cluster_admission_route import original_pipeline_variables

    records = original_pipeline_variables(api, pipeline_id, deadline)
    variables = {}
    for item in records:
        key, value, kind = item.get("key"), item.get("value"), item.get("variable_type")
        if (
            not isinstance(key, str)
            or not key
            or key in variables
            or not isinstance(value, str)
            or kind not in ("env_var", "file")
        ):
            raise StateError("caller journey native input tuple is invalid")
        variables[key] = (value, kind)
    return variables


def verify_pair_result(
    api,
    *,
    result,
    reference_pipeline_id,
    pipeline_id,
    job_id,
    source_sha,
    submitted_sha256,
    fqdn,
    deadline,
):
    """Verify the second native job's exact pair artifact and advertised digest.

    :param api: Shared deployment-project transport.
    :param result: Exact native lifecycle result already bound by its caller.
    :param reference_pipeline_id: Explicit first response ID, never inferred history.
    :param pipeline_id: Current CLI response's independently verified pipeline ID.
    :param job_id: Current successful native lifecycle producer.
    :param source_sha: Exact tested checkout commit.
    :param submitted_sha256: Digest of the original unchanged caller bytes.
    :param fqdn: Caller-selected full cluster identity.
    :param deadline: Original monotonic request deadline.
    :returns: Strict validated pairValidation pointer with no private contents.
    """
    reference, current = _positive(reference_pipeline_id), _positive(pipeline_id)
    pointer = _object(_object(result).get("pairValidation"))
    if (
        set(pointer) != POINTER_FIELDS
        or pointer.get("status") != "passed"
        or pointer.get("path") != PAIR_ARTIFACT
        or not _digest(pointer.get("sha256"))
        or type(pointer.get("referencePipelineID")) is not int
        or type(pointer.get("currentPipelineID")) is not int
        or pointer["referencePipelineID"] != reference
        or pointer["currentPipelineID"] != current
    ):
        raise StateError("caller pair pointer differs from the selected native runs")
    raw = api.raw_get(
        f"/jobs/{_positive(job_id)}/artifacts/{PAIR_ARTIFACT}", deadline=deadline
    )
    if hashlib.sha256(raw).hexdigest() != pointer["sha256"]:
        raise StateError("caller pair native artifact digest differs")
    pair = validate_pair_document(decode_json(raw))
    expected = {
        "referencePipelineID": reference,
        "currentPipelineID": current,
        "sourceSHA": source_sha,
        "submittedSHA256": submitted_sha256,
        "clusterFQDN": fqdn,
    }
    access = _object(result.get("credentials"))
    expected.update(
        stateProjectID=access.get("state_project_id"),
        stateRef=access.get("state_ref"),
        stateCommit=access.get("state_commit"),
        accessSHA256={
            name: _object(_object(access.get("files")).get(name)).get("sha256")
            for name in CREDENTIAL_FIELDS
        },
        toolboxDigest=_object(result.get("aggregate")).get("candidate_digest"),
    )
    if any(pair[key] != value for key, value in expected.items()):
        raise StateError(
            "caller pair artifact differs from its verified lifecycle result"
        )
    return dict(pointer)


def _pipeline(api, pipeline_id, source, deadline, *, terminal):
    """Read actual API-origin pipeline identity without a current-job cycle."""
    from scripts.lib.k8s.cluster_admission_route import verified_admission_source

    pipeline = _object(
        api.request("GET", f"/pipelines/{pipeline_id}", deadline=deadline).data
    )
    admitted = verified_admission_source(api, pipeline, deadline)
    native_origin = pipeline if admitted is None else admitted[1]
    if (
        pipeline.get("id") != pipeline_id
        or pipeline.get("project_id") != api.project_id
        or pipeline.get("sha") != source
        or native_origin.get("source") != "api"
        or (admitted is not None and admitted[0]["disposition"] != OWNER)
        or (terminal and pipeline.get("status") != "success")
        or (not terminal and pipeline.get("status") not in ("running", "success"))
    ):
        raise StateError("caller journey pipeline source or native state differs")
    return pipeline


def _request_pair(api, first, current, source, submitted_sha256, deadline):
    """Bind both runs to identical original File bytes and explicit CLI origins."""
    original = pipeline_variables(api, first, deadline)
    repeated = pipeline_variables(api, current, deadline)
    selector = repeated.pop(CALLER_SMOKE_CREATE_PIPELINE, None)
    if (
        selector != (str(first), "env_var")
        or CALLER_SMOKE_CREATE_PIPELINE in original
        or original != repeated
    ):
        raise StateError(
            "caller pair did not transport the same original request twice"
        )
    expected = {
        "CLUSTER_ACTION": ("create", "env_var"),
        REQUEST_ENV_KEYS[1]: (submitted_sha256, "env_var"),
        REQUEST_ENV_KEYS[2]: (source, "env_var"),
        REQUEST_ORIGIN: (CLI_ORIGIN, "env_var"),
    }
    file_value = original.get(REQUEST_ENV_KEYS[0])
    if (
        set(original) != {*expected, REQUEST_ENV_KEYS[0]}
        or any(original.get(key) != value for key, value in expected.items())
        or file_value is None
        or file_value[1] != "file"
    ):
        raise StateError("caller pair native request or CLI origin differs")
    raw = base64.b64decode(file_value[0], validate=True)
    if hashlib.sha256(raw).hexdigest() != submitted_sha256:
        raise StateError("caller pair original request digest differs")


def _allocation_pair(
    api: AggregateApi,
    first: int,
    current: int,
    identity: RunIdentity,
    expected_runner_digest: str,
    allocation_factory: Callable[[int], AllocationDependency | None],
    fqdn: str,
    deadline: float,
) -> None:
    """Require the repeated caller to reuse live NetBox ownership without writes."""
    receipts = []
    for pipeline in (first, current):
        job = native_job(api, pipeline, ALLOCATION_JOB, identity.commit, deadline)
        dependency = allocation_factory(pipeline)
        if dependency is None:
            raise StateError("caller pair allocation dependency is missing")
        try:
            receipt = _validate_allocation_dependency(
                api,
                _SmokeSource(
                    str(pipeline),
                    identity.commit,
                    identity.standards_revision,
                    expected_runner_digest,
                ),
                job["id"],
                dependency,
            )
        except (OSError, RuntimeError, TypeError, ValueError, KeyError) as error:
            raise StateError(
                "caller pair allocation native identity or ownership differs"
            ) from error
        receipts.append(receipt)
    reference, repeated = receipts
    stable = ("clusterFqdn", "block", "slot", "api", "ingress")
    if (
        reference.get("clusterFqdn") != fqdn
        or repeated.get("clusterFqdn") != fqdn
        or any(reference.get(key) != repeated.get(key) for key in stable)
        or repeated.get("outcome") != AllocationOutcome.NO_OP.value
        or repeated.get("writes") != 0
    ):
        raise StateError(
            "caller repeat did not preserve its zero-write NetBox allocation"
        )


def _fresh_state(
    api: GitLabProjectApi,
    root: Path,
    result: Mapping[str, object],
    evidence: CollectorEvidence,
    resolved: Mapping[str, object],
    deadline: float,
) -> tuple[Mapping[str, object], Mapping[str, object]]:
    """Revalidate fresh health using the original stored-kubeconfig publication."""
    job = native_job(
        api,
        result["pipeline_id"],
        "cluster.state.readback",
        result["source_sha"],
        deadline,
    )
    state = read_artifact(api, job["id"], STATE_ARTIFACT, deadline)
    expected = {
        key: result[key]
        for key in (
            "cluster",
            "source_sha",
            "pipeline_id",
            "submitted_sha256",
            "credentials",
        )
    }
    expected.update(
        status="passed",
        job_id=job["id"],
        healthGates=list(TARGET_GATE_IDS),
        accessFileGates=list(ACCESS_FILE_GATE_IDS),
    )
    if any(state.get(key) != value for key, value in expected.items()):
        raise StateError(
            "caller fresh health differs from the native lifecycle identity"
        )
    files = _object(_object(result["credentials"]).get("files"))
    if state.get("storedKubeconfigSHA256") != _object(files.get("kubeconfig")).get(
        "sha256"
    ):
        raise StateError("caller health used a different stored kubeconfig")
    proofs = _object(state.get("targetProofs"))
    health = validate_target_proofs(
        proofs,
        resolved_input=resolved,
        retained_identity=evidence.repeat[0]["originalIdentity"],
        spec_schema=load_schema(root / "spec.schema"),
        receipt_schema=load_schema(root / "inventory/ci/cluster-created.schema.json"),
        run_id=str(result["pipeline_id"]),
    )
    first_observation = proofs["proofs"][0]["observedAt"]
    if (
        not _time(job.get("started_at"))
        <= _time(first_observation)
        <= _time(proofs["observedAt"])
        <= _time(job.get("finished_at"))
    ):
        raise StateError("caller stored-kubeconfig health is outside its native job")
    return state, health


def _dns_pair(reference, current):
    """Require native DNS observations to prove zero writes on the second call."""
    first, second = _object(reference), _object(current)
    if first.get("status") != "passed" or second.get("status") != "passed":
        raise StateError("caller pair lacks accepted native DNS read-back")
    prior, repeated = first.get("operations"), second.get("operations")
    if (
        not isinstance(prior, list)
        or not prior
        or not isinstance(repeated, list)
        or len(prior) != len(repeated)
    ):
        raise StateError("caller pair native DNS record set differs")
    for initial, repeat in zip(prior, repeated, strict=True):
        before = _object(_object(initial["records"])["dns-operation"])
        after = _object(_object(repeat["records"])["dns-operation"])
        if (
            any(
                before.get(key) != after.get(key)
                for key in ("operation", "host", "target_ip", "ttl")
            )
            or after.get("operation") != "upsert-a"
            or type(after.get("put_attempts")) is not int
            or after["put_attempts"] != 0
            or not isinstance(after.get("before"), list)
            or len(after["before"]) != 1
            or after["before"] != after.get("after")
            or before.get("after") != after["after"]
            or any(
                _object(record).get("type") != "A"
                or _object(record).get("data") != after.get("target_ip")
                or _object(record).get("ttl") != after.get("ttl")
                for record in after["after"]
            )
        ):
            raise StateError(
                "repeated native DNS operation did not prove unchanged records"
            )


def verify_caller_pair(
    *,
    api: GitLabProjectApi,
    root: Path,
    inventory: Mapping[str, object],
    current_result: Mapping[str, object],
    current_state: Mapping[str, object],
    identity: RunIdentity,
    required_jobs: Sequence[str],
    expected_runner_digest: str,
    output: Path,
    resolved: Mapping[str, object],
    allocation_factory: Callable[[int], AllocationDependency | None],
    reference_pipeline_id: int | str,
    deadline: float,
    dns_factory: Callable[[int, object], Mapping[str, object]],
    limits: OperationLimits,
    current_installer_evidence: CollectorEvidence | None = None,
) -> dict[str, object]:
    """Accept two public CLI journeys inside the existing second lifecycle gate.

    The first pipeline must be terminal. The current pipeline and its executing
    aggregate may still run; only their prerequisites must already have passed.
    All operation/health interpretation delegates to the existing validators.

    :param current_installer_evidence: Already verified current native installer,
        when supplied by the lifecycle aggregate in the same invocation.
    :returns: Digest-bound pointer to the exact approved pair artifact.
    :raises StateError: Native evidence, stable identities, no-op or cleanup fails.
    """
    first = _positive(reference_pipeline_id)
    current = _positive(current_result["pipeline_id"])
    if (
        first >= current
        or str(current) != identity.pipeline_id
        or current_result["source_sha"] != identity.commit
    ):
        raise StateError(
            "caller pair selected source or native pipeline identity differs"
        )
    native_first = _pipeline(api, first, identity.commit, deadline, terminal=True)
    native_current = _pipeline(api, current, identity.commit, deadline, terminal=False)
    if native_first.get("ref") != native_current.get("ref") or _time(
        native_first.get("finished_at")
    ) > _time(native_current.get("created_at")):
        raise StateError("caller pair was not sequential on the same selected ref")
    _request_pair(
        api,
        first,
        current,
        identity.commit,
        current_result["submitted_sha256"],
        deadline,
    )
    _allocation_pair(
        api,
        first,
        current,
        identity,
        expected_runner_digest,
        allocation_factory,
        current_result["cluster"],
        deadline,
    )
    first_job = native_job(api, first, "cluster.lifecycle", identity.commit, deadline)
    first_result = read_artifact(api, first_job["id"], RESULT_ARTIFACT, deadline)
    stable_result = (
        "status",
        "action",
        "cluster",
        "project_id",
        "source_sha",
        "submitted_sha256",
        "credentials",
    )
    if (
        any(first_result.get(key) != current_result.get(key) for key in stable_result)
        or first_result.get("status") != "passed"
        or first_result.get("action") != "create"
        or first_result.get("pipeline_id") != first
        or first_result.get("job_id") != first_job["id"]
        or first_result.get("project_id") != api.project_id
        or first_result.get("pairValidation") is not None
    ):
        raise StateError("caller pair original lifecycle results differ")
    expectation = _inventory_expectations(inventory, ("cluster.lifecycle",))[
        "cluster.lifecycle"
    ]
    inspection = _inspect_smoke(
        api,
        _SmokeSource(
            str(first),
            identity.commit,
            identity.standards_revision,
            expected_runner_digest,
        ),
        "cluster.lifecycle",
        first_job["id"],
        expectation,
        None,
    )
    if (
        not inspection.accepted
        or not inspection.identity_matches
        or inspection.record.get("candidate_digest") != identity.runner_digest
    ):
        raise StateError("first lifecycle final native smoke was not accepted")
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    aggregate = aggregate_pipeline(
        api,
        inventory,
        pipeline_id=str(first),
        commit=identity.commit,
        standards_revision=identity.standards_revision,
        expected_runner_digest=expected_runner_digest,
        required_jobs=required_jobs,
        output=output / "reference",
        allocation=allocation_factory(first),
        installer=InstallerEvidenceContext(root, resolved, limits),
    )
    if (
        aggregate.status != "passed"
        or aggregate.candidate_digest != identity.runner_digest
        or aggregate.remaining_resources
        or aggregate.installer_evidence is None
    ):
        raise StateError("first lifecycle required native evidence was not accepted")
    for result in (first_result, current_result):
        accepted = _object(result.get("aggregate"))
        if (
            accepted.get("status") != "passed"
            or accepted.get("required_jobs") != list(required_jobs)
            or accepted.get("candidate_digest") != identity.runner_digest
            or accepted.get("accepted_jobs") != aggregate.job_count
        ):
            raise StateError(
                "caller lifecycle aggregate differs from required native evidence"
            )
    baseline, first_state, first_operation = None, None, None
    for result, evidence, expected_branch in (
        (first_result, aggregate.installer_evidence, "created"),
        (current_result, current_installer_evidence, "noop"),
    ):
        pipeline = result["pipeline_id"]
        job, install = native_install_result(
            api,
            pipeline_id=pipeline,
            cluster=result["cluster"],
            source_sha=identity.commit,
            submitted_sha256=result["submitted_sha256"],
            deadline=deadline,
        )
        operations_count = _object(install.get(SSH_KEY_OPERATIONS))
        expected_count = int(pipeline == first)
        if (
            install.get("credentials") != result["credentials"]
            or set(operations_count) != {"generationCalls", "repositoryWrites"}
            or any(
                type(value) is not int or value != expected_count
                for value in operations_count.values()
            )
        ):
            raise StateError("caller journey SSH generation or write evidence differs")
        if evidence is None:
            evidence = read_collector_evidence(
                lambda path, job_id=job["id"]: api.raw_get(
                    f"/jobs/{job_id}/artifacts/" + quote(path, safe="/"),
                    deadline=deadline,
                    response_limit=MAX_EVIDENCE_BYTES,
                ),
                InstallerEvidenceContext(root, resolved, limits),
                job,
                pipeline_id=str(pipeline),
                source=identity.commit,
            )
        if not evidence.matches_producer(
            job, pipeline_id=str(pipeline), source=identity.commit
        ):
            raise StateError("caller installer evidence producer differs")
        operation, initial_health, _ = evidence.initial
        repeat_operation, repeat_health, _ = evidence.repeat
        if (
            operation["branch"] != expected_branch
            or repeat_operation["branch"] != "noop"
            or operation["binding"]["clusterFQDN"] != result["cluster"]
        ):
            raise StateError("caller installer evidence branch or cluster differs")
        state, health = _fresh_state(api, root, result, evidence, resolved, deadline)
        if pipeline == current and state != current_state:
            raise StateError(
                "current stored-kubeconfig evidence differs from native artifact"
            )
        for observed in (initial_health, repeat_health, health):
            selected = {key: observed[key] for key in STABLE_TARGET_FIELDS}
            if baseline is None:
                baseline = selected
            elif baseline != selected:
                raise StateError(
                    "caller repeat replaced or duplicated cluster resources"
                )
        if first_state is None:
            first_state, first_operation = state, operation
        elif (
            state["storedKubeconfigSHA256"] != first_state["storedKubeconfigSHA256"]
            or operation["originalIdentity"] != first_operation["originalIdentity"]
            or operation["workspace"] != first_operation["workspace"]
        ):
            raise StateError(
                "caller repeat changed original access, installer or volume identity"
            )
    _dns_pair(
        dns_factory(first, first_result["dns_provider"]),
        dns_factory(current, current_result["dns_provider"]),
    )
    if time.monotonic() >= deadline:
        raise StateError("caller pair verification exceeded its original deadline")
    access = _object(current_result["credentials"])
    document = {
        "version": 1,
        "status": "passed",
        "referencePipelineID": first,
        "currentPipelineID": current,
        "sourceSHA": identity.commit,
        "submittedSHA256": current_result["submitted_sha256"],
        "inputFingerprint": baseline["inputFingerprint"],
        "clusterFQDN": baseline["clusterFQDN"],
        "infrastructureID": baseline["infrastructureID"],
        "toolboxDigest": identity.runner_digest,
        "stateProjectID": access["state_project_id"],
        "stateRef": access["state_ref"],
        "stateCommit": access["state_commit"],
        "accessSHA256": {
            name: access["files"][name]["sha256"] for name in CREDENTIAL_FIELDS
        },
        "referenceBranches": {"initial": "created", "repeat": "noop"},
        "currentBranches": {"initial": "noop", "repeat": "noop"},
        "storedKubeconfigSHA256": current_state["storedKubeconfigSHA256"],
        "healthGates": list(TARGET_GATE_IDS),
        "referenceAggregate": "passed",
        "currentAggregate": "passed",
        "remainingResources": [],
    }
    validate_pair_document(document)
    raw = (json.dumps(document, sort_keys=True) + "\n").encode()
    (output / "caller-pair.json").write_bytes(raw)
    return {
        "status": "passed",
        "path": PAIR_ARTIFACT,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "referencePipelineID": first,
        "currentPipelineID": current,
    }
