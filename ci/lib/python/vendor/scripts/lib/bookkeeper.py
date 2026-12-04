"""Record what we deployed and deleted: one state-project file per cluster name.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Final, TypeVar

from jsonschema import Draft202012Validator

from scripts.lib.k8s.cluster_state.backend import (
    StateRepository,
    validated_cluster_name,
)
from scripts.lib.k8s.cluster_state.contracts import (
    STATE_FAILURES,
    ClusterSmokeError,
    StateConflict,
    StateError,
)
from scripts.lib.ocp.installer_observation import COLLECTOR_REQUESTS
from scripts.lib.smoke.cluster_smoke import (
    BRANCH_CREATED,
    BRANCH_NOOP,
    COLLECTOR_OBSERVATIONS,
    RETAINED_IDENTITY,
    _receipt,
    installer_create_completed,
)
from scripts.lib.smoke.smoke_contract import (
    CLI_ORIGIN,
    PIPELINE_SOURCE,
    REQUEST_ORIGIN,
    PipelineSource,
    deployment_requested,
)

from .deployment_spec import load_schema
from .gitlab_api import decode_json
from .project_config import required_env

BOOK_DIRECTORY: Final = "book"
BOOK_SCHEMA: Final = "schemas/cluster-book-v1.schema.json"
BOOK_SCHEMA_ID: Final = "urn:k8s-deployer:cluster-book:1"
BOOK_SCHEMA_VERSION: Final = 1
ENTRY_VERSION: Final = 1
BOOK_V2_SCHEMA: Final = "schemas/cluster-book-v2.schema.json"
BOOK_V2_SCHEMA_ID: Final = "urn:k8s-deployer:cluster-book:2"
BOOK_V2_VERSION: Final = 2
BOOK_SCHEMA_IDS: Final = {
    BOOK_SCHEMA_VERSION: BOOK_SCHEMA_ID,
    BOOK_V2_VERSION: BOOK_V2_SCHEMA_ID,
}
BOOK_COMMIT_MESSAGE: Final = "Record cluster book entry"
# Errors a failed delete raises from the destroy body; each records delete/failed.
DESTROY_FAILURES: Final = (OSError, RuntimeError, ValueError, TypeError, KeyError)
# Errors a best-effort write raises while the original error is re-raised.
WRITE_FAILURES: Final = (OSError, RuntimeError, ValueError)
Saved = TypeVar("Saved")


class Operation(StrEnum):
    """Name the two lifecycle operations the book records."""

    DEPLOY = "deploy"
    DELETE = "delete"


class Result(StrEnum):
    """Name each recorded outcome; cluster-book-v1 limits them per operation."""

    STARTED = "started"
    DEPLOYED = "deployed"
    NOOP = "noop"
    DELETED = "deleted"
    FAILED = "failed"


class InvocationCase(StrEnum):
    """Name how the pipeline that wrote an entry was started."""

    CLI = "cli"
    API = "api"
    SMOKE = "smoke"


@dataclass(frozen=True, slots=True)
class BookEntry:
    """One deploy or delete step for one cluster, bound to its CI job and commit."""

    operation: Operation
    result: Result
    case: InvocationCase
    pipeline_source: str
    pipeline_id: str
    job_id: str
    source_sha: str
    infrastructure_id: str | None
    recorded_at: str
    version: int = ENTRY_VERSION

    @staticmethod
    def version_for_source(pipeline_source: str) -> int:
        """Choose the earliest released entry format that records this source."""
        if pipeline_source == PipelineSource.PARENT_PIPELINE:
            return BOOK_V2_VERSION
        return ENTRY_VERSION

    @property
    def key(self) -> tuple[str, str, str, str]:
        """Return the identity that appears at most once in one cluster book.

        :returns: Pipeline ID, job ID, operation and result.
        """
        return (self.pipeline_id, self.job_id, self.operation, self.result)

    def to_document(self) -> dict[str, object]:
        """Return the cluster-book-v1 entry object.

        :returns: Entry keys exactly as cluster-book-v1 declares them.
        """
        return {
            "version": self.version,
            "operation": str(self.operation),
            "result": str(self.result),
            "case": str(self.case),
            "pipelineSource": self.pipeline_source,
            "pipelineID": self.pipeline_id,
            "jobID": self.job_id,
            "sourceSha": self.source_sha,
            "infrastructureID": self.infrastructure_id,
            "recordedAt": self.recorded_at,
        }

    @classmethod
    def from_document(cls, document: Mapping[str, object]) -> BookEntry:
        """Build an entry from one schema-validated entry object.

        :param document: Entry object already validated against cluster-book-v1.
        :returns: The same entry as a typed value.
        :raises KeyError: A required key is absent.
        :raises ValueError: An enum value is unknown.
        """
        infrastructure = document["infrastructureID"]
        return cls(
            operation=Operation(str(document["operation"])),
            result=Result(str(document["result"])),
            case=InvocationCase(str(document["case"])),
            pipeline_source=str(document["pipelineSource"]),
            pipeline_id=str(document["pipelineID"]),
            job_id=str(document["jobID"]),
            source_sha=str(document["sourceSha"]),
            infrastructure_id=None if infrastructure is None else str(infrastructure),
            recorded_at=str(document["recordedAt"]),
            version=int(str(document["version"])),
        )


def is_deployed(entries: list[BookEntry]) -> bool:
    """Report whether the latest finished operation left the cluster deployed.

    :param entries: One cluster's entries in recorded order.
    :returns: True after deploy/deployed or deploy/noop with no later delete/deleted.
    """
    deployed = False
    for entry in entries:
        if entry.operation == Operation.DEPLOY and entry.result in (
            Result.DEPLOYED,
            Result.NOOP,
        ):
            deployed = True
        elif entry.operation == Operation.DELETE and entry.result == Result.DELETED:
            deployed = False
    return deployed


def in_service(entries: list[BookEntry]) -> bool:
    """Report whether the cluster is deployed and nobody has asked to delete it.

    A delete that started or failed still asked for removal, so what it left
    is dangling; scripts/lib/dangling_objects.py keeps only in-service clusters.

    :param entries: One cluster's entries in recorded order.
    :returns: True after deploy/deployed or deploy/noop with no later delete
        entry of any result.
    """
    serving = False
    for entry in entries:
        if entry.operation == Operation.DEPLOY and entry.result in (
            Result.DEPLOYED,
            Result.NOOP,
        ):
            serving = True
        elif entry.operation == Operation.DELETE:
            serving = False
    return serving


def unrecorded_install(entries: list[BookEntry]) -> bool:
    """Report whether an install attempt left objects no recorded ID names.

    Such an attempt is the only case in which scripts/lib/dangling_objects.py
    may match a Prism object by the cluster's installer base.

    :param entries: One cluster's entries in recorded order.
    :returns: True when a deploy/started entry's pipeline recorded no
        infrastructure ID and no delete/deleted entry follows it.
    """
    for index, entry in enumerate(entries):
        if entry.operation != Operation.DEPLOY or entry.result != Result.STARTED:
            continue
        if any(
            other.pipeline_id == entry.pipeline_id and other.infrastructure_id
            for other in entries
        ):
            continue
        if any(
            later.operation == Operation.DELETE and later.result == Result.DELETED
            for later in entries[index + 1 :]
        ):
            continue
        return True
    return False


class K8sDeployerBookKeeper:
    """Record what we deployed and deleted: one state-project file per cluster name.

    Each file is book/<cluster FQDN>.json and must match its declared schema. Entries
    are only appended; an entry with an existing key is a no-op when only its
    recordedAt differs and a conflict otherwise.
    """

    def __init__(
        self,
        repository: StateRepository,
        schema: Mapping[str, object],
        schema_v2: Mapping[str, object] | None = None,
    ) -> None:
        """Bind the book to the state project and the approved schema.

        :param repository: State backend bound to the state project and its ref.
        :param schema: Loaded schemas/cluster-book-v1.schema.json.
        :param schema_v2: Second release from the same checkout, when supplied.
        :raises StateError: The schema is another document or date-time checking
            is unavailable in this jsonschema installation.
        """
        if schema.get("$id") != BOOK_SCHEMA_ID:
            raise StateError("cluster book schema identity differs")
        if schema_v2 is not None and schema_v2.get("$id") != BOOK_V2_SCHEMA_ID:
            raise StateError("cluster book schema identity differs")
        format_checker = Draft202012Validator.FORMAT_CHECKER
        if "date-time" not in format_checker.checkers:
            raise StateError("cluster book date-time format checking is unavailable")
        self.repository = repository
        self.schema = schema
        self._validators = {
            candidate["$id"]: Draft202012Validator(
                candidate, format_checker=format_checker
            )
            for candidate in (schema, schema_v2)
            if candidate is not None
        }

    @staticmethod
    def path(cluster: str) -> str:
        """Return the repository path of one cluster book.

        :param cluster: Cluster FQDN.
        :returns: book/<cluster>.json.
        :raises StateError: The name is not safe as one path segment.
        """
        return BOOK_DIRECTORY + "/" + validated_cluster_name(cluster) + ".json"

    def validate(self, document: object, cluster: str) -> dict[str, object]:
        """Validate the named cluster's complete book against its declared release.

        :param document: Decoded book document.
        :param cluster: Cluster FQDN the document must name.
        :returns: The same document.
        :raises StateError: Any key, value or format differs from the selected schema,
            or the document names another cluster.
        """
        schema_id = document.get("$schema") if isinstance(document, dict) else None
        validator = (
            self._validators.get(schema_id) if isinstance(schema_id, str) else None
        )
        if validator is None or not validator.is_valid(document):
            raise StateError("cluster book document does not match a supported schema")
        if document["cluster"] != cluster:
            raise StateError("cluster book names another cluster")
        return document

    def _decoded(self, raw: bytes, cluster: str) -> dict[str, object]:
        """Decode and validate stored book bytes."""
        try:
            document = decode_json(raw)
        except STATE_FAILURES:
            raise StateError("cluster book is not valid JSON") from None
        return self.validate(document, cluster)

    @staticmethod
    def _entries(document: Mapping[str, object]) -> list[BookEntry]:
        """Return the typed entries of a validated document."""
        return [
            BookEntry.from_document(value)
            for value in K8sDeployerBookKeeper._entry_documents(document)
            if isinstance(value, Mapping)
        ]

    @staticmethod
    def _entry_documents(document: Mapping[str, object]) -> list[object]:
        """Return the raw entry objects of a validated document."""
        values = document["entries"]
        if not isinstance(values, list):
            raise StateError("cluster book entries are not a list")
        return list(values)

    def read(self, cluster: str) -> list[BookEntry]:
        """Read one cluster's entries in recorded order.

        :param cluster: Cluster FQDN.
        :returns: Entries, or an empty list when the cluster has no book.
        :raises StateError: The stored book or its read-back is invalid.
        """
        return self.read_with_revision(cluster)[1]

    def read_with_revision(self, cluster: str) -> tuple[str | None, list[BookEntry]]:
        """Return the book's last commit with the entries decoded from that file."""
        current = self.repository.read_file(self.path(cluster))
        if current is None:
            return None, []
        return current[1], self._entries(self._decoded(current[0], cluster))

    def entries(
        self, cluster: str, *, source_sha: str | None = None
    ) -> list[BookEntry]:
        """Read one cluster's entries, optionally only those for one commit.

        :param cluster: Cluster FQDN.
        :param source_sha: Exact source commit to keep, or None for all entries.
        :returns: Matching entries in recorded order.
        :raises StateError: The stored book or its read-back is invalid.
        """
        return [
            entry
            for entry in self.read(cluster)
            if source_sha is None or entry.source_sha == source_sha
        ]

    def record(self, cluster: str, entry: BookEntry) -> list[BookEntry]:
        """Append one entry to the cluster's book and read the book back.

        :param cluster: Cluster FQDN.
        :param entry: New entry.
        :returns: All entries after the write, or unchanged entries for a no-op.
        :raises StateConflict: The key exists with other values, or the file
            changed between read and commit.
        :raises StateError: The result would not match the book's release, or the
            commit or read-back cannot be proven.
        """
        path = self.path(cluster)
        current = self.repository.read_file(path)
        if current is None:
            document: dict[str, object] = {
                "$schema": BOOK_SCHEMA_ID,
                "schemaVersion": BOOK_SCHEMA_VERSION,
                "cluster": cluster,
                "entries": [],
            }
            expected: str | None = None
        else:
            document = self._decoded(current[0], cluster)
            expected = current[1]
        desired = entry.to_document()
        for existing in self._entries(document):
            if existing.key != entry.key:
                continue
            recorded = existing.to_document()
            if {**recorded, "recordedAt": None} == {**desired, "recordedAt": None}:
                return self._entries(document)
            raise StateConflict("cluster book entry would replace a recorded entry")
        if entry.pipeline_source == PipelineSource.PARENT_PIPELINE:
            document["$schema"] = BOOK_V2_SCHEMA_ID
            document["schemaVersion"] = BOOK_V2_VERSION
        document["entries"] = [*self._entry_documents(document), desired]
        self.validate(document, cluster)
        if current is None:
            content = (json.dumps(document, indent=2) + "\n").encode("utf-8")
        else:
            content = _append_book_entry(current[0], document, desired)
        raw, _commit = self.repository.commit_file(
            path, content, expected, BOOK_COMMIT_MESSAGE
        )
        return self._entries(self._decoded(raw, cluster))

    def snapshot(self) -> dict[str, list[BookEntry]]:
        """Read all cluster books from the same immutable state revision.

        :returns: Validated entries by cluster FQDN.
        :raises StateError: The scan is incomplete or a cluster book is invalid.
        """
        return dict(self._iter_books())

    def snapshot_with_revision(self) -> tuple[str | None, dict[str, list[BookEntry]]]:
        """Return the immutable commit and validated contents used for recovery."""
        revision, files = self.repository.pin_directory(BOOK_DIRECTORY)
        return revision, dict(self._iter_books(files))

    def _iter_books(
        self, files: Iterator[tuple[str, bytes]] | None = None
    ) -> Iterator[tuple[str, list[BookEntry]]]:
        """Yield one decoded cluster history from the pinned book directory.

        :param files: Already pinned file stream when the revision is reported.
        :yields: Validated cluster FQDN and its entries in recorded order.
        :raises StateError: The scan is incomplete or a cluster book is invalid.
        """
        if files is None:
            files = self.repository.iter_directory(BOOK_DIRECTORY)
        for path, raw in files:
            cluster = path.removeprefix(BOOK_DIRECTORY + "/").removesuffix(".json")
            if self.path(cluster) != path:
                raise StateError("cluster book file name differs from its cluster")
            yield cluster, self._entries(self._decoded(raw, cluster))
            del raw

    def deployed(self) -> list[str]:
        """List clusters that the complete book snapshot shows as deployed.

        :returns: Sorted cluster FQDNs for which is_deployed holds.
        :raises StateError: The book snapshot or an individual document is invalid.
        """
        deployed = []
        for cluster, entries in self._iter_books():
            if is_deployed(entries):
                deployed.append(cluster)
            # Release the decoded history before fetching the next book.
            del entries
        return sorted(deployed)


def _append_book_entry(
    raw: bytes, book: Mapping[str, object], entry: Mapping[str, object]
) -> bytes:
    """Append to the validated original array while preserving each earlier entry's bytes."""
    text = raw.decode("utf-8")
    decoder = json.JSONDecoder()
    cursor = text.index("{") + 1
    edits: list[tuple[int, int, str]] = []
    for _ in book:
        key, key_end = decoder.raw_decode(text, text.index('"', cursor))
        colon = text.index(":", key_end)
        start = colon + 1
        while text[start].isspace():
            start += 1
        value, cursor = decoder.raw_decode(text, start)
        if key == "entries":
            end = cursor - 1
            while text[end - 1].isspace():
                end -= 1
            appended = json.dumps(entry, indent=2).replace("\n", "\n    ")
            edits.append((end, end, ",\n    " + appended))
        elif key in ("$schema", "schemaVersion") and value != book[key]:
            edits.append((start, cursor, json.dumps(book[key])))
    for start, end, replacement in reversed(edits):
        text = text[:start] + replacement + text[end:]
    return text.encode("utf-8")


def cluster_book(root: Path, repository: StateRepository) -> K8sDeployerBookKeeper:
    """Bind a bookkeeper to both schema releases in the producer's checkout.

    :param root: Exact source checkout.
    :param repository: State backend bound to the state project and its ref.
    :returns: Bookkeeper for that state project.
    :raises StateError: The schema identity or format checking is unavailable.
    """
    return K8sDeployerBookKeeper(
        repository, load_schema(root / BOOK_SCHEMA), load_schema(root / BOOK_V2_SCHEMA)
    )


def invocation_case(environment: Mapping[str, str]) -> InvocationCase:
    """Classify how the current pipeline was started.

    :param environment: Native CI environment of the recording job.
    :returns: smoke for code validation, cli when ./k8s-deployer dispatched the
        request, otherwise api.
    """
    if not deployment_requested(environment):
        return InvocationCase.SMOKE
    if environment.get(REQUEST_ORIGIN) == CLI_ORIGIN:
        return InvocationCase.CLI
    return InvocationCase.API


def retained_infrastructure_id(installation_dir: Path) -> str | None:
    """Read the infrastructure ID bound in selected-infrastructure.json.

    :param installation_dir: Original installer directory on the retained volume.
    :returns: The bound ID, or None before the installer bound one.
    """
    try:
        value = _receipt(installation_dir / RETAINED_IDENTITY).get("infrastructureID")
    except STATE_FAILURES:
        return None
    return value if isinstance(value, str) and value else None


def recorded_at(seconds: float) -> str:
    """Format a UTC epoch time as the recordedAt RFC 3339 text.

    :param seconds: Seconds since the epoch.
    :returns: For example ``2030-01-01T00:00:00Z``.
    """
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def book_entry(
    environment: Mapping[str, str],
    source_sha: str,
    operation: Operation,
    result: Result,
    installation_dir: Path,
    *,
    now: Callable[[], float] = time.time,
) -> BookEntry:
    """Build one entry for the current CI job.

    :param environment: Native CI environment of the recording job.
    :param source_sha: Exact source commit of the request.
    :param operation: deploy or delete.
    :param result: Outcome being recorded.
    :param installation_dir: Original installer directory on the retained volume.
    :param now: UTC clock for recordedAt.
    :returns: Entry bound to CI_PIPELINE_ID, CI_JOB_ID and CI_PIPELINE_SOURCE.
    :raises ValueError: A required CI variable is missing.
    """
    pipeline_source = required_env(environment, PIPELINE_SOURCE)
    return BookEntry(
        operation=operation,
        result=result,
        case=invocation_case(environment),
        pipeline_source=pipeline_source,
        pipeline_id=required_env(environment, "CI_PIPELINE_ID"),
        job_id=required_env(environment, "CI_JOB_ID"),
        source_sha=source_sha,
        infrastructure_id=retained_infrastructure_id(installation_dir),
        recorded_at=recorded_at(now()),
        version=BookEntry.version_for_source(pipeline_source),
    )


def entry_factory(
    environment: Mapping[str, str],
    source_sha: str,
    operation: Operation,
    installation_dir: Path,
) -> Callable[[Result], BookEntry]:
    """Bind book_entry to one job, commit, operation and installer directory.

    :param environment: Native CI environment of the recording job.
    :param source_sha: Exact source commit of the request.
    :param operation: deploy or delete.
    :param installation_dir: Original installer directory on the retained volume.
    :returns: Function that builds the entry for one result at call time.
    """

    def entry_for(result: Result) -> BookEntry:
        """Build the entry for one result with the current time."""
        return book_entry(environment, source_sha, operation, result, installation_dir)

    return entry_for


def create_results(operations: Path) -> list[Result]:
    """Map the collector's initial and repeat requests to book results.

    :param operations: run_cluster_smokes output directory after it returned.
    :returns: deployed or noop for the initial request, then noop for the repeat.
    :raises StateError: An observations file is missing or names another branch.
    """
    results = []
    for request in COLLECTOR_REQUESTS:
        try:
            branch = _receipt(operations / request / COLLECTOR_OBSERVATIONS).get(
                "branch"
            )
        except STATE_FAILURES:
            raise StateError("collector observations are unavailable") from None
        if branch == BRANCH_CREATED and request == COLLECTOR_REQUESTS[0]:
            results.append(Result.DEPLOYED)
        elif branch == BRANCH_NOOP:
            results.append(Result.NOOP)
        else:
            raise StateError("collector observations name an unexpected branch")
    return results


def record_deploy_failure(
    book: K8sDeployerBookKeeper,
    cluster: str,
    entry_for: Callable[[Result], BookEntry],
    installation_dir: Path,
    run_id: str,
) -> None:
    """Record a failed create, including the install when the installer finished.

    :param book: Bookkeeper for the state project.
    :param cluster: Cluster FQDN.
    :param entry_for: Builds a deploy entry for one result in the current job.
    :param installation_dir: Original installer directory on the retained volume.
    :param run_id: Run identity passed to install_cluster.sh as --run-id.
    :raises StateConflict: A recorded entry has other values.
    :raises StateError: The book write or read-back cannot be proven.
    """
    if installer_create_completed(installation_dir, run_id):
        book.record(cluster, entry_for(Result.DEPLOYED))
    book.record(cluster, entry_for(Result.FAILED))


def print_not_stored(subject: str, failure: BaseException) -> None:
    """Report a best-effort write that failed while the original error is raised.

    :param subject: What was not stored, for example ``cluster book entry``.
    :param failure: The write failure; StateError text carries no secrets.
    """
    print(
        "LIFECYCLE: "
        + subject
        + " was not stored ("
        + type(failure).__name__
        + ": "
        + str(failure)
        + ")",
        flush=True,
    )


def record_create(
    book: K8sDeployerBookKeeper,
    cluster: str,
    entry_for: Callable[[Result], BookEntry],
    *,
    install: Callable[[], object],
    retain: Callable[[], object],
    store: Callable[[], Saved],
    operations: Path,
    installation_dir: Path,
    run_id: str,
) -> Saved:
    """Run cluster.install between deploy entries and keep its original failure.

    Writes deploy/started before install. When install raises ClusterSmokeError,
    retain runs first, then record_deploy_failure, and the original error is
    re-raised; a failure of either write is printed, not raised. After install
    returns, store runs before the deployed or noop entries.

    :param book: Bookkeeper for the state project.
    :param cluster: Cluster FQDN.
    :param entry_for: Builds a deploy entry for one result in the current job.
    :param install: Runs run_cluster_smokes for this request.
    :param retain: Keeps the kubeconfig when only later checks failed.
    :param store: Stores the verified cluster credentials.
    :param operations: run_cluster_smokes output directory.
    :param installation_dir: Original installer directory on the retained volume.
    :param run_id: Run identity passed to install_cluster.sh as --run-id.
    :returns: What store returned.
    :raises ClusterSmokeError: install failed; the book records the failure.
    :raises StateConflict: A recorded entry has other values.
    :raises StateError: A book write or the collector observations cannot be proven.
    """
    book.record(cluster, entry_for(Result.STARTED))
    try:
        install()
    except ClusterSmokeError:
        # A signal skips this; a later create that passes verification stores it.
        try:
            retain()
        except (OSError, RuntimeError) as retention:
            print_not_stored("installed kubeconfig", retention)
        try:
            record_deploy_failure(book, cluster, entry_for, installation_dir, run_id)
        except WRITE_FAILURES as failure:
            print_not_stored("cluster book entry", failure)
        raise
    saved = store()
    for result in create_results(operations):
        book.record(cluster, entry_for(result))
    return saved


def record_destroy(
    book: K8sDeployerBookKeeper,
    cluster: str,
    entry_for: Callable[[Result], BookEntry],
    destroy: Callable[[], object],
) -> None:
    """Run cluster.destroy between delete entries and keep its original failure.

    :param book: Bookkeeper for the state project.
    :param cluster: Cluster FQDN.
    :param entry_for: Builds a delete entry for one result in the current job.
    :param destroy: Runs the official destroy and publishes the absence proof.
    :raises OSError, RuntimeError, ValueError, TypeError, KeyError: destroy failed
        (DESTROY_FAILURES); the book records delete/failed and the original error
        is re-raised unchanged.
    :raises StateConflict: A recorded entry has other values.
    :raises StateError: A book write cannot be proven.
    """
    book.record(cluster, entry_for(Result.STARTED))
    try:
        destroy()
    except DESTROY_FAILURES:
        try:
            book.record(cluster, entry_for(Result.FAILED))
        except WRITE_FAILURES as failure:
            print_not_stored("cluster book entry", failure)
        raise
    book.record(cluster, entry_for(Result.DELETED))
