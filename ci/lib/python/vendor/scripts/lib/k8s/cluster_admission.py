"""Claim one external cluster operation in the existing state repository."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Protocol

from scripts.lib.k8s.cluster_state.contracts import (
    NOOP,
    OWNER,
    StateConflict,
    claim_path,
    request_claim,
    stored_claim,
)


class AdmissionRepository(Protocol):
    """Describe the existing backend operations used by admission and release."""

    def read_file(self, path: str) -> tuple[bytes, str] | None:
        """Read one claim and its immutable commit, or establish absence."""
        ...

    def commit_file(
        self, path: str, content: bytes, expected_commit: str | None, message: str
    ) -> tuple[bytes, str]:
        """Commit one claim using the backend's existing compare-and-swap."""
        ...

    def release_admission_claim(
        self, path: str, expected_commit: str, *, require_directory_absent: bool
    ) -> None:
        """Release the original generation and verify the required absence."""
        ...

    def _pin_access_ref(self) -> str | None:
        """Resolve the backend's current immutable access revision."""
        ...

    def _tree(
        self,
        directory: str,
        commit: str,
        *,
        missing_ok: bool = True,
        selected_paths: set[str] | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        """Read the existing directory selection at an immutable revision."""
        ...


def admit_request(
    repository: AdmissionRepository,
    *,
    cluster: str,
    action: str,
    pipeline_id: int,
    job_id: int,
    source_sha: str,
    submitted_sha256: str,
) -> dict[str, object]:
    """Admit one caller before provider access, using Git's atomic file creation.

    :param repository: State project and ref where the cluster claim is stored.
    :param cluster: Full cluster DNS name derived from the checked caller input.
    :param action: Requested create or delete operation.
    :param pipeline_id: GitLab receiving pipeline ID.
    :param job_id: GitLab admission job ID for this attempt.
    :param source_sha: Deployment project commit selected by the request.
    :param submitted_sha256: Digest of the exact original caller bytes.
    :returns: The owner or no-op disposition, original owner and claim commit.
        Concurrent callers can win only by creating the absent file. A retry
        by the same pipeline reuses its original claim.
    :raises StateConflict: The owner cannot be established after a create
        conflict, its identity changed, or the same action has different input.
    """
    request = request_claim(
        cluster, action, pipeline_id, job_id, source_sha, submitted_sha256
    )
    path = claim_path(cluster)
    stored = repository.read_file(path)
    if stored is None:
        content = json.dumps(request, sort_keys=True).encode()
        try:
            stored = repository.commit_file(
                path, content, None, "Claim cluster request"
            )
        except StateConflict:
            stored = repository.read_file(path)
            if stored is None:
                raise
    owner = stored_claim(stored[0])
    if owner["cluster"] != cluster:
        raise StateConflict("cluster access directory belongs to another FQDN")
    if owner["action"] == action and owner["submitted_sha256"] != submitted_sha256:
        raise StateConflict("active cluster request has different input")
    # A retried receiving job belongs to the same native pipeline and bridge.
    # Keep the original marker intact so its conditional release remains valid.
    same_pipeline = owner["pipeline_id"] == pipeline_id
    if same_pipeline and any(
        owner[key] != request[key]
        for key in ("action", "submitted_sha256", "source_sha")
    ):
        raise StateConflict("owning pipeline request changed")
    return {
        **request,
        "disposition": OWNER if same_pipeline else NOOP,
        "owner_pipeline_id": owner["pipeline_id"],
        "owner_request": owner,
        "claim_commit": stored[1],
    }


def release_request(
    repository: AdmissionRepository,
    receipt: Mapping[str, object],
    *,
    require_directory_absent: bool = False,
) -> None:
    """Remove the owner's marker using its original GitLab last-commit ID.

    :param repository: State project and ref where the cluster claim was made.
    :param receipt: The admission decision carrying the original owner and commit.
    :param require_directory_absent: Verify the access directory is gone at release.
    :returns: None after confirming release or observing the marker already absent.
    :raises StateConflict: The receipt, current marker or required directory
        condition no longer permits this release.
    :raises StateError: The state backend cannot verify the released generation.
    """
    if (
        receipt["disposition"] != OWNER
        or receipt["pipeline_id"] != receipt["owner_pipeline_id"]
    ):
        raise StateConflict("only the admitted owner can release its request")
    path = claim_path(receipt["cluster"])
    observed = repository.read_file(path)
    if observed is None:
        if require_directory_absent:
            revision = repository._pin_access_ref()
            if revision is None or repository._tree(path.rpartition("/")[0], revision):
                raise StateConflict("completed deletion lacks access directory absence")
        return
    owner = stored_claim(observed[0])
    if observed[1] != receipt["claim_commit"] or any(
        owner[key] != receipt[key]
        for key in (
            "cluster",
            "action",
            "pipeline_id",
            "source_sha",
            "submitted_sha256",
        )
    ):
        raise StateConflict("cluster request owner changed before release")
    repository.release_admission_claim(
        path, observed[1], require_directory_absent=require_directory_absent
    )
