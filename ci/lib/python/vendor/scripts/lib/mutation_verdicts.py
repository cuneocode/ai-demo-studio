"""Reuse unit.mutation verdicts from an earlier passed job on the same commit.

The gate packs mutmut's verdict state, one ``.py.meta`` file per mutated module
plus ``mutmut-stats.json``, and never the working copy: mutmut 3.8 keeps copied
files that already exist and keys mutant files by mtime, so a restored working
copy could be stale. A later job on the same commit, standards revision and
toolbox digest restores only that state; mutmut then rebuilds the working copy
from the checkout, re-hashes every mutated function and re-tests no mutant.
"""

import hashlib
import io
import json
import os
import tarfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from enum import Enum, StrEnum
from pathlib import Path, PurePosixPath
from typing import Final
from urllib.parse import quote, urlencode

from scripts.lib.k8s.cluster_journey import native_job, read_artifact
from scripts.lib.k8s.cluster_state import StateError
from scripts.lib.smoke.smoke_contract import smoke_evidence_path
from scripts.lib.smoke.toolbox_smoke import smoke_record_accepted, validate_smoke_record
from scripts.lib.toolbox.toolbox_manifest import SHA256

from .atomic_file import write_atomically
from .gitlab_api import (
    ARTIFACT_ABSENT,
    GITLAB_READ_ATTEMPTS,
    GitLabApiError,
    GitLabProjectApi,
    GitLabResponseTooLarge,
)

# mutmut 3.8 verdict state inside its working copy: mutmut/stats.py writes the
# statistics file and mutmut/mutation/data.py one meta file per mutated module.
MUTMUT_STATS: Final = "mutmut-stats.json"
MUTMUT_META_SUFFIX: Final = ".py.meta"
RECORD_VERSION: Final = 1
# The statistics file plus at least one meta file.
MIN_ARCHIVE_MEMBERS: Final = 2
# First word of every line the adapter prints for one restore or pack.
CACHE_LINE_PREFIX: Final = "MUTATION-CACHE"
# Adapter exit for a rejected archive, distinct from native_job.EXIT_INVALID;
# automation/lib/core/exit_codes.bash names it K8S_DEPLOYER_EXIT_INVALID_DATA.
EXIT_REJECTED: Final = os.EX_DATAERR
# Reasons pack_verdicts refuses to publish, in the ValueError it raises.
STATE_INCOMPLETE: Final = "mutmut verdict state is incomplete"
STATE_EXCEEDS_BOUND: Final = "mutmut verdict state exceeds the archive bound"
ARCHIVE_EXCEEDS_BOUND: Final = "mutmut verdict archive exceeds its bound"


class LookupOutcome(Enum):
    """Result of one verdict lookup that did not reject an archive."""

    HIT = "hit"
    MISS = "miss"
    LOOKUP_FAILED = "lookup-failed"


class Refusal(StrEnum):
    """Adapter result word for a restore or pack that did not complete.

    A refused restore fails the gate. A refused pack only skips publishing,
    because reuse is optional (automation/lib/ci/unit_mutation.bash).
    """

    REJECTED = "rejected"
    INVALID = "invalid"


class VerdictIntegrityError(RuntimeError):
    """A verified producer's archive failed its digest or member check."""

    def __init__(self, reason: str, *, pipeline_id: int = 0, job_id: int = 0) -> None:
        """Keep the reason and the producer whose artifacts must be removed.

        :param reason: Which check the archive failed.
        :param pipeline_id: Producer pipeline, or 0 before one is known.
        :param job_id: Producer job, or 0 before one is known.
        """
        super().__init__(reason)
        self.reason = reason
        self.pipeline_id = pipeline_id
        self.job_id = job_id


@dataclass(frozen=True, slots=True)
class VerdictIdentity:
    """Exact identity a reused verdict must share with the current job."""

    job: str
    commit: str
    standards_revision: str
    candidate_digest: str


@dataclass(frozen=True, slots=True)
class Lookup:
    """Outcome, inspected candidates and, on a hit, the producing job."""

    outcome: LookupOutcome
    candidates: int
    pipeline_id: int = 0
    job_id: int = 0
    members: int = 0
    size: int = 0


@dataclass(frozen=True, slots=True)
class VerdictRecord:
    """Record a producing job publishes beside its verdict archive.

    The field names are the JSON keys, and the identity fields share their
    names with :class:`VerdictIdentity`.
    """

    version: int
    job: str
    commit: str
    standards_revision: str
    candidate_digest: str
    pipeline_id: int
    job_id: int
    archive_sha256: str
    archive_bytes: int
    members: int

    @property
    def identity(self) -> VerdictIdentity:
        """Return the job, commit, standards revision and toolbox digest."""
        return VerdictIdentity(
            self.job, self.commit, self.standards_revision, self.candidate_digest
        )

    def to_json(self) -> bytes:
        """Encode the record as one JSON object with sorted keys and a newline."""
        return (json.dumps(asdict(self), sort_keys=True) + "\n").encode()

    @classmethod
    def from_json(cls, document: Mapping[str, object]) -> "VerdictRecord | None":
        """Read a record whose every field is present with its declared type.

        :param document: Decoded record; keys that are not fields are ignored.
        :returns: The record, or None when a field is absent or mistyped.
        """
        values: dict[str, object] = {}
        for field in fields(cls):
            value = document.get(field.name)
            if type(value) is not field.type:
                return None
            values[field.name] = value
        return cls(**values)


def _allowed_member(member: tarfile.TarInfo) -> bool:
    """Accept only regular mutmut verdict-state files at normalized paths."""
    path = PurePosixPath(member.name)
    return (
        member.isreg()
        and not path.is_absolute()
        and ".." not in path.parts
        and path.as_posix() == member.name
        and (member.name == MUTMUT_STATS or member.name.endswith(MUTMUT_META_SUFFIX))
    )


def _portable(member: tarfile.TarInfo) -> tarfile.TarInfo:
    """Drop ownership so the archive carries only paths, modes and bytes."""
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    member.mode = 0o644
    return member


def pack_verdicts(
    workdir: Path,
    archive: Path,
    record: Path,
    identity: VerdictIdentity,
    *,
    pipeline_id: int,
    job_id: int,
    max_bytes: int,
) -> tuple[int, int]:
    """Write the verdict-state archive and its record next to the job reports.

    :param workdir: mutmut working copy holding the finished verdict state.
    :param archive: Destination tar file in the published report directory.
    :param record: Destination JSON record in the same directory.
    :param identity: Commit, standards revision and toolbox digest of this job.
    :param pipeline_id: Native pipeline that produced the verdicts.
    :param job_id: Native job that produced the verdicts.
    :param max_bytes: Largest archive a later lookup downloads; a larger one is
        never published.
    :returns: Member count and archive size in bytes.
    :raises ValueError: The statistics file or every meta file is missing, or
        the archive would exceed ``max_bytes``.
    :raises OSError: The archive or record cannot be written.
    """
    stats = workdir / MUTMUT_STATS
    metas = sorted(workdir.rglob("*" + MUTMUT_META_SUFFIX))
    members = [stats, *metas]
    if len(members) < MIN_ARCHIVE_MEMBERS or any(
        path.is_symlink() or not path.is_file() for path in members
    ):
        raise ValueError(STATE_INCOMPLETE)
    # The archive is at least as large as its members' bytes.
    if sum(path.stat().st_size for path in members) > max_bytes:
        raise ValueError(STATE_EXCEEDS_BOUND)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as bundle:
        for path in members:
            bundle.add(
                path,
                arcname=path.relative_to(workdir).as_posix(),
                recursive=False,
                filter=_portable,
            )
    payload = buffer.getvalue()
    if len(payload) > max_bytes:
        raise ValueError(ARCHIVE_EXCEEDS_BOUND)
    document = VerdictRecord(
        version=RECORD_VERSION,
        **asdict(identity),
        pipeline_id=pipeline_id,
        job_id=job_id,
        archive_sha256=hashlib.sha256(payload).hexdigest(),
        archive_bytes=len(payload),
        members=len(members),
    )
    # Archive first: an archive without its record is a miss for a later job,
    # while a record that names a different archive is rejected.
    write_atomically(archive, payload)
    write_atomically(record, document.to_json())
    return len(members), len(payload)


def _recorded_archive(
    record: Mapping[str, object],
    identity: VerdictIdentity,
    *,
    pipeline_id: int,
    job_id: int,
    max_bytes: int,
) -> VerdictRecord | None:
    """Return the record when it names this exact producer and a usable archive."""
    parsed = VerdictRecord.from_json(record)
    if (
        parsed is None
        or parsed.version != RECORD_VERSION
        or parsed.identity != identity
        or (parsed.pipeline_id, parsed.job_id) != (pipeline_id, job_id)
        or SHA256.fullmatch(parsed.archive_sha256) is None
        or not 0 < parsed.archive_bytes <= max_bytes
        or parsed.members < MIN_ARCHIVE_MEMBERS
    ):
        return None
    return parsed


def _passed_producer(
    api: GitLabProjectApi,
    pipeline_id: int,
    identity: VerdictIdentity,
    record_artifact: str,
    *,
    max_bytes: int,
    deadline: float,
) -> VerdictRecord | None:
    """Verify one earlier pipeline's job, evidence and verdict record."""
    job = native_job(api, pipeline_id, identity.job, identity.commit, deadline)
    job_id = job["id"]
    receipt = validate_smoke_record(
        read_artifact(api, job_id, smoke_evidence_path(identity.job), deadline)
    )
    expected = {
        "job": identity.job,
        "commit": identity.commit,
        "standards_revision": identity.standards_revision,
        "candidate_digest": identity.candidate_digest,
        "pipeline_id": str(pipeline_id),
        "job_id": str(job_id),
    }
    if not smoke_record_accepted(receipt) or any(
        receipt[key] != value for key, value in expected.items()
    ):
        return None
    record = read_artifact(api, job_id, record_artifact, deadline)
    return _recorded_archive(
        record,
        identity,
        pipeline_id=pipeline_id,
        job_id=job_id,
        max_bytes=max_bytes,
    )


def _download(
    api: GitLabProjectApi,
    archive: VerdictRecord,
    archive_artifact: str,
    *,
    max_bytes: int,
    deadline: float,
) -> bytes:
    """Download a verified producer's archive within ``max_bytes``.

    :param api: Client for the current GitLab project.
    :param archive: Producer and recorded size, already at most ``max_bytes``.
    :param archive_artifact: Project-relative path of the producer's archive.
    :param max_bytes: Largest archive this lookup downloads.
    :param deadline: Absolute monotonic limit shared by every GitLab read.
    :returns: The archive bytes.
    :raises VerdictIntegrityError: The body exceeds ``max_bytes``, so it
        differs from its record.
    :raises GitLabApiError: The read itself failed.
    """
    artifact = quote(archive_artifact, safe="/")
    try:
        return api.raw_get(
            f"/jobs/{archive.job_id}/artifacts/{artifact}",
            deadline=deadline,
            max_attempts=GITLAB_READ_ATTEMPTS,
            response_limit=max_bytes,
        )
    except GitLabResponseTooLarge:
        raise VerdictIntegrityError(
            "verdict archive is larger than its record",
            pipeline_id=archive.pipeline_id,
            job_id=archive.job_id,
        ) from None


def _extract(payload: bytes, workdir: Path) -> int:
    """Validate every member, then extract the verdict state into ``workdir``."""
    try:
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as bundle:
            members = bundle.getmembers()
            names = [member.name for member in members]
            if (
                MUTMUT_STATS not in names
                or len(names) < MIN_ARCHIVE_MEMBERS
                or len(set(names)) != len(names)
                or not all(_allowed_member(member) for member in members)
            ):
                raise VerdictIntegrityError(
                    "verdict archive holds files other than mutmut verdict state"
                )
            workdir.mkdir()
            bundle.extractall(workdir, members=members, filter="data")
    except tarfile.TarError:
        raise VerdictIntegrityError("verdict archive is not a readable tar") from None
    return len(members)


def _earlier_pipelines(
    api: GitLabProjectApi,
    commit: str,
    pipeline_id: int,
    history: int,
    deadline: float,
) -> list[int]:
    """List at most ``history`` earlier pipelines on ``commit``, newest first.

    Every page is read, so the current pipeline and any later one on the same
    commit never take one of the ``history`` places.
    """
    query = urlencode({"sha": commit, "order_by": "id", "sort": "desc"})
    rows = api.collection(
        "/pipelines?" + query, deadline=deadline, max_attempts=GITLAB_READ_ATTEMPTS
    )
    earlier = {
        candidate
        for row in rows
        if row.get("sha") == commit
        and type(candidate := row.get("id")) is int
        and 0 < candidate < pipeline_id
    }
    return sorted(earlier, reverse=True)[:history]


def restore_verdicts(
    api: GitLabProjectApi,
    identity: VerdictIdentity,
    *,
    pipeline_id: int,
    history: int,
    archive_artifact: str,
    record_artifact: str,
    workdir: Path,
    max_bytes: int,
    deadline: float,
) -> Lookup:
    """Restore verdict state from the newest earlier passed job on this commit.

    A missing, unpassed, expired or differently identified candidate is
    skipped; a read failure ends the lookup. Either way the caller runs every
    mutant, exactly as without reuse.

    :param api: Client for the current GitLab project.
    :param identity: Job, commit, standards revision and toolbox digest to match.
    :param pipeline_id: Current pipeline; only lower pipeline IDs are inspected.
    :param history: Maximum earlier pipelines on the commit to inspect.
    :param archive_artifact: Project-relative path of the producer's archive.
    :param record_artifact: Project-relative path of the producer's record.
    :param workdir: Absent mutmut working copy that receives the state on a hit.
    :param max_bytes: Largest archive this lookup downloads.
    :param deadline: Absolute monotonic limit shared by every GitLab read.
    :returns: The lookup outcome and, on a hit, the producing job.
    :raises ValueError: The working copy already exists.
    :raises VerdictIntegrityError: A verified producer's archive is not exact.
    """
    if workdir.exists() or workdir.is_symlink():
        raise ValueError("mutmut working copy already exists")
    try:
        candidates = _earlier_pipelines(
            api, identity.commit, pipeline_id, history, deadline
        )
    except GitLabApiError:
        return Lookup(LookupOutcome.LOOKUP_FAILED, 0)
    for candidate in candidates:
        try:
            archive = _passed_producer(
                api,
                candidate,
                identity,
                record_artifact,
                max_bytes=max_bytes,
                deadline=deadline,
            )
            if archive is None:
                continue
            payload = _download(
                api, archive, archive_artifact, max_bytes=max_bytes, deadline=deadline
            )
        except GitLabApiError as error:
            if error.status_code in ARTIFACT_ABSENT:
                continue
            return Lookup(LookupOutcome.LOOKUP_FAILED, len(candidates))
        except (KeyError, StateError, TypeError, ValueError):
            continue
        if (
            len(payload) != archive.archive_bytes
            or hashlib.sha256(payload).hexdigest() != archive.archive_sha256
        ):
            raise VerdictIntegrityError(
                "verdict archive differs from its record",
                pipeline_id=archive.pipeline_id,
                job_id=archive.job_id,
            )
        try:
            members = _extract(payload, workdir)
        except VerdictIntegrityError as error:
            raise VerdictIntegrityError(
                error.reason, pipeline_id=archive.pipeline_id, job_id=archive.job_id
            ) from None
        return Lookup(
            LookupOutcome.HIT,
            len(candidates),
            pipeline_id=archive.pipeline_id,
            job_id=archive.job_id,
            members=members,
            size=archive.archive_bytes,
        )
    return Lookup(LookupOutcome.MISS, len(candidates))
