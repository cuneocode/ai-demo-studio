"""Validate source-bound same-job and later-job recovery proof.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import hashlib
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final, Protocol

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError

from scripts.lib.smoke.smoke import (
    SmokeOutcome,
    SmokePhase,
    _assigned_inventory,
    _run_name,
)
from scripts.lib.smoke.smoke_journal import encode_document
from scripts.lib.toolbox.toolbox_gates import SHA256

from ..http_api import HttpResponse, decode_json
from .later_recovery_contract import recovery_baseline
from .models import AllocationOutcome, IpamError, PairState, PipelineContext
from .ownership import ROLES, cluster_tag, valid_fqdn
from .selection import pair_from_report
from .source_snapshot import source_snapshot_digest

DIRECTORY: Final = ".ipam-qualification"
OWNER_FILE: Final = "owner.json"
CONTROL_FILE: Final = "control.json"
JOURNAL_FILE: Final = "smoke-journal.json"
CREDENTIAL_VOLUME: Final = "netbox-credential"
CREDENTIAL_KEY: Final = "token"
CREDENTIAL_MOUNT: Final = "/var/run/ipam-credential"
CLUSTER_SCOPED_KINDS: Final = ("pv", "storageclass", "node", "nodes")
WRITER_SIGKILL_EXIT: Final = 137
RECOVERY_JOB_VARIABLE: Final = "IPAM_RECOVERY_JOB_ID"
PARENT_LOSS_VARIABLE: Final = "IPAM_RECOVERY_PARENT_LOSS"
PARENT_LOSS_CHECKPOINT: Final = "after-persisted-claim"
RECOVERY_RECORD_DEFINITIONS: Final = MappingProxyType(
    {
        "owner": "ownerRecord",
        "resources": "resourcesRecord",
        "smoke-journal": "journalRecord",
        "completion": "completionRecord",
    }
)
RECOVERY_RECORD_NAMES: Final = tuple(RECOVERY_RECORD_DEFINITIONS)


class RecoveryApi(Protocol):
    """Expose only bounded native GitLab reads used by recovery validation."""

    def request(
        self,
        method: str,
        endpoint: str,
        payload: Mapping[str, object] | None = None,
    ) -> HttpResponse:
        """Read one native GitLab document."""

    def collection(self, endpoint: str) -> tuple[Mapping[str, object], ...]:
        """Read one complete paginated native GitLab collection."""

    def raw_get(self, endpoint: str) -> bytes:
        """Read bounded historical source bytes from the same native project."""


def _positive_decimal(value: object) -> bool:
    """Accept one canonical positive decimal identifier without aliases."""
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and not value.startswith("0")
    )


@dataclass(frozen=True, slots=True)
class RecoverySelection:
    """Bind recovery mode only to independently read native pipeline variables."""

    origin_job_id: str | None = None
    parent_loss: str | None = None

    @classmethod
    def from_values(
        cls, origin_job_id: str | None, parent_loss: str | None
    ) -> RecoverySelection:
        """Validate explicit selector presence, values and mutual exclusion."""
        if origin_job_id is not None and not _positive_decimal(origin_job_id):
            raise IpamError("Recovery origin job selector is invalid")
        if parent_loss is not None and parent_loss != PARENT_LOSS_CHECKPOINT:
            raise IpamError("Recovery parent-loss selector is invalid")
        if origin_job_id is not None and parent_loss is not None:
            raise IpamError("Recovery selectors are mutually exclusive")
        return cls(origin_job_id, parent_loss)

    @classmethod
    def from_pipeline(cls, api: RecoveryApi, pipeline_id: str) -> RecoverySelection:
        """Read selectors from the exact native pipeline, rejecting ambiguity."""
        if not _positive_decimal(pipeline_id):
            raise IpamError("Recovery pipeline identity is invalid")
        selected: dict[str, str | None] = {
            RECOVERY_JOB_VARIABLE: None,
            PARENT_LOSS_VARIABLE: None,
        }
        observed: set[str] = set()
        for item in api.collection("/pipelines/" + pipeline_id + "/variables"):
            if not isinstance(item, Mapping):
                raise IpamError("Recovery pipeline variables are invalid")
            key = item.get("key")
            if key not in selected:
                continue
            if key in observed:
                raise IpamError("Recovery pipeline selector is duplicated")
            value = item.get("value")
            if not isinstance(value, str):
                raise IpamError("Recovery pipeline selector is invalid")
            observed.add(key)
            selected[key] = value
        return cls.from_values(
            selected[RECOVERY_JOB_VARIABLE], selected[PARENT_LOSS_VARIABLE]
        )

    def require_environment(self, environment: Mapping[str, str]) -> None:
        """Reject manual-job-only overrides and missing native selectors."""
        for key, expected in (
            (RECOVERY_JOB_VARIABLE, self.origin_job_id),
            (PARENT_LOSS_VARIABLE, self.parent_loss),
        ):
            present = key in environment
            if present != (expected is not None) or (
                present and environment.get(key) != expected
            ):
                raise IpamError(
                    "Recovery job environment differs from native pipeline selectors"
                )


def _recovery_schema() -> Mapping[str, object]:
    """Load and verify the one closed schema shared by both recovery versions."""
    schema = decode_json(
        (
            Path(__file__).resolve().parents[3]
            / "schemas/ipam-pod-recovery.schema.json"
        ).read_bytes()
    )
    if not isinstance(schema, Mapping):
        raise TypeError("Recovery schema is not an object")
    Draft202012Validator.check_schema(schema)
    return schema


def _validate_definition(
    schema: Mapping[str, object], name: str, document: Mapping[str, object]
) -> None:
    """Apply one closed shared record definition with the schema's own references."""
    definitions = schema.get("$defs")
    if not isinstance(definitions, Mapping) or name not in definitions:
        raise ValueError("Recovery record schema is missing")
    selected = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$ref": "#/$defs/" + name,
        "$defs": definitions,
    }
    Draft202012Validator.check_schema(selected)
    Draft202012Validator(selected).validate(document)


def validate_pod_recovery_receipt(
    document: Mapping[str, object],
    smoke: Mapping[str, object],
    *,
    candidate_digest: str,
) -> None:
    """Bind Pod-loss proof to an already validated allocation smoke receipt.

    :param document: Closed recovery proof from the same native job artifact.
    :param smoke: Full receipt already accepted by validate_smoke_receipt.
    :param candidate_digest: Native aggregate's verified toolbox candidate digest.
    :raises IpamError: Schema, identities, journal, storage or cleanup disagree.
    """
    try:
        schema = _recovery_schema()
        Draft202012Validator(schema).validate(document)
        required = (
            "parentPod",
            "workspace",
            "pair",
            "baselineSha256",
            "finalSha256",
            "journalSha256",
            "writer",
            "reader",
            "credentialSecret",
        )
        accepted = (
            document["version"] == 1
            and type(document["version"]) is int
            and document["outcome"] == SmokeOutcome.PASSED.value
            and document["issues"] == []
            and all(document[key] is not None for key in required)
            and all(
                document[key] == smoke[key]
                for key in ("sourceCommit", "pipelineId", "jobId")
            )
        )
        if not accepted:
            raise ValueError
        writer, reader = document["writer"], document["reader"]
        pair = document["pair"]
        cleanup = document["cleanup"]
        accepted = (
            pair
            == {
                "block": smoke["block"],
                "slot": smoke["slot"],
                "apiObjectId": smoke["api"]["objectId"],
                "ingressObjectId": smoke["ingress"]["objectId"],
            }
            and document["baselineSha256"]
            == hashlib.sha256(encode_document(smoke["baseline"])).hexdigest()
            and document["finalSha256"]
            == hashlib.sha256(encode_document(smoke["final"])).hexdigest()
            and document["baselineSha256"] == document["finalSha256"]
            and document["journalSha256"]
            == smoke["interruption"]["journalSha256"]
            == reader["journalSha256"]
            and document["workspace"]["directory"]
            == DIRECTORY + "/" + document["pipelineId"] + "-" + document["jobId"]
            and writer["exitCode"] == WRITER_SIGKILL_EXIT
            and writer["journalPersisted"] is True
            and writer["jobAbsentBeforeReader"] is True
            and writer["podAbsentBeforeReader"] is True
            and reader["exitCode"] == 0
            and writer["imageDigest"] == reader["imageDigest"] == candidate_digest
            and writer["job"]["uid"] != reader["job"]["uid"]
            and writer["job"]["name"] != reader["job"]["name"]
            and writer["pod"]["name"] != reader["pod"]["name"]
            and len(
                {
                    document["parentPod"]["uid"],
                    writer["pod"]["uid"],
                    reader["pod"]["uid"],
                }
            )
            == 3
            and cleanup["remainingResources"] == []
            and all(
                value is True
                for key, value in cleanup.items()
                if key != "remainingResources"
            )
        )
        if not accepted:
            raise ValueError
    except (KeyError, TypeError, ValueError, OSError, SchemaError, ValidationError):
        raise IpamError(
            "Fresh-Pod IPAM recovery proof is incomplete or inconsistent"
        ) from None


def _native_document(api: RecoveryApi, endpoint: str) -> Mapping[str, object]:
    """Read one bounded native GitLab object without trusting receipt copies."""
    response = api.request("GET", endpoint)
    if not isinstance(response.data, Mapping):
        raise TypeError("Native GitLab evidence is not an object")
    return response.data


def _record_digest(document: Mapping[str, object]) -> str:
    """Hash the same canonical bytes used by retained recovery records."""
    return hashlib.sha256(encode_document(document)).hexdigest()


def _identity(document: Mapping[str, object]) -> dict[str, object]:
    """Copy one recovery execution identity without status observations."""
    return {
        key: document[key]
        for key in ("sourceCommit", "pipelineId", "jobId", "parentPod")
    }


def _native_pipeline(
    api: RecoveryApi,
    pipeline_id: str,
    *,
    commit: str,
    ref: str | None = None,
    terminal: bool = False,
) -> Mapping[str, object]:
    """Require one exact project pipeline and return its native document."""
    pipeline = _native_document(api, "/pipelines/" + pipeline_id)
    if (
        str(pipeline.get("id")) != pipeline_id
        or pipeline.get("sha") != commit
        or pipeline.get("source") not in ("web", "api")
        or not isinstance(pipeline.get("ref"), str)
        or (ref is not None and pipeline.get("ref") != ref)
        or (
            terminal and pipeline.get("status") not in ("success", "failed", "canceled")
        )
    ):
        raise ValueError("Native recovery pipeline identity differs")
    project_id = pipeline.get("project_id")
    if type(project_id) is not int or project_id <= 0:
        raise ValueError("Native recovery project identity differs")
    return pipeline


def _native_job(
    api: RecoveryApi,
    job_id: str,
    *,
    pipeline_id: str,
    commit: str,
    ref: str,
    statuses: tuple[str, ...],
) -> Mapping[str, object]:
    """Require one non-optional native recovery job at the selected source."""
    job = _native_document(api, "/jobs/" + job_id)
    pipeline = job.get("pipeline")
    native_commit = job.get("commit")
    if (
        str(job.get("id")) != job_id
        or job.get("name") != "ipam.recover-smoke"
        or job.get("status") not in statuses
        or job.get("allow_failure") is not False
        or job.get("tag") is not False
        or job.get("ref") != ref
        or not isinstance(pipeline, Mapping)
        or str(pipeline.get("id")) != pipeline_id
        or pipeline.get("sha") != commit
        or pipeline.get("ref") != ref
        or not isinstance(native_commit, Mapping)
        or native_commit.get("id") != commit
    ):
        raise ValueError("Native recovery job identity differs")
    return job


def _validate_branch(api: RecoveryApi, ref: str, commit: str) -> None:
    """Require the exact current source to remain the protected branch head."""
    branch = _native_document(
        api,
        "/repository/branches/" + urllib.parse.quote(ref, safe=""),
    )
    native_commit = branch.get("commit")
    if (
        branch.get("name") != ref
        or branch.get("protected") is not True
        or not isinstance(native_commit, Mapping)
        or native_commit.get("id") != commit
    ):
        raise ValueError("Recovery branch identity is not protected current source")


def _validate_restoration(
    restoration: Mapping[str, object], stage: Mapping[str, object]
) -> str:
    """Validate pair-scoped restoration while preserving unrelated live mappings."""
    expected_after = recovery_baseline(stage, restoration["before"])
    original_pair = pair_from_report(stage["baseline"], stage["block"], stage["slot"])
    assigned_pair = pair_from_report(
        _assigned_inventory(stage), stage["block"], stage["slot"]
    )
    before_pair = pair_from_report(restoration["before"], stage["block"], stage["slot"])
    tag = restoration["tag"]
    run_tag = stage["runTag"]
    if before_pair == assigned_pair:
        observed = "assigned"
        writes_valid = type(restoration["writes"]) is int and restoration["writes"] >= 2
    elif before_pair == original_pair:
        observed = "placeholder"
        writes_valid = (
            type(restoration["writes"]) is int and 0 <= restoration["writes"] <= 1
        )
    else:
        raise ValueError("Recovery target pair is neither claim nor placeholder")
    if (
        restoration["runFqdn"] != stage["runFqdn"]
        or restoration["block"] != stage["block"]
        or restoration["slot"] != stage["slot"]
        or any(restoration[role] != stage[role] for role in ROLES)
        or restoration["after"] != expected_after
        or not writes_valid
        or not isinstance(tag, Mapping)
        or not isinstance(run_tag, Mapping)
        or any(tag.get(key) != run_tag.get(key) for key in ("objectId", "name", "slug"))
        or tag.get("slug")
        != cluster_tag(stage["baseline"]["manager"], stage["runFqdn"])
        or tag.get("created") is not True
        or tag.get("referenceCount") != 0
        or tag.get("absent") is not True
    ):
        raise ValueError("Later-job restoration evidence is inconsistent")
    return observed


def _validate_journal(
    stage: Mapping[str, object],
    origin: Mapping[str, object],
    pair: Mapping[str, object],
) -> None:
    """Bind the original durable claim to its immutable origin and pair."""
    baseline = stage["baseline"]
    allocation = stage["allocation"]
    original_pair = pair_from_report(baseline, stage["block"], stage["slot"])
    assigned = _assigned_inventory(stage)
    assigned_pair = pair_from_report(assigned, stage["block"], stage["slot"])
    context = PipelineContext(
        origin["sourceCommit"],
        origin["pipelineId"],
        origin["jobId"],
        True,
        baseline["manager"] + "-ipam",
    )
    context.validate(baseline["manager"])
    if (
        stage["sourceCommit"] != origin["sourceCommit"]
        or stage["pipelineId"] != origin["pipelineId"]
        or stage["jobId"] != origin["jobId"]
        or stage["phase"] != SmokePhase.INTERRUPTED.value
        or stage["tagInitiallyAbsent"] is not True
        or not valid_fqdn(stage["runFqdn"])
        or stage["runFqdn"].split(".", 1)[0] != _run_name(baseline["manager"], context)
        or not isinstance(stage["runTag"], Mapping)
        or stage["runTag"].get("name") != stage["runTag"].get("slug")
        or stage["runTag"].get("slug")
        != cluster_tag(baseline["manager"], stage["runFqdn"])
        or original_pair.get("state") != PairState.UNASSIGNED.value
        or original_pair.get("clusterFqdn")
        or any(stage[role] != original_pair[role] for role in ROLES)
        or pair
        != {
            "block": stage["block"],
            "slot": stage["slot"],
            "apiObjectId": stage["api"]["objectId"],
            "ingressObjectId": stage["ingress"]["objectId"],
        }
        or not isinstance(allocation, Mapping)
        or allocation.get("operation") != "allocate"
        or allocation.get("outcome")
        not in (
            AllocationOutcome.ASSIGNED.value,
            AllocationOutcome.RECOVERY_REQUIRED.value,
        )
        or allocation.get("clusterFqdn") != stage["runFqdn"]
        or allocation.get("block") != stage["block"]
        or allocation.get("slot") != stage["slot"]
        or any(
            allocation.get(key) != stage[key]
            for key in ("sourceCommit", "pipelineId", "jobId")
        )
        or any(allocation.get(role) != assigned_pair[role] for role in ROLES)
        or allocation.get("before") != baseline
        or allocation.get("after") != assigned
        or type(allocation.get("writes")) is not int
        or allocation["writes"] < 2
    ):
        raise ValueError("Later-job journal evidence is inconsistent")


def _validate_resource_records(
    document: Mapping[str, object], records: Mapping[str, Mapping[str, object]]
) -> tuple[
    Mapping[str, object],
    Mapping[str, object],
    Mapping[str, object],
    Mapping[str, object],
]:
    """Validate actual record schemas, hashes and retained runtime ownership."""
    schema = _recovery_schema()
    if set(records) != set(RECOVERY_RECORD_NAMES):
        raise ValueError("Later-job supporting record set differs")
    for name, definition in RECOVERY_RECORD_DEFINITIONS.items():
        record = records[name]
        if not isinstance(record, Mapping):
            raise TypeError("Later-job supporting record is not an object")
        _validate_definition(schema, definition, record)
    owner = records["owner"]
    resources = records["resources"]
    journal = records["smoke-journal"]
    completion = records["completion"]
    digests = {name: _record_digest(records[name]) for name in RECOVERY_RECORD_NAMES}
    if (
        document["ownerSha256"] != digests["owner"]
        or document["resourcesSha256"] != digests["resources"]
        or document["journalSha256"] != digests["smoke-journal"]
        or document["completionSha256"] != digests["completion"]
        or resources["ownerSha256"] != digests["owner"]
        or completion["ownerSha256"] != digests["owner"]
        or completion["resourcesSha256"] != digests["resources"]
        or completion["journalSha256"] != digests["smoke-journal"]
    ):
        raise ValueError("Later-job supporting record digest differs")
    jobs = resources["jobs"]
    pods = resources["pods"]
    job_uids = {item["uid"] for item in jobs}
    job_names = {item["name"] for item in jobs}
    pod_uids = {item["uid"] for item in pods}
    pod_names = {item["name"] for item in pods}
    if (
        resources["pendingJobs"] != []
        or len(job_uids) != len(jobs)
        or len(job_names) != len(jobs)
        or len(pod_uids) != len(pods)
        or len(pod_names) != len(pods)
        or any(item["uid"] not in resources["retiredJobUids"] for item in jobs)
        or any(item["jobUid"] not in job_uids for item in pods)
    ):
        raise ValueError("Later-job retained resource ownership is incomplete")
    return owner, resources, journal, completion


def validate_later_job_receipt(
    document: Mapping[str, object],
    *,
    candidate_digest: str,
    commit: str,
    pipeline_id: str,
    job_id: str,
    origin_job_id: str,
    api: RecoveryApi,
    records: Mapping[str, Mapping[str, object]],
) -> None:
    """Validate retained ownership and each executor's native source identity.

    :param candidate_digest: Current digest already verified by the enclosing
        smoke envelope; the origin's recorded digest is historical evidence.
    """
    try:
        schema = _recovery_schema()
        Draft202012Validator(schema).validate(document)
        if (
            SHA256.fullmatch(candidate_digest) is None
            or document["version"] != 2
            or type(document["version"]) is not int
            or document["operation"] != "recover-smoke"
            or document["mode"] != "later-job"
            or document["outcome"] != SmokeOutcome.PASSED.value
            or document["sourceCommit"] != commit
            or document["pipelineId"] != pipeline_id
            or document["jobId"] != job_id
            or document["issues"] != []
            or not _positive_decimal(origin_job_id)
            or document["origin"]["jobId"] != origin_job_id
            or any(
                document[key] is None
                for key in (
                    "parentPod",
                    "origin",
                    "workspace",
                    "pair",
                    "ownerSha256",
                    "resourcesSha256",
                    "journalSha256",
                    "recoveryOutcome",
                    "restoration",
                    "completionSha256",
                )
            )
        ):
            raise ValueError("Later-job recovery receipt identity differs")

        origin = document["origin"]
        current_selection = RecoverySelection.from_pipeline(api, pipeline_id)
        if (
            current_selection.origin_job_id != origin_job_id
            or current_selection.parent_loss is not None
        ):
            raise ValueError("Current native recovery selector differs")
        current_pipeline = _native_pipeline(api, pipeline_id, commit=commit)
        ref = current_pipeline["ref"]
        if current_pipeline.get("status") not in ("running", "success"):
            raise ValueError("Current recovery pipeline is not active or successful")
        _validate_branch(api, ref, commit)
        _native_job(
            api,
            job_id,
            pipeline_id=pipeline_id,
            commit=commit,
            ref=ref,
            statuses=("running", "success"),
        )
        origin_pipeline = _native_pipeline(
            api,
            origin["pipelineId"],
            commit=origin["sourceCommit"],
            ref=ref,
            terminal=True,
        )
        origin_job = _native_job(
            api,
            origin_job_id,
            pipeline_id=origin["pipelineId"],
            commit=origin["sourceCommit"],
            ref=ref,
            statuses=("failed", "canceled"),
        )
        origin_selection = RecoverySelection.from_pipeline(api, origin["pipelineId"])
        if (
            str(current_pipeline["id"]) == str(origin_pipeline["id"])
            or job_id == origin_job_id
            or current_pipeline["project_id"] != origin_pipeline["project_id"]
            or origin["projectId"] != current_pipeline["project_id"]
            or origin["status"] != origin_job["status"]
            or origin_pipeline.get("status") not in ("failed", "canceled")
            or origin_selection.origin_job_id is not None
        ):
            raise ValueError("Original failed recovery identity differs")

        owner, resources, journal, completion = _validate_resource_records(
            document, records
        )
        workspace = document["workspace"]
        if (
            owner
            != {
                "sourceCommit": origin["sourceCommit"],
                "pipelineId": origin["pipelineId"],
                "jobId": origin["jobId"],
                "parentPod": origin["parentPod"],
                "workspace": {
                    "claim": workspace["claim"],
                    "volume": workspace["volume"],
                },
            }
            or workspace["directory"]
            != DIRECTORY + "/" + origin["pipelineId"] + "-" + origin["jobId"]
            or resources["namespace"] != workspace["namespace"]
            or document["parentPod"]["uid"] == origin["parentPod"]["uid"]
        ):
            raise ValueError("Later-job retained ownership identity differs")
        if resources["sourceSha256"] != source_snapshot_digest(
            api, origin["sourceCommit"]
        ):
            raise ValueError("Original recovery source fingerprint differs")
        _validate_journal(journal, origin, document["pair"])
        worker_pod_uids = {item["uid"] for item in resources["pods"]}
        if (
            document["parentPod"]["uid"] in worker_pod_uids
            or origin["parentPod"]["uid"] in worker_pod_uids
        ):
            raise ValueError("Recovery parent aliases an original worker")
        checkpoint = resources["writerCheckpoint"]
        if origin_selection.parent_loss is not None and checkpoint is None:
            raise ValueError("Controlled parent loss lacks writer checkpoint")
        if checkpoint is not None:
            checkpoint_job = checkpoint["job"]
            checkpoint_pod = checkpoint["pod"]
            if (
                checkpoint["exitCode"] != WRITER_SIGKILL_EXIT
                or checkpoint["journalSha256"] != document["journalSha256"]
                or sum(
                    item["name"] == checkpoint_job["name"]
                    and item["uid"] == checkpoint_job["uid"]
                    and item["role"] == "writer"
                    for item in resources["jobs"]
                )
                != 1
                or sum(
                    item["name"] == checkpoint_pod["name"]
                    and item["uid"] == checkpoint_pod["uid"]
                    and item["jobUid"] == checkpoint_job["uid"]
                    for item in resources["pods"]
                )
                != 1
            ):
                raise ValueError("Controlled parent-loss checkpoint differs")

        cleanup = document["cleanup"]
        quiescence = document["quiescence"]
        if (
            cleanup["remainingResources"] != []
            or any(
                cleanup[key] is not True
                for key in (
                    "complete",
                    "jobsAbsent",
                    "podsAbsent",
                    "secretAbsent",
                    "transientFilesAbsent",
                    "completionRetained",
                    "workspaceUnchanged",
                )
            )
            or any(
                quiescence[key] is not True
                for key in ("parentAbsent", "jobsAbsent", "podsAbsent")
            )
        ):
            raise ValueError("Later-job cleanup or quiescence is incomplete")

        completion_restoration = completion["restoration"]
        _validate_restoration(completion_restoration, journal)
        observed = _validate_restoration(document["restoration"], journal)
        latest_recovery = resources["latestRecovery"]
        if latest_recovery is None:
            raise ValueError("Later-job completion lacks a producer identity")
        producer = {
            "sourceCommit": completion["sourceCommit"],
            "pipelineId": completion["pipelineId"],
            "jobId": completion["jobId"],
            "parentPod": latest_recovery["parentPod"],
        }
        if completion["originJobId"] != origin_job_id or any(
            completion[key] != latest_recovery[key]
            for key in ("sourceCommit", "pipelineId", "jobId")
        ):
            raise ValueError("Later-job completion producer differs")

        previous = document["previousRecovery"]
        current_producer = producer == _identity(document)
        if current_producer:
            if (
                latest_recovery != _identity(document)
                or completion_restoration != document["restoration"]
                or (
                    previous is not None
                    and previous["status"] not in ("failed", "canceled")
                )
            ):
                raise ValueError("Current recovery completion identity differs")
        elif (
            previous is None
            or latest_recovery != _identity(previous)
            or producer != _identity(previous)
        ):
            raise ValueError("Repeated recovery completion identity differs")

        if document["recoveryOutcome"] == "RESTORED":
            if not current_producer or document["restoration"]["writes"] < 1:
                raise ValueError("Restored later-job completion identity differs")
        elif document["recoveryOutcome"] == "NO_OP":
            if observed != "placeholder" or document["restoration"]["writes"] != 0:
                raise ValueError("Later-job NO_OP completion identity differs")
        else:
            raise ValueError("Later-job recovery outcome differs")

        if previous is not None:
            if (
                previous["parentAbsent"] is not True
                or previous["jobId"] in (origin_job_id, job_id)
                or previous["pipelineId"] in (origin["pipelineId"], pipeline_id)
                or previous["parentPod"]["uid"]
                in (
                    origin["parentPod"]["uid"],
                    document["parentPod"]["uid"],
                )
                or previous["parentPod"]["uid"] in worker_pod_uids
            ):
                raise ValueError("Previous recovery identity is not distinct")
            previous_pipeline = _native_pipeline(
                api,
                previous["pipelineId"],
                commit=previous["sourceCommit"],
                ref=ref,
                terminal=True,
            )
            previous_job = _native_job(
                api,
                previous["jobId"],
                pipeline_id=previous["pipelineId"],
                commit=previous["sourceCommit"],
                ref=ref,
                statuses=(previous["status"],),
            )
            previous_selection = RecoverySelection.from_pipeline(
                api, previous["pipelineId"]
            )
            if (
                previous_pipeline["project_id"] != current_pipeline["project_id"]
                or previous_job["status"] != previous["status"]
                or previous_selection.origin_job_id != origin_job_id
                or previous_selection.parent_loss is not None
            ):
                raise ValueError("Previous recovery native identity differs")
    except (
        KeyError,
        TypeError,
        ValueError,
        OSError,
        RuntimeError,
        SchemaError,
        ValidationError,
    ):
        raise IpamError(
            "Later-job IPAM recovery proof is incomplete or inconsistent"
        ) from None
