"""Exercise every cluster book case against one state project and report each.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Final

from scripts.lib.bookkeeper import (
    BOOK_COMMIT_MESSAGE,
    BOOK_DIRECTORY,
    BOOK_SCHEMA_IDS,
    BOOK_SCHEMA_VERSION,
    BookEntry,
    InvocationCase,
    K8sDeployerBookKeeper,
    Operation,
    Result,
    cluster_book,
    recorded_at,
)
from scripts.lib.gitlab_api import decode_json
from scripts.lib.k8s.cluster_state.backend import StateRepository
from scripts.lib.k8s.cluster_state.contracts import (
    STATE_FAILURES,
    StateConflict,
    StateError,
)
from scripts.lib.k8s.cluster_state.lifecycle import project_state_repository

# Entries the run appends, in order; the stored book must hold exactly these.
JOURNEY: Final = (
    (Operation.DEPLOY, Result.STARTED),
    (Operation.DEPLOY, Result.DEPLOYED),
    (Operation.DEPLOY, Result.NOOP),
    (Operation.DEPLOY, Result.FAILED),
    (Operation.DELETE, Result.STARTED),
    (Operation.DELETE, Result.FAILED),
    (Operation.DELETE, Result.DELETED),
)
CASES: Final = (
    "absent-before-write",
    "listed-absent-before-write",
    "deploy-started",
    "deploy-deployed",
    "deploy-noop",
    "repeat-noop-is-no-op",
    "changed-key-conflicts",
    "invalid-entry-refused",
    "stale-commit-conflicts",
    "deploy-failed",
    "deployed-lists-cluster",
    "delete-started",
    "delete-failed",
    "delete-deleted",
    "deleted-not-listed",
    "source-sha-filter",
    "listed-after-write",
    "stored-keys-match-schema",
    "new-commit-per-append",
)
EXIT_FAILED: Final = 1
EXIT_BLOCKED: Final = 2


@dataclass(frozen=True)
class SmokeCase:
    """One checked case and the book file commit observed after it."""

    name: str
    passed: bool
    detail: str
    commit: str | None


def run_book_smoke(
    book: K8sDeployerBookKeeper,
    cluster: str,
    template: BookEntry,
    *,
    now: Callable[[], float] = time.time,
) -> list[SmokeCase]:
    """Run each case in CASES order against one cluster that has no book yet.

    The run stops at the first case that raises an unexpected error, because
    later cases depend on the entries written before them.

    :param book: Bookkeeper bound to the target state project.
    :param cluster: Cluster FQDN whose book file must not exist yet.
    :param template: Entry carrying case, pipeline source and IDs, commit and
        infrastructure ID; operation, result and recordedAt are replaced.
    :param now: UTC clock for recordedAt.
    :returns: Checked cases in order; the last one failed when the run stopped.
    """
    path = book.path(cluster)
    repository = book.repository
    cases: list[SmokeCase] = []
    appended: list[str] = []

    def commit() -> str | None:
        current = repository.read_file(path)
        return None if current is None else current[1]

    def entry(operation: Operation, result: Result, **changes: object) -> BookEntry:
        return replace(
            template,
            operation=operation,
            result=result,
            recorded_at=recorded_at(now()),
            **changes,
        )

    def check(name: str, passed: bool, detail: str) -> bool:
        cases.append(SmokeCase(name, passed, detail, commit()))
        return passed

    def append(name: str, operation: Operation, result: Result) -> bool:
        before = commit()
        entries = book.record(cluster, entry(operation, result))
        after = commit()
        appended.append(str(after))
        return check(
            name,
            [(value.operation, value.result) for value in entries]
            == list(JOURNEY[: len(appended)])
            and after is not None
            and after != before,
            f"entries={len(entries)}",
        )

    def refused(
        name: str, expected: type[StateError], action: Callable[[], object]
    ) -> bool:
        before = commit()
        try:
            action()
        except StateError as error:
            return check(
                name,
                type(error) is expected and commit() == before,
                f"{type(error).__name__}: {error}",
            )
        return check(name, False, "write was accepted")

    try:
        if not check(
            CASES[0],
            book.read(cluster) == [] and repository.read_file(path) is None,
            "book file absent",
        ):
            return cases
        check(CASES[1], path not in repository.list_files(BOOK_DIRECTORY), path)
        for name, (operation, result) in zip(CASES[2:5], JOURNEY[:3], strict=True):
            if not append(name, operation, result):
                return cases
        before = commit()
        entries = book.record(cluster, entry(Operation.DEPLOY, Result.NOOP))
        check(CASES[5], len(entries) == len(appended) and commit() == before, "")
        refused(
            CASES[6],
            StateConflict,
            lambda: book.record(
                cluster,
                entry(
                    Operation.DEPLOY,
                    Result.NOOP,
                    infrastructure_id=str(template.infrastructure_id) + "-changed",
                ),
            ),
        )
        refused(
            CASES[7],
            StateError,
            lambda: book.record(cluster, entry(Operation.DEPLOY, Result.DELETED)),
        )
        current = repository.read_file(path)
        if current is None:
            raise StateError("book file disappeared after appends")
        refused(
            CASES[8],
            StateConflict,
            lambda: repository.commit_file(
                path, current[0] + b"\n", appended[0], BOOK_COMMIT_MESSAGE
            ),
        )
        if not append(CASES[9], *JOURNEY[3]):
            return cases
        check(CASES[10], cluster in book.deployed(), "deploy/noop then deploy/failed")
        for name, (operation, result) in zip(CASES[11:14], JOURNEY[4:], strict=True):
            if not append(name, operation, result):
                return cases
        check(CASES[14], cluster not in book.deployed(), "delete/deleted is last")
        other = "f" * 40 if template.source_sha != "f" * 40 else "e" * 40
        check(
            CASES[15],
            len(book.entries(cluster, source_sha=template.source_sha)) == len(JOURNEY)
            and book.entries(cluster, source_sha=other) == [],
            template.source_sha,
        )
        check(CASES[16], path in repository.list_files(BOOK_DIRECTORY), path)
        check(CASES[17], *stored_keys(book, repository, cluster, template.version))
        check(
            CASES[18],
            len(set(appended)) == len(JOURNEY),
            f"commits={len(set(appended))}",
        )
    except STATE_FAILURES as error:
        cases.append(
            SmokeCase(
                "unexpected-error", False, f"{type(error).__name__}: {error}", None
            )
        )
    return cases


def stored_keys(
    book: K8sDeployerBookKeeper,
    repository: StateRepository,
    cluster: str,
    version: int = BOOK_SCHEMA_VERSION,
) -> tuple[bool, str]:
    """Compare the stored file's keys and version with the recorded journey.

    :param book: Bookkeeper holding the approved schema.
    :param repository: Backend that reads the stored bytes at the state ref.
    :param cluster: Cluster FQDN.
    :param version: Book version selected by this fresh journey's entry source.
    :returns: Whether every key matches, and a short detail.
    """
    current = repository.read_file(book.path(cluster))
    if current is None:
        return False, "book file absent"
    document = decode_json(current[0])
    if not isinstance(document, Mapping):
        return False, "book is not a JSON object"
    definition = book.schema["$defs"]["entry"]
    entries = document.get("entries")
    passed = (
        set(document) == set(book.schema["required"])
        and document.get("$schema") == BOOK_SCHEMA_IDS[version]
        and document.get("schemaVersion") == version
        and document.get("cluster") == cluster
        and isinstance(entries, list)
        and len(entries) == len(JOURNEY)
        and all(
            isinstance(value, Mapping)
            and set(value)
            == set(definition["required"])
            == set(definition["properties"])
            for value in entries
        )
    )
    return passed, f"entries={len(entries) if isinstance(entries, list) else None}"


def _parser() -> argparse.ArgumentParser:
    """Describe the plan and apply modes and every explicit input."""
    parser = argparse.ArgumentParser(
        description=(
            "Summary: Write one synthetic cluster book to a state project and check "
            "every append, no-op, conflict and read-back case. Audience: agent."
        ),
        epilog=(
            "Examples:\n  Plan without access:\n    book_smoke.py --cluster "
            "book-smoke-1a2b3c4d.invalid --source-sha SHA ...\n  Write and check:\n"
            "    book_smoke.py ... --token-file FILE --apply\nOutput: one JSON "
            "report on stdout; diagnostics on stderr. The plan does not validate "
            "entry values; --apply validates them before any API call.\nExit "
            "codes: 0 all cases passed or plan printed; 1 a case failed; 2 blocked "
            "before any write (invalid input, or the cluster already has a book)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--api-origin", required=True, help="GitLab API v4 URL.")
    parser.add_argument(
        "--state-project-id", type=int, required=True, help="State project ID."
    )
    parser.add_argument("--state-ref", required=True, help="State project branch.")
    parser.add_argument("--token-file", type=Path, help="GitLab token file.")
    parser.add_argument("--cluster", required=True, help="Cluster FQDN, no book yet.")
    parser.add_argument("--source-sha", required=True, help="40-hex commit.")
    parser.add_argument(
        "--case",
        required=True,
        choices=list(InvocationCase),
        help="Entry case value written to every entry.",
    )
    parser.add_argument(
        "--pipeline-source",
        required=True,
        help="Entry pipelineSource from a released cluster-book schema.",
    )
    parser.add_argument(
        "--pipeline-id", required=True, help="Entry pipelineID, a GitLab pipeline ID."
    )
    parser.add_argument("--job-id", required=True, help="Entry jobID, a GitLab job ID.")
    parser.add_argument(
        "--infrastructure-id",
        required=True,
        help="Entry infrastructureID, 1 to 64 characters.",
    )
    parser.add_argument("--timeout", type=int, default=300, help="Seconds, total.")
    parser.add_argument(
        "--apply", action="store_true", help="Write; without it print the plan."
    )
    return parser


def main(argv: Sequence[str] | None = None, *, root: Path | None = None) -> int:
    """Print the plan, or run the smoke and print its report.

    :param argv: Command arguments; sys.argv when None.
    :param root: Source checkout holding the schemas; this checkout when None.
    :returns: 0 passed or planned, 1 a case failed, 2 blocked before any case.
    """
    arguments = _parser().parse_args(argv)
    checkout = Path(__file__).resolve().parents[3] if root is None else root
    template = BookEntry(
        operation=Operation.DEPLOY,
        result=Result.STARTED,
        case=InvocationCase(arguments.case),
        pipeline_source=arguments.pipeline_source,
        version=BookEntry.version_for_source(arguments.pipeline_source),
        pipeline_id=arguments.pipeline_id,
        job_id=arguments.job_id,
        source_sha=arguments.source_sha,
        infrastructure_id=arguments.infrastructure_id,
        recorded_at="1970-01-01T00:00:00Z",
    )
    target = {
        "stateProjectID": arguments.state_project_id,
        "stateRef": arguments.state_ref,
        "path": BOOK_DIRECTORY + "/" + arguments.cluster + ".json",
    }
    if not arguments.apply:
        print(json.dumps({"mode": "plan", **target, "cases": list(CASES)}))
        return 0
    try:
        if arguments.token_file is None:
            raise StateError("--apply needs --token-file")
        deadline = time.monotonic() + arguments.timeout
        repository = project_state_repository(
            checkout,
            arguments.api_origin,
            arguments.state_project_id,
            arguments.token_file.read_text(encoding="utf-8").strip(),
            arguments.state_ref,
            deadline,
        )
        book = cluster_book(checkout, repository)
        book.validate(
            {
                "$schema": BOOK_SCHEMA_IDS[template.version],
                "schemaVersion": template.version,
                "cluster": arguments.cluster,
                "entries": [template.to_document()],
            },
            arguments.cluster,
        )
    except STATE_FAILURES as error:
        print(
            "BLOCKER: book smoke inputs are invalid ("
            + type(error).__name__
            + ": "
            + str(error)
            + "). SAFE_NEXT_STEP: fix the named input and run again.",
            file=sys.stderr,
        )
        return EXIT_BLOCKED
    cases = run_book_smoke(book, arguments.cluster, template)
    passed = len(cases) == len(CASES) and all(case.passed for case in cases)
    existing = cases[0].name == CASES[0] and not cases[0].passed
    print(
        json.dumps(
            {
                "mode": "apply",
                **target,
                "sourceSha": arguments.source_sha,
                "passed": passed,
                "cases": [asdict(case) for case in cases],
            }
        )
    )
    if existing:
        print(
            "BLOCKER: " + target["path"] + " already exists; nothing was written. "
            "SAFE_NEXT_STEP: run again with a --cluster name that has no book.",
            file=sys.stderr,
        )
        return EXIT_BLOCKED
    if not passed:
        print(
            "FAILED: a case failed; the report names it and the book keeps the "
            "entries written before it. SAFE_NEXT_STEP: fix the named cause, then "
            "run again with a new --cluster name.",
            file=sys.stderr,
        )
        return EXIT_FAILED
    return 0
