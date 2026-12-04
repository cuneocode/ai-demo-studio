"""Retain one verified native job's artifacts with independent GitLab read-back."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Final

from scripts.lib.k8s.cluster_journey import read_artifact
from scripts.lib.k8s.cluster_state.contracts import StateError

from .gitlab_api import GitLabApiError, GitLabProjectApi
from .provider_timing import CALL_SECONDS, provider_phase

EXPIRY: Final = "artifacts_expire_at"
RETENTION_PHASE: Final = "lifecycle.artifact-retention"


def keep_job_artifacts(
    api: GitLabProjectApi,
    *,
    job_id: int,
    job_name: str,
    pipeline_id: int,
    commit: str,
    artifact_path: str,
    expected: Mapping[str, object],
    deadline: float,
) -> None:
    """Pin only the successful producer whose immutable artifact was accepted.

    The GitLab keep endpoint retains the selected job's archive. A failed or
    ambiguous POST is never repeated: a fresh GET must prove retention instead.
    Every invocation verifies the artifact even when it is already pinned.
    """
    endpoint = f"/jobs/{job_id}"
    with provider_phase(RETENTION_PHASE) as phase:

        def request(method: str, path: str) -> object:
            bound = min(deadline, phase.deadline, time.monotonic() + CALL_SECONDS)
            with phase.call("gitlab.artifacts." + method.lower(), bound):
                return api.request(method, path, deadline=bound, max_attempts=1).data

        def verified_job() -> Mapping[str, object]:
            job = request("GET", endpoint)
            if (
                not isinstance(job, Mapping)
                or job.get("id") != job_id
                or job.get("name") != job_name
                or job.get("status") != "success"
                or job.get("allow_failure") is not False
                or not isinstance(job.get("pipeline"), Mapping)
                or job["pipeline"].get("id") != pipeline_id
                or job["pipeline"].get("project_id") != api.project_id
                or not isinstance(job.get("commit"), Mapping)
                or job["commit"].get("id") != commit
                or job.get("erased_at") is not None
                or EXPIRY not in job
                or not (
                    job[EXPIRY] is None
                    or isinstance(job[EXPIRY], str)
                    and bool(job[EXPIRY])
                )
            ):
                raise StateError("artifact retention native producer is invalid")
            return job

        before = verified_job()
        bound = min(deadline, phase.deadline, time.monotonic() + CALL_SECONDS)
        with phase.call("gitlab.artifacts.read", bound):
            artifact = read_artifact(api, job_id, artifact_path, bound)
        if artifact != expected:
            raise StateError(
                "artifact retention receipt differs from accepted evidence"
            )
        if before[EXPIRY] is None:
            print(f"artifact_retention job_id={job_id} outcome=NO_OP expires_at=null")
            return
        try:
            request("POST", endpoint + "/artifacts/keep")
        except (GitLabApiError, TimeoutError):
            # Delivery may have succeeded. Only read-back resolves that ambiguity.
            pass
        after = verified_job()
        if after[EXPIRY] is not None:
            raise StateError("artifact retention is not independently verified")
        print(f"artifact_retention job_id={job_id} outcome=PINNED expires_at=null")
