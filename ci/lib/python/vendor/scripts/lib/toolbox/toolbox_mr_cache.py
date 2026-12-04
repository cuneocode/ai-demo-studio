"""Find an immutable toolbox from bounded native evidence on the same GitLab MR."""

from collections.abc import Mapping
from typing import Final

from scripts.lib.dns.dns_pipeline import NON_RETRIED_JOBS_QUERY, PipelineStatus
from scripts.lib.gitlab_api import (
    ARTIFACT_ABSENT,
    GITLAB_READ_ATTEMPTS,
    GitLabApiError,
    GitLabProjectApi,
    merge_request_endpoint,
    read_open_merge_request,
)
from scripts.lib.k8s.cluster_journey import native_job, read_artifact
from scripts.lib.k8s.cluster_state import StateError
from scripts.lib.project_config import (
    TOOLBOX_REPOSITORY,
    ci_key,
    required_env,
    required_positive_integer,
)
from scripts.lib.smoke.smoke_aggregate import TOOLBOX_LIFECYCLE_FILE, TOOLBOX_OUTPUTS
from scripts.lib.smoke.smoke_contract import (
    PIPELINE_SOURCE,
    TOOLBOX_BUILD_JOB,
    TOOLBOX_PRESENT_JOB,
    PipelineSource,
    smoke_evidence_path,
)
from scripts.lib.smoke.toolbox_smoke import (
    SmokeStatus,
    smoke_record_accepted,
    validate_smoke_record,
)

from .toolbox_openshift import (
    PLAN_FINGERPRINT,
    PRESENCE_IMAGE_TAG,
    VERIFIED_ROUTED_RECIPE,
)
from .toolbox_promotion import FINGERPRINT

MR_TOOLBOX_HISTORY: Final = 8


def native_toolbox_evidence(
    api: GitLabProjectApi,
    pipeline_id: int,
    commit: str,
    repository: str,
    fingerprint: str,
    job_name: str,
    deadline: float,
    *,
    require_routed: bool = False,
) -> tuple[int, str] | None:
    """Verify one native toolbox job's recipe, digest and cleanup receipts."""
    if job_name not in TOOLBOX_OUTPUTS:
        raise ValueError("unexpected toolbox evidence job")
    job = native_job(api, pipeline_id, job_name, commit, deadline)
    job_id = job["id"]
    if type(job_id) is not int or job_id <= 0:
        return None
    lifecycle = read_artifact(
        api, job_id, TOOLBOX_OUTPUTS[job_name] + "/" + TOOLBOX_LIFECYCLE_FILE, deadline
    )
    tag = commit if job_name == TOOLBOX_BUILD_JOB else PRESENCE_IMAGE_TAG
    expected = {
        "commit": commit,
        "pipeline_id": str(pipeline_id),
        "job_id": str(job_id),
        PLAN_FINGERPRINT: fingerprint,
        "status": SmokeStatus.PASSED,
        "cleanup_status": SmokeStatus.PASSED,
        "image": f"{repository}:{tag}",
    }
    if any(lifecycle.get(key) != value for key, value in expected.items()) or (
        require_routed and lifecycle.get(VERIFIED_ROUTED_RECIPE) is not True
    ):
        return None
    receipt = validate_smoke_record(
        read_artifact(
            api,
            job_id,
            smoke_evidence_path(job_name),
            deadline,
        )
    )
    digest = receipt["candidate_digest"]
    if (
        not smoke_record_accepted(receipt)
        or receipt["job"] != job_name
        or receipt["commit"] != commit
        or receipt["pipeline_id"] != str(pipeline_id)
        or receipt["job_id"] != str(job_id)
        or not isinstance(digest, str)
        or lifecycle.get("digest") != digest
    ):
        return None
    return job_id, digest


def _prior_toolbox_digest(
    api: GitLabProjectApi,
    pipeline_id: int,
    commit: str,
    repository: str,
    fingerprint: str,
    deadline: float,
) -> str | None:
    """Require certified presence, with matching direct build when one exists."""
    jobs = api.collection(
        f"/pipelines/{pipeline_id}{NON_RETRIED_JOBS_QUERY}", deadline=deadline
    )
    if all(job.get("name") != TOOLBOX_BUILD_JOB for job in jobs):
        presence = native_toolbox_evidence(
            api,
            pipeline_id,
            commit,
            repository,
            fingerprint,
            TOOLBOX_PRESENT_JOB,
            deadline,
            require_routed=True,
        )
        return presence[1] if presence is not None else None
    build = native_toolbox_evidence(
        api, pipeline_id, commit, repository, fingerprint, TOOLBOX_BUILD_JOB, deadline
    )
    if build is None:
        return None
    presence = native_toolbox_evidence(
        api, pipeline_id, commit, repository, fingerprint, TOOLBOX_PRESENT_JOB, deadline
    )
    return build[1] if presence is not None and presence[1] == build[1] else None


def find_mr_toolbox_cache(
    api: GitLabProjectApi,
    project: str,
    environment: Mapping[str, str],
    fingerprint: str,
    deadline: float,
) -> str | None:
    """Resolve a verified earlier toolbox on the exact detached MR head.

    :param api: Authenticated client for the current GitLab project.
    :param project: Canonical checkout identity for the configured image repository.
    :param environment: Current native CI identity and configured image repository.
    :param fingerprint: Full recipe fingerprint calculated from this checkout.
    :param deadline: Absolute monotonic limit shared by native history and artifacts.
    :returns: Immutable repository reference, or None for a cache miss.
    :raises GitLabApiError: An authenticated read fails for a reason other than expiry.
    :raises ValueError: Required current CI identity or recipe fingerprint is invalid.
    """
    if environment.get(PIPELINE_SOURCE) != PipelineSource.MERGE_REQUEST_EVENT:
        return None
    if FINGERPRINT.fullmatch(fingerprint) is None:
        raise ValueError("toolbox recipe fingerprint is invalid")
    iid = required_positive_integer(environment, "CI_MERGE_REQUEST_IID")
    pipeline_id = required_positive_integer(environment, "CI_PIPELINE_ID")
    commit = required_env(environment, "CI_COMMIT_SHA")
    project_id = required_positive_integer(environment, "CI_PROJECT_ID")
    repository = required_env(environment, ci_key(project, TOOLBOX_REPOSITORY))
    path = merge_request_endpoint(iid)
    merge_request = read_open_merge_request(
        api, iid, project_id=project_id, commit=commit, deadline=deadline
    )
    if merge_request is None:
        return None
    if project_id != api.project_id:
        raise ValueError("toolbox cache project identity differs")
    ref = f"refs/merge-requests/{iid}/head"
    pipelines = api.request(
        "GET",
        f"{path}/pipelines?per_page={MR_TOOLBOX_HISTORY}",
        deadline=deadline,
        max_attempts=GITLAB_READ_ATTEMPTS,
    ).data
    if not isinstance(pipelines, list) or len(pipelines) > MR_TOOLBOX_HISTORY:
        raise ValueError("toolbox MR history does not match its bound")
    expected = {
        "project_id": project_id,
        "ref": ref,
        "source": PipelineSource.MERGE_REQUEST_EVENT,
    }
    if not any(
        isinstance(row, Mapping)
        and row.get("id") == pipeline_id
        and row.get("sha") == commit
        and all(row.get(key) == value for key, value in expected.items())
        for row in pipelines
    ):
        return None
    for row in pipelines:
        if (
            not isinstance(row, Mapping)
            or any(row.get(key) != value for key, value in expected.items())
            or row.get("status") != PipelineStatus.SUCCESS
        ):
            continue
        prior_id = row.get("id")
        prior_commit = row.get("sha")
        if (
            type(prior_id) is not int
            or not 0 < prior_id < pipeline_id
            or not isinstance(prior_commit, str)
        ):
            continue
        try:
            digest = _prior_toolbox_digest(
                api, prior_id, prior_commit, repository, fingerprint, deadline
            )
        except GitLabApiError as error:
            if error.status_code not in ARTIFACT_ABSENT:
                raise
            continue
        except (StateError, TypeError, ValueError):
            continue
        if digest is not None:
            return repository + "@" + digest
    return None
