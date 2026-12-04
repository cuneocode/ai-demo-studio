"""Authenticate an ordinary repeat delete after its original workspace is retired."""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass
from ipaddress import IPv4Interface
from pathlib import Path
from typing import Final

from scripts.lib.bookkeeper import Operation, Result, cluster_book
from scripts.lib.ipam import accepted_allocation_receipt, verify_pair
from scripts.lib.ipam.allocation import complete_request
from scripts.lib.ipam.configuration import client_from_environment
from scripts.lib.ipam.runtime import PoolReadObservation, selected_pool_config
from scripts.lib.ipam.selection import parse_request
from scripts.lib.k8s.cluster_state.contracts import StateConflict, StateError
from scripts.lib.k8s.cluster_state.lifecycle import project_state_repository
from scripts.lib.k8s.cluster_state.workspace import DESTROY_COMPLETION
from scripts.lib.project_config import (
    STATE_REF_VARIABLE,
    ci_key,
    project_name,
    required_env,
    required_positive_integer,
)
from scripts.lib.provider_timing import PHASE_SECONDS, provider_phase
from scripts.lib.smoke.smoke_contract import (
    ALLOCATION_JOB,
    ALLOCATION_RECEIPT,
    DESTROY_JOB,
)
from scripts.lib.toolbox.toolbox_promotion import STATE_AUTH, project_api

from .cluster_dispatch import DELETION_RECEIPT
from .cluster_journey import native_job, read_artifact

REPLAY_REVISION: Final = "completedDeleteRevision"


@dataclass(frozen=True)
class CompletedDelete:
    """Keep the original generation and the freshly verified network together."""

    revision: str
    completed: dict[str, object]
    observation: Mapping[str, object]

    def verify_retired(self, root, repository, directory) -> None:
        """Recheck the book, state and access under the caller's cluster lock."""
        fqdn = directory.name
        revision, _ = cluster_book(root, repository).read_with_revision(fqdn)
        if (
            revision != self.revision
            or directory.is_symlink()
            or (directory.exists() and not (directory / DESTROY_COMPLETION).is_file())
            or repository.read(fqdn) is not None
            or repository.read_credential_receipt(fqdn).state_commit is not None
        ):
            raise StateConflict(
                "repeat delete found a newer generation or cluster access"
            )


def _prior_destroy(api, entry, request, fqdn, identity, deadline):
    """Require the successful native delete for the exact prior generation and caller."""
    pipeline_id = int(entry.pipeline_id)
    pipeline = api.request("GET", f"/pipelines/{pipeline_id}", deadline=deadline).data
    if (
        not isinstance(pipeline, Mapping)
        or pipeline.get("id") != pipeline_id
        or pipeline.get("project_id") != api.project_id
        or pipeline.get("sha") != entry.source_sha
        or pipeline.get("status") != "success"
    ):
        raise StateError("completed delete lacks a successful original pipeline")
    job = native_job(api, pipeline_id, DESTROY_JOB, entry.source_sha, deadline)
    if str(job["id"]) != entry.job_id:
        raise StateConflict("completed delete book identifies a different native job")
    receipt = read_artifact(api, job["id"], DELETION_RECEIPT, deadline)
    expected = {
        "action": "delete",
        "status": "passed",
        "cluster": fqdn,
        "submitted_sha256": request.submitted_sha256,
        "source_sha": entry.source_sha,
        "pipeline_id": pipeline_id,
        "project_id": api.project_id,
        "job_id": job["id"],
    }
    proof = receipt.get("deletionObservation")
    if (
        any(receipt.get(key) != value for key, value in expected.items())
        or not isinstance(proof, Mapping)
        or proof.get("infrastructureID") != entry.infrastructure_id
        or proof.get("originalSourceCommit") != identity["sourceCommit"]
        or proof.get("allInstallerOwnedResourceKindsVerified") is not True
        or proof.get("observedOwnedVMCount") != 0
        or proof.get("observedOwnedImageCount") != 0
    ):
        raise StateError(
            "original delete evidence differs from the caller or generation"
        )
    return {
        **proof,
        "prismCentral": identity["prismCentral"],
        "prismElement": identity["prismElement"],
    }


def completed_delete(
    root,
    environment,
    request,
    submitted,
    directory,
    repository,
    deadline,
    inventory_path=None,
):
    """Read the latest book and original manifest, then prove returned VIP ownership."""
    fqdn = parse_request(submitted).cluster
    if request.action != "delete" or directory.name != fqdn or directory.is_symlink():
        raise StateError("repeat delete target differs from its verified directory")
    if directory.exists() and not (directory / DESTROY_COMPLETION).is_file():
        return None
    revision, entries = cluster_book(root, repository).read_with_revision(fqdn)
    if not entries or entries[-1].result != Result.DELETED:
        return None
    entry = entries[-1]
    if entry.operation != Operation.DELETE or not entry.infrastructure_id:
        raise StateError("completed delete book lacks its native infrastructure")
    if repository.read(fqdn) is not None:
        return None
    if repository.read_credential_receipt(fqdn).state_commit is not None:
        raise StateConflict("completed delete still has published cluster access")
    original = repository.read_at_revision(fqdn, revision)
    if original is None:
        raise StateError("completed delete lacks its immutable original manifest")
    manifest = original.manifest.document
    identity = manifest["identity"]
    if (
        identity["clusterFQDN"] != fqdn
        or identity["infrastructureID"] != entry.infrastructure_id
    ):
        raise StateConflict("completed delete manifest identifies another generation")
    deploy = next(
        (
            item
            for item in reversed(entries)
            if item.operation == Operation.DEPLOY
            and item.result in (Result.DEPLOYED, Result.NOOP)
        ),
        None,
    )
    if (
        deploy is None
        or deploy.pipeline_id != manifest["run"]["pipelineID"]
        or deploy.infrastructure_id != entry.infrastructure_id
    ):
        raise StateError(
            "completed delete lacks the matching native allocation generation"
        )
    api = project_api(environment)
    observation = _prior_destroy(api, entry, request, fqdn, identity, deadline)
    job = native_job(
        api, int(deploy.pipeline_id), ALLOCATION_JOB, deploy.source_sha, deadline
    )
    allocation = read_artifact(api, job["id"], ALLOCATION_RECEIPT, deadline)
    if (
        allocation.get("clusterFqdn"),
        allocation.get("sourceCommit"),
        allocation.get("pipelineId"),
        allocation.get("jobId"),
    ) != (fqdn, deploy.source_sha, deploy.pipeline_id, str(job["id"])):
        raise StateConflict(
            "completed delete allocation differs from its native producer"
        )
    with provider_phase("repeat-delete.netbox", deadline=deadline):
        client = PoolReadObservation(client_from_environment(environment))
        pool = selected_pool_config(inventory_path, environment, client=client)
        pair = verify_pair(
            accepted_allocation_receipt(allocation, pool),
            client,
            require_assignment=False,
        )
    observed = pair.to_dict()
    completed = complete_request(
        submitted,
        pair.network,
        IPv4Interface(observed["api"]["address"]).ip,
        IPv4Interface(observed["ingress"]["address"]).ip,
    )
    if any(completed[key] != value for key, value in submitted.items()):
        raise StateConflict("repeat delete caller differs from its original network")
    print(
        f"Repeat delete verified original destroy job {entry.job_id} and returned VIPs "
        f"from allocation job {job['id']}.",
        flush=True,
    )
    return CompletedDelete(revision, completed, observation)


def verified_deleted_request(
    root, environment, request, submitted, directory, *, inventory_path=None
):
    """Resolve DHCP preflight on the verified mount using the same delete authority."""
    from scripts.lib.k8s.cluster_admission_route import authenticated_admission_claim
    from scripts.lib.k8s.cluster_cleanup import resume_pipeline_id

    if (
        directory.is_dir() and not (directory / DESTROY_COMPLETION).is_file()
    ) or resume_pipeline_id(root, environment) is not None:
        return None
    deadline = time.monotonic() + PHASE_SECONDS
    repository = project_state_repository(
        root,
        required_env(environment, "CI_API_V4_URL"),
        required_positive_integer(
            environment, ci_key(project_name(root), "STATE_PROJECT_ID")
        ),
        Path(required_env(environment, STATE_AUTH)).read_text().strip(),
        required_env(environment, STATE_REF_VARIABLE),
        deadline,
    )
    admission = authenticated_admission_claim(root, environment, deadline)
    if admission is not None:
        receipt, path, content, commit = admission
        repository.bind_admission_claim(receipt["cluster"], path, content, commit)

    replay = completed_delete(
        root,
        environment,
        request,
        submitted,
        directory,
        repository,
        deadline,
        inventory_path,
    )
    return replay.completed if replay else None
