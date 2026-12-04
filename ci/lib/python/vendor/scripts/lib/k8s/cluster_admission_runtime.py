"""Run ingress admission and close the owning request after native execution.

Author Mustafa Bayramov
mbayramo@cisco.com
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Final

from scripts.lib.deployment_spec import InputMode, load_schema, validate_input
from scripts.lib.dns.dns_pipeline import PipelineStatus, _identifier, _object
from scripts.lib.gitlab_api import (
    GitLabProjectApi,
    decode_json,
    verified_native_pipeline,
    verify_native_job,
)
from scripts.lib.k8s.cluster_dispatch import (
    DispatchReceipt,
    DispatchTarget,
    RequestBinding,
    RequestDocument,
    admission_execution,
    decode_request,
)
from scripts.lib.k8s.cluster_journey import read_artifact
from scripts.lib.k8s.cluster_state.contracts import (
    NOOP,
    OWNER,
    ClaimField,
    StateConflict,
    StateError,
    claim_path,
    stored_claim,
)
from scripts.lib.project_config import (
    ci_key,
    project_name,
    required_env,
    required_positive_integer,
)
from scripts.lib.smoke.smoke_contract import (
    CLEANUP_RESULT,
    LIFECYCLE_JOB,
    LIFECYCLE_RESULT,
    REQUEST_ENV_KEYS,
    Action,
)
from scripts.lib.toolbox.toolbox_promotion import project_api

from .cluster_admission import AdmissionRepository, admit_request, release_request
from .cluster_admission_evidence import (
    AdmissionStateEvidence,
    file_handle,
    publish_admission_smoke,
)
from .cluster_admission_route import (
    ADMISSION_PARENT,
    EXECUTION_JOB,
    verified_admission_source,
    write_admission_child,
)
from .cluster_admission_route import admission_repository as _repository

if TYPE_CHECKING:
    from .cluster_cleanup import SupervisorInput, SupervisorReceipt
ADMISSION_RESULT: Final = "result.json"
RECEIPT_FILE: Final = "receipt.json"


def _deadline(root: Path, environment: Mapping[str, str]) -> float:
    """Use the existing bounded lifecycle API allocation for ingress requests."""
    return time.monotonic() + required_positive_integer(
        environment, ci_key(project_name(root), "LIFECYCLE_API_TIMEOUT_SECONDS")
    )


def _request(root: Path, environment: Mapping[str, str]) -> tuple[RequestDocument, str]:
    """Decode and validate caller bytes without touching a provider or job API."""
    request = decode_request(
        environment, binding=RequestBinding("CLUSTER_ACTION", *REQUEST_ENV_KEYS)
    )
    submitted = decode_json(request.submitted_document)
    validate_input(submitted, load_schema(root / "spec.schema"), mode=InputMode.CALLER)
    cluster = submitted["cluster"]
    return request, cluster["name"] + "." + cluster["baseDomain"]


def _write(path: Path, document: Mapping[str, object]) -> None:
    """Write one bounded receipt without publishing private caller inputs."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(
        json.dumps(document, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


def _pipeline(
    api: GitLabProjectApi,
    pipeline_id: int,
    environment: Mapping[str, str],
    deadline: float,
) -> Mapping[str, object]:
    """Read a native pipeline tied to this checkout and project."""
    sha = required_env(environment, "CI_COMMIT_SHA")
    ref = required_env(environment, "CI_COMMIT_REF_NAME")
    try:
        native = verified_native_pipeline(api, pipeline_id, sha=sha, deadline=deadline)
        if native.get("ref") != ref:
            raise ValueError("native pipeline ref differs")
    except ValueError:
        raise StateError("ingress execution differs from its native pipeline") from None
    return native


def _cleanup_admission(
    root: Path,
    environment: Mapping[str, str],
    api: GitLabProjectApi,
    repository: AdmissionRepository,
    request: RequestDocument,
    cluster: str,
    deadline: float,
) -> dict[str, object] | None:
    """Bind an internal delete to the exact stopped owner and its cleanup arm."""
    from scripts.lib.smoke.smoke_contract import CLEANUP_ARM_JOB

    from .cluster_cleanup import (
        ACTIVE_STATES,
        ARM_RECEIPT_FILE,
        MUTATING_PRODUCERS,
        PARENT_PIPELINE_SUFFIX,
        PARENT_SOURCE_SUFFIX,
        RESUME_PIPELINE_SUFFIX,
        SUPERVISOR_UID_SUFFIX,
        _native_job_artifact,
        _native_request,
    )

    project = project_name(root)
    parent_key = ci_key(project, PARENT_PIPELINE_SUFFIX)
    if request.action != Action.DELETE or not environment.get(parent_key):
        return None
    stored = repository.read_file(claim_path(cluster))
    if stored is None:
        return None
    owner = stored_claim(stored[0])
    current_id = required_positive_integer(environment, "CI_PIPELINE_ID")
    current = _pipeline(api, current_id, environment, deadline)
    actual, variables = _native_request(api, current, project, deadline)
    if actual != request:
        raise StateError("internal cleanup differs from its native request")
    original_id = _identifier(int(variables[parent_key]))
    original = _object(
        api.request("GET", f"/pipelines/{original_id}", deadline=deadline).data
    )
    lineage = verified_admission_source(api, original, deadline)
    ingress_id = original_id if lineage is None else lineage[1]["id"]
    original_request, _ = _native_request(api, original, project, deadline)
    if (
        owner[ClaimField.PIPELINE_ID] != ingress_id
        or owner[ClaimField.CLUSTER] != cluster
        or owner[ClaimField.SOURCE_SHA] != original.get("sha")
        or original_request is None
        or original_request.submitted_sha256 != request.submitted_sha256
        or owner[ClaimField.SUBMITTED_SHA256] != request.submitted_sha256
    ):
        raise StateError("internal cleanup does not own the admitted request")
    original_jobs = api.collection(
        f"/pipelines/{original_id}/jobs?include_retried=false", deadline=deadline
    )
    producers = [job for job in original_jobs if job.get("name") in MUTATING_PRODUCERS]
    if not any(job.get("status") in ("failed", "canceled") for job in producers) or any(
        job.get("status") in ACTIVE_STATES for job in producers
    ):
        raise StateError("internal cleanup original producers are not stopped")
    resume = variables.get(ci_key(project, RESUME_PIPELINE_SUFFIX))
    target_id = (
        original_id
        if resume is None
        else _stopped_failed_delete(
            api, project, request, variables, current_id, resume, deadline
        )
    )
    _job, arm = _native_job_artifact(
        api,
        original_jobs,
        CLEANUP_ARM_JOB,
        ARM_RECEIPT_FILE,
        deadline,
        statuses=(PipelineStatus.SUCCESS,),
    )
    if any(
        arm.get(key) != value
        for key, value in {
            "status": "passed",
            "cluster": cluster,
            "pipeline_id": original_id,
            "source_sha": variables[ci_key(project, PARENT_SOURCE_SUFFIX)],
            "submitted_sha256": request.submitted_sha256,
            "job_uid": variables[ci_key(project, SUPERVISOR_UID_SUFFIX)],
        }.items()
    ):
        raise StateError("internal cleanup lacks its original supervisor authority")
    return {
        "cluster": cluster,
        "action": request.action,
        "pipeline_id": current_id,
        "job_id": required_positive_integer(environment, "CI_JOB_ID"),
        "source_sha": request.source_sha,
        "submitted_sha256": request.submitted_sha256,
        "disposition": OWNER,
        "owner_pipeline_id": owner[ClaimField.PIPELINE_ID],
        "owner_request": owner,
        "claim_commit": stored[1],
        "cleanup_for_pipeline_id": target_id,
    }


def _stopped_failed_delete(
    api: GitLabProjectApi,
    project: str,
    request: RequestDocument,
    variables: Mapping[str, str],
    pipeline_id: int,
    resume: str,
    deadline: float,
) -> int:
    """Bind a recovery delete to the stopped failed delete of the same original.

    :param api: Deployment project API owner.
    :param project: Project name that selects the cleanup variables.
    :param request: Current recovery delete request.
    :param variables: Current pipeline's selected cleanup variables.
    :param pipeline_id: Current recovery pipeline.
    :param resume: Failed delete pipeline ID named by the recovery request.
    :param deadline: Existing admission deadline.
    :returns: The verified failed delete pipeline ID.
    :raises StateError: The failed delete identity differs, it was a no-op, a
        delete producer is still active, or it names another original create.
    """
    from .cluster_cleanup import (
        ACTIVE_STATES,
        DELETE_PRODUCERS,
        _original_authority_keys,
        _positive_pipeline_id,
        failed_delete_authority,
    )

    target_id = _positive_pipeline_id(resume)
    _ref, _source, authority = failed_delete_authority(
        api, project, request, pipeline_id, target_id, deadline
    )
    target = _object(
        api.request("GET", f"/pipelines/{target_id}", deadline=deadline).data
    )
    lineage = verified_admission_source(api, target, deadline)
    jobs = api.collection(
        f"/pipelines/{target_id}/jobs?include_retried=false", deadline=deadline
    )
    if (
        authority
        != tuple(variables.get(key, "") for key in _original_authority_keys(project))
        or (lineage is not None and lineage[0]["disposition"] != OWNER)
        or any(
            job.get("name") in DELETE_PRODUCERS and job.get("status") in ACTIVE_STATES
            for job in jobs
        )
    ):
        raise StateError("internal cleanup failed delete authority differs")
    return target_id


def receive(root: Path, environment: Mapping[str, str], output: Path) -> None:
    """Claim the request before provider jobs and compile its selected graph.

    :param root: Exact checkout containing the caller schema and CI configuration.
    :param environment: Protected receiver's native identity and request inputs.
    :param output: Artifact directory for the admission receipt and child graph.
    :returns: None after writing the owner's execution graph or the duplicate job.
    :raises StateError: The receiver, claim or supervised cleanup lacks authority.
    """
    if environment.get("CI_COMMIT_REF_PROTECTED") != "true":
        raise StateError("cluster requests require a protected source")
    request, cluster = _request(root, environment)
    deadline = _deadline(root, environment)
    before = file_handle(output / RECEIPT_FILE)
    evidence = AdmissionStateEvidence(_repository(root, environment, deadline))
    repository = evidence
    api = project_api(environment)
    receipt = _cleanup_admission(
        root, environment, api, repository, request, cluster, deadline
    )
    if receipt is None:
        receipt = admit_request(
            repository,
            cluster=cluster,
            action=request.action,
            pipeline_id=required_positive_integer(environment, "CI_PIPELINE_ID"),
            job_id=required_positive_integer(environment, "CI_JOB_ID"),
            source_sha=request.source_sha,
            submitted_sha256=request.submitted_sha256,
        )
    _write(output / RECEIPT_FILE, receipt)
    write_admission_child(
        root, output, environment, admitted=receipt["disposition"] == OWNER
    )
    publish_admission_smoke(
        root,
        environment,
        output,
        output / RECEIPT_FILE,
        receipt,
        before=before,
        state=evidence,
    )


def verify_noop(root: Path, environment: Mapping[str, str], output: Path) -> None:
    """Verify the duplicate decision delivered by the native parent job.

    :param root: Exact child checkout supplied by the CI adapter.
    :param environment: Child identity and expected original request digest.
    :param output: Directory containing the inherited receipt and resulting evidence.
    :returns: None after recording the matching parent's duplicate decision.
    :raises StateError: The local receipt cannot establish that decision.
    """
    before = file_handle(output / RECEIPT_FILE)
    parent_id = required_positive_integer(environment, ADMISSION_PARENT)
    receipt = _local_noop(environment, output, parent_id)
    if receipt is None:
        raise StateError("no-op worker lacks its native admission decision")
    public = {"status": "passed", **receipt}
    _write(output / ADMISSION_RESULT, public)
    publish_admission_smoke(
        root,
        environment,
        output,
        output / ADMISSION_RESULT,
        public,
        before=before,
    )


def _local_noop(
    environment: Mapping[str, str], output: Path, parent_id: int
) -> Mapping[str, object] | None:
    """Validate the decision delivered by the same parent's declared artifact need."""

    path = output / RECEIPT_FILE
    if not path.is_file():
        return None
    receipt = _object(decode_json(path.read_bytes()))
    if receipt.get("disposition") != NOOP:
        return None
    owner = stored_claim(json.dumps(receipt["owner_request"], sort_keys=True).encode())
    if (
        receipt.get("pipeline_id") != parent_id
        or receipt.get("source_sha") != required_env(environment, "CI_COMMIT_SHA")
        or receipt.get("submitted_sha256")
        != required_env(environment, REQUEST_ENV_KEYS[1])
        or receipt.get("action") != required_env(environment, "CLUSTER_ACTION")
        or receipt.get("owner_pipeline_id") != owner[ClaimField.PIPELINE_ID]
        or receipt.get("owner_pipeline_id") == parent_id
        or receipt.get("cluster") != owner[ClaimField.CLUSTER]
    ):
        raise StateError("no-op decision differs from its receiving pipeline")
    return receipt


def _owned_result(
    api: GitLabProjectApi,
    worker: DispatchReceipt,
    request: RequestDocument,
    cluster: str,
    deadline: float,
) -> tuple[Mapping[str, object] | None, tuple[Mapping[str, object], ...]]:
    """Read a genuine successful worker lifecycle result and its native producer."""
    pipeline = _object(
        api.request("GET", f"/pipelines/{worker.pipeline_id}", deadline=deadline).data
    )
    if (
        pipeline.get("id") != worker.pipeline_id
        or pipeline.get("project_id") != api.project_id
        or pipeline.get("sha") != worker.source_sha
        or pipeline.get("ref") != worker.source_ref
    ):
        raise StateError("worker pipeline identity differs from native admission")
    jobs = api.collection(
        f"/pipelines/{worker.pipeline_id}/jobs?include_retried=false", deadline=deadline
    )
    if pipeline.get("status") != PipelineStatus.SUCCESS:
        return None, jobs
    selected = [job for job in jobs if job.get("name") == LIFECYCLE_JOB]
    if len(selected) != 1 or selected[0].get("status") != "success":
        return None, jobs
    job = selected[0]
    verify_native_job(
        api,
        job["id"],
        LIFECYCLE_JOB,
        pipeline,
        status=PipelineStatus.SUCCESS,
        deadline=deadline,
    )
    result = read_artifact(api, job["id"], LIFECYCLE_RESULT, deadline)
    expected = {
        "status": "passed",
        "action": request.action,
        "cluster": cluster,
        "project_id": api.project_id,
        "pipeline_id": worker.pipeline_id,
        "job_id": job["id"],
        "source_sha": request.source_sha,
        "submitted_sha256": request.submitted_sha256,
    }
    if any(result.get(key) != value for key, value in expected.items()):
        raise StateError("worker lifecycle result differs from its admitted request")
    return result, jobs


def _failed_create_cleaned(
    api: GitLabProjectApi,
    worker: DispatchReceipt,
    request: RequestDocument,
    cluster: str,
    jobs: tuple[Mapping[str, object], ...],
    deadline: float,
) -> dict[str, object] | None:
    """Recognize native no-allocation or independently completed failure cleanup."""
    pipeline = _object(
        api.request("GET", f"/pipelines/{worker.pipeline_id}", deadline=deadline).data
    )
    if pipeline.get("status") not in (PipelineStatus.FAILED, PipelineStatus.CANCELED):
        return None
    allocation = [job for job in jobs if job.get("name") == "vip.allocate"]
    if len(allocation) == 1 and (
        allocation[0].get("status") == "skipped"
        or (
            allocation[0].get("status") == "canceled"
            and allocation[0].get("started_at") is None
        )
    ):
        return {"outcome": "allocation-never-started"}
    selected = [job for job in jobs if job.get("name") == "cluster.cleanup"]
    if len(selected) != 1 or selected[0].get("status") != "success":
        return None
    verify_native_job(
        api,
        selected[0]["id"],
        "cluster.cleanup",
        pipeline,
        status=PipelineStatus.SUCCESS,
        deadline=deadline,
    )
    receipt = read_artifact(api, selected[0]["id"], CLEANUP_RESULT, deadline)
    observation = _object(receipt.get("supervisor"))
    if any(
        observation.get(key) != value
        for key, value in {
            "status": "passed",
            "outcome": "cleaned",
            "cluster": cluster,
            "original_pipeline_id": worker.pipeline_id,
            "source_sha": request.source_sha,
            "submitted_sha256": request.submitted_sha256,
            "remaining_resources": [],
        }.items()
    ):
        return None
    cleanup_id = _identifier(observation.get("cleanup_pipeline_id"))
    cleanup = _object(
        api.request("GET", f"/pipelines/{cleanup_id}", deadline=deadline).data
    )
    if (
        cleanup.get("status") != "success"
        or cleanup.get("project_id") != api.project_id
        or cleanup.get("sha") != observation.get("cleanup_source_sha")
    ):
        raise StateError("failed create cleanup has no successful native deletion")
    return {"outcome": "cleaned", "pipeline_id": cleanup_id}


def _unstarted_parent(
    api: GitLabProjectApi,
    repository: AdmissionRepository,
    pipeline_id: int,
    request: RequestDocument,
    cluster: str,
    deadline: float,
) -> bool:
    """Release only this caller when GitLab confirms no worker was dispatched."""

    bridges = [
        item
        for item in api.collection(
            f"/pipelines/{pipeline_id}/bridges", deadline=deadline
        )
        if item.get("name") == EXECUTION_JOB and item.get("retried") is not True
    ]
    if (
        len(bridges) != 1
        or bridges[0].get("status") not in ("failed", "canceled", "skipped")
        or "downstream_pipeline" not in bridges[0]
        or bridges[0]["downstream_pipeline"] is not None
    ):
        return False
    observed = repository.read_file(claim_path(cluster))
    if observed is not None:
        owner = stored_claim(observed[0])
        expected = {
            ClaimField.CLUSTER: cluster,
            ClaimField.ACTION: request.action,
            ClaimField.PIPELINE_ID: pipeline_id,
            ClaimField.SOURCE_SHA: request.source_sha,
            ClaimField.SUBMITTED_SHA256: request.submitted_sha256,
        }
        if all(owner[key] == value for key, value in expected.items()):
            release_request(
                repository,
                {
                    **owner,
                    "disposition": OWNER,
                    "owner_pipeline_id": pipeline_id,
                    "claim_commit": observed[1],
                },
            )
    return True


def finalize(root: Path, environment: Mapping[str, str], output: Path) -> None:
    """Publish the parent result after checking the admitted worker or duplicate.

    :param root: Exact checkout where the public lifecycle result is written.
    :param environment: Native parent job identity and original request inputs.
    :param output: Directory for the admission receipt and final result.
    :returns: None for a verified success or an acknowledged duplicate.
    :raises StateError: The worker failed, the native evidence differs, or the
        owner's conditional release cannot be verified.
    """
    from .cluster_cleanup import (
        RESUME_PIPELINE_INPUT,
        CleanupOutcome,
        collected_supervisor_outcome,
        resume_pipeline_id,
    )

    before = file_handle(output / RECEIPT_FILE)
    request, cluster = _request(root, environment)
    pipeline_id = required_positive_integer(environment, "CI_PIPELINE_ID")
    job_id = required_positive_integer(environment, "CI_JOB_ID")
    noop = _local_noop(environment, output, pipeline_id)
    if noop is not None:
        public = {
            "status": "passed",
            "disposition": NOOP,
            "action": request.action,
            "cluster": cluster,
            "project_id": required_positive_integer(environment, "CI_PROJECT_ID"),
            "pipeline_id": pipeline_id,
            "job_id": job_id,
            "source_sha": request.source_sha,
            "submitted_sha256": request.submitted_sha256,
        }
        _write(output / ADMISSION_RESULT, public)
        _write(root / LIFECYCLE_RESULT, public)
        publish_admission_smoke(
            root,
            environment,
            output,
            root / LIFECYCLE_RESULT,
            public,
            before=before,
        )
        return
    deadline = _deadline(root, environment)
    api = project_api(environment)
    parent = _pipeline(api, pipeline_id, environment, deadline)
    verify_native_job(
        api, job_id, LIFECYCLE_JOB, parent, status="running", deadline=deadline
    )
    public = {
        "status": "passed",
        "action": request.action,
        "cluster": cluster,
        "project_id": api.project_id,
        "pipeline_id": pipeline_id,
        "job_id": job_id,
        "source_sha": request.source_sha,
        "submitted_sha256": request.submitted_sha256,
    }
    evidence = AdmissionStateEvidence(_repository(root, environment, deadline))
    if _unstarted_parent(
        api,
        evidence,
        pipeline_id,
        request,
        cluster,
        deadline,
    ):
        public.update(status="failed", reason="execution-worker-never-created")
        _write(output / ADMISSION_RESULT, public)
        _write(root / LIFECYCLE_RESULT, public)
        publish_admission_smoke(
            root,
            environment,
            output,
            root / LIFECYCLE_RESULT,
            public,
            before=before,
            state=evidence,
        )
        raise StateError("execution failed before any worker pipeline was created")
    dispatch = DispatchReceipt(
        api.project_id,
        pipeline_id,
        required_env(environment, "CI_PIPELINE_URL"),
        str(parent["ref"]),
        request.source_sha,
        request.submitted_sha256,
        request.action,
    )
    target = DispatchTarget(
        required_env(environment, "CI_PROJECT_PATH"),
        required_env(environment, "CI_PROJECT_URL"),
        str(parent["ref"]),
        request.source_sha,
    )
    execution = admission_execution(api, target, dispatch, deadline)
    if execution is None:
        raise StateError("parent finalization lacks an admission decision")
    receipt, worker = execution
    public["disposition"] = receipt["disposition"]
    if worker is None:
        _write(output / ADMISSION_RESULT, public)
        _write(root / LIFECYCLE_RESULT, public)
        publish_admission_smoke(
            root,
            environment,
            output,
            root / LIFECYCLE_RESULT,
            public,
            before=before,
            state=evidence,
        )
        return
    result, jobs = _owned_result(api, worker, request, cluster, deadline)
    cleaned = None
    if result is None and request.action == Action.CREATE:
        cleaned = _failed_create_cleaned(api, worker, request, cluster, jobs, deadline)
    public["execution"] = {
        "pipeline_id": worker.pipeline_id,
        "pipeline_url": worker.pipeline_url,
    }
    if result is not None:
        public.update(
            {key: result[key] for key in ("credentials", "aggregate") if key in result}
        )
        public["execution"]["job_id"] = result["job_id"]
    else:
        public["status"] = "failed"
        public["cleanup"] = cleaned
    if "cleanup_for_pipeline_id" in receipt:
        resume = resume_pipeline_id(root, environment)
        if result is not None and resume is not None:
            supervisor = collected_supervisor_outcome(
                api,
                pipeline_id=worker.pipeline_id,
                fqdn=cluster,
                source_sha=request.source_sha,
                submitted_sha256=request.submitted_sha256,
                outcome=CleanupOutcome.CLEANED,
                refusal="recovery lacks its completed cleanup",
                deadline=deadline,
            )
            if resume != receipt["cleanup_for_pipeline_id"] or resume != supervisor.get(
                RESUME_PIPELINE_INPUT
            ):
                raise StateError("cleanup completed for a different failed delete")
            # Ingress bound this create owner and generation before the resumed delete.
            owner = _object(receipt["owner_request"])
            _release_cleaned_owner(
                evidence,
                {
                    **receipt,
                    ClaimField.CLUSTER: cluster,
                    ClaimField.ACTION: Action.CREATE,
                    ClaimField.PIPELINE_ID: receipt["owner_pipeline_id"],
                    ClaimField.SOURCE_SHA: owner[ClaimField.SOURCE_SHA],
                },
            )
    elif result is not None or cleaned is not None:
        release_request(
            evidence,
            receipt,
            require_directory_absent=(
                request.action == Action.DELETE
                or cleaned is not None
                and cleaned["outcome"] == "cleaned"
            ),
        )
    _write(output / ADMISSION_RESULT, public)
    _write(root / LIFECYCLE_RESULT, public)
    publish_admission_smoke(
        root,
        environment,
        output,
        root / LIFECYCLE_RESULT,
        public,
        before=before,
        state=evidence,
    )
    if public["status"] != "passed":
        raise StateError("worker failed; see its native execution and cleanup result")


def _release_cleaned_owner(
    repository: AdmissionRepository, receipt: Mapping[str, object]
) -> None:
    """Retire only the generation whose cleanup was verified.

    :param repository: Original cluster state repository.
    :param receipt: Original create authority and immutable claim commit.
    :raises StateConflict: A refused release still has its original generation.
    """
    try:
        release_request(repository, receipt, require_directory_absent=True)
    except StateConflict:
        current = repository.read_file(claim_path(receipt["cluster"]))
        if current is not None and current[1] == receipt["claim_commit"]:
            raise


def finalize_supervised_cleanup(
    api: GitLabProjectApi,
    identity: SupervisorInput,
    outcome: SupervisorReceipt,
    deadline: float,
) -> None:
    """Close the original owner's claim after its supervisor verifies cleanup.

    :param api: Deployment project API providing native worker and parent identities.
    :param identity: Original cluster, worker, repository and cleanup bindings.
    :param outcome: Cleanup supervisor receipt identifying released resources.
    :param deadline: Absolute monotonic deadline for all read-backs and release.
    :returns: None after releasing the matching claim or finding it inapplicable.
    :raises StateError: Cleanup is incomplete or conditional release cannot be verified.
    """
    from .cluster_admission_route import native_admission_parent
    from .cluster_state.lifecycle import project_state_repository

    if (
        outcome.get("status") != "passed"
        or outcome.get("outcome") != "cleaned"
        or outcome.get("remaining_resources") != []
        or outcome.get("original_pipeline_id") != identity.pipeline_id
    ):
        raise StateError("supervised admission release lacks complete original cleanup")
    worker = _object(
        api.request("GET", f"/pipelines/{identity.pipeline_id}", deadline=deadline).data
    )
    source = native_admission_parent(api, worker, deadline)
    if source is None:
        return
    parent, _job = source
    if parent.get("status") not in (PipelineStatus.FAILED, PipelineStatus.CANCELED):
        return
    jobs = api.collection(
        f"/pipelines/{parent['id']}/jobs?include_retried=false", deadline=deadline
    )
    finalizers = [job for job in jobs if job.get("name") == LIFECYCLE_JOB]
    if len(finalizers) != 1 or not PipelineStatus(finalizers[0].get("status")).terminal:
        return
    repository = project_state_repository(
        identity.root,
        identity.api_origin,
        identity.state_project_id,
        identity.token,
        identity.state_ref,
        deadline,
    )
    path = claim_path(identity.fqdn)
    observed = repository.read_file(path)
    if observed is None:
        return
    owner = stored_claim(observed[0])
    if any(
        owner[key] != value
        for key, value in {
            ClaimField.CLUSTER: identity.fqdn,
            ClaimField.ACTION: Action.CREATE,
            ClaimField.PIPELINE_ID: parent["id"],
            ClaimField.SOURCE_SHA: identity.source_sha,
            ClaimField.SUBMITTED_SHA256: identity.submitted_sha256,
        }.items()
    ):
        return
    _release_cleaned_owner(
        repository,
        {
            **owner,
            "disposition": OWNER,
            "owner_pipeline_id": parent["id"],
            "claim_commit": observed[1],
        },
    )
