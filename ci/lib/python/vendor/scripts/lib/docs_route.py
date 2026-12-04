"""Select the merge request validation route from the exact candidate diff.

The approved route is described in
docs/exec-plans/active/recovery-and-smoke-selection.md#markdown-only-merge-validation.
A same-project detached merge request that targets the default branch takes
the Markdown route only when every changed path, on both sides of every change,
is a regular Markdown document under docs/ or the root README.md, and at least
one changed document remains to lint. Every other merge request takes the full
code route. A diff that cannot be read completely fails the selection.

mr.route in .gitlab-ci.yml calls write_plan; docs.required in
.gitlab/ci/docs.yml calls verify_local and make_docs_smoke_record.
"""

import json
import shutil
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol

from scripts.lib.smoke.smoke_contract import (
    COMMIT_SHA,
    DEFAULT_BRANCH,
    DOCS_REQUIRED_JOB,
    JOB_ID,
    JOB_NAME,
    MERGE_REQUEST_DIFF_BASE,
    MERGE_REQUEST_EVENT_TYPE,
    MERGE_REQUEST_IID,
    MERGE_REQUEST_RULE,
    PARENT_PIPELINE_RULE,
    PIPELINE_ID,
    PIPELINE_SOURCE,
    PROJECT_ID,
    PipelineSource,
)
from scripts.lib.smoke.toolbox_smoke import (
    _standards_revision,
    _static_inventory,
    make_smoke_record,
    read_bounded_json,
    static_job_digest,
    static_observation,
)
from scripts.lib.toolbox.toolbox_child import TOOLBOX_CHILD_FILE, TOOLBOX_PLAN_FILE
from scripts.lib.toolbox.toolbox_gates import RunIdentity

from .git_modes import GIT_FILE_MODE
from .gitlab_api import GIT_COMMIT_ID, GitLabResponse, read_open_merge_request
from .project_config import (
    IMMUTABLE_IMAGE,
    TOOLBOX_IMAGE,
    read_yaml,
    required_env,
    required_positive_integer,
)

MR_ROUTE_JOB: Final = "mr.route"
MR_VALIDATION_JOB: Final = "mr.validation"
# mr.route in .gitlab-ci.yml passes this directory as --plan; write_plan writes
# TOOLBOX_PLAN_FILE and TOOLBOX_CHILD_FILE there and mr.validation triggers the
# child file.
ROUTE_DIRECTORY: Final = "reports/mr-route"
# docs.required in .gitlab/ci/docs.yml passes this directory to
# scripts/ci/docs_required.sh, which passes it to --verify-local.
DOCS_EVIDENCE_DIRECTORY: Final = "reports/docs-required"
ROUTE_EVIDENCE_FILE: Final = "route.json"
ROOT_CI: Final = ".gitlab-ci.yml"
DOCS_CI: Final = ".gitlab/ci/docs.yml"
# Image reference declared by docs.required; GitLab may report it unexpanded.
DOCS_IMAGE_REFERENCE: Final = "$" + TOOLBOX_IMAGE
DOCS_PREFIX: Final = "docs/"
ROOT_README: Final = "README.md"
# Suffix that automation/lib/lint/markdown.bash lints and the route accepts.
MARKDOWN_SUFFIX: Final = ".md"
# Characters that fnmatch would interpret inside a generated pattern.
GLOB_SPECIAL: Final = frozenset("*?[]{}\\!")
# Mode GitLab and git diff --raw report for the absent side of an add or delete.
ABSENT_MODES: Final = frozenset(("0", "000000"))
RAW_ABSENT_MODE: Final = "000000"
GIT_DIFF_SECONDS: Final = 60
GIT_DIFF_LIMIT: Final = 16 * 1024 * 1024
ROUTE_READ_SECONDS: Final = 60
DETACHED_EVENT: Final = "detached"
# Rule that removes an ordinary include from a docs-candidate MR pipeline.
DOCS_CANDIDATE_EXCLUSION: Final = {"if": MERGE_REQUEST_RULE, "when": "never"}


class Route(StrEnum):
    """Name the two child configurations mr.validation can trigger."""

    DOCS = "docs"
    FULL = "full"


class DiffUnavailable(ValueError):
    """Report a diff or merge request identity the selector cannot trust."""


class RouteApi(Protocol):
    """Describe the GitLab project reads used by the selector."""

    @property
    def project_id(self) -> int:
        """Return the bound numeric project ID."""

    def request(
        self,
        method: str,
        endpoint: str,
        payload: Mapping[str, object] | None = None,
        *,
        deadline: float | None = None,
        max_attempts: int = 1,
    ) -> GitLabResponse:
        """Read one project-relative JSON document."""


@dataclass(frozen=True, slots=True)
class ChangedPath:
    """Hold both sides of one changed path; None marks an absent side."""

    old_path: str | None
    new_path: str | None
    old_mode: str | None
    new_mode: str | None


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """Return the selected route, the documents to lint and why code was chosen."""

    route: Route
    documents: tuple[str, ...]
    reasons: tuple[str, ...]


def eligible_document(path: str) -> bool:
    """Accept the root README.md and any Markdown file name under docs/.

    :param path: Repository-relative path as GitLab or Git reports it.
    :returns: Whether the name alone is eligible for the Markdown route.
    """
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if path == ROOT_README:
        return True
    return path.startswith(DOCS_PREFIX) and parts[-1].endswith(MARKDOWN_SUFFIX)


def _other_segment(name: str) -> tuple[str, ...]:
    """Return fnmatch patterns for one path segment that is not ``name``."""
    if not name or GLOB_SPECIAL & set(name) or "/" in name:
        raise ValueError("route name cannot be expressed as a literal pattern")
    differs = tuple(
        name[:index] + "[!" + name[index] + "]*" for index in range(len(name))
    )
    shorter = tuple(name[:index] for index in range(1, len(name)))
    return *differs, *shorter, name + "?*"


def _other_suffix(suffix: str) -> tuple[str, ...]:
    """Return fnmatch patterns for one file name that does not end in ``suffix``."""
    if not suffix or GLOB_SPECIAL & set(suffix) or "/" in suffix:
        raise ValueError("route suffix cannot be expressed as a literal pattern")
    differs = tuple(
        "*[!" + suffix[-1 - index] + "]" + "?" * index for index in range(len(suffix))
    )
    shorter = tuple("?" * length for length in range(1, len(suffix)))
    return *differs, *shorter


def code_route_paths() -> tuple[str, ...]:
    """Return the rules:changes patterns that match every ineligible path name.

    GitLab evaluates rules:changes with Ruby File.fnmatch, FNM_PATHNAME,
    FNM_DOTMATCH and FNM_EXTGLOB, and has no negation, so the complement of
    eligible_document is spelled out segment by segment. .gitlab-ci.yml copies
    this list; the unit tests require the two to be equal.

    :returns: Patterns for paths outside docs/, root files other than
        README.md, and docs/ files whose name lacks the Markdown suffix.
    """
    docs = DOCS_PREFIX.rstrip("/")
    outside = tuple(pattern + "/**/*" for pattern in _other_segment(docs))
    root = _other_segment(ROOT_README)
    inside = tuple(
        DOCS_PREFIX + "**/" + item for item in _other_suffix(MARKDOWN_SUFFIX)
    )
    return *outside, *root, *inside


def _mode(value: object, *, present: bool) -> str | None:
    """Validate one Git mode string and return None for an absent side."""
    if not isinstance(value, str):
        raise DiffUnavailable("diff mode is missing")
    if value in ABSENT_MODES:
        if present:
            raise DiffUnavailable("present diff side has no mode")
        return None
    if not present or len(value) != len(GIT_FILE_MODE) or not value.isdigit():
        raise DiffUnavailable("diff mode is invalid")
    return value


def classify(changes: Sequence[ChangedPath]) -> RouteDecision:
    """Select the Markdown route only for regular eligible documents on both sides.

    :param changes: Every changed path between the verified base and candidate.
    :returns: The route, sorted documents to lint, and reasons for the code route.
    :raises DiffUnavailable: The diff is empty or a change has no side.
    """
    if not changes:
        raise DiffUnavailable("the candidate diff is empty")
    reasons: list[str] = []
    documents: set[str] = set()
    for change in changes:
        sides = (
            ("old", change.old_path, change.old_mode),
            ("new", change.new_path, change.new_mode),
        )
        if all(path is None for _side, path, _mode in sides):
            raise DiffUnavailable("a changed path has no side")
        accepted = True
        for side, path, mode in sides:
            if (path is None) != (mode is None):
                raise DiffUnavailable("a changed path side is incomplete")
            if path is None:
                continue
            if not eligible_document(path):
                reasons.append(f"{side} path {path} is not an eligible document")
                accepted = False
            elif mode != GIT_FILE_MODE:
                reasons.append(f"{side} path {path} has mode {mode}")
                accepted = False
        if accepted and change.new_path is not None:
            documents.add(change.new_path)
    if not reasons and not documents:
        reasons.append("no changed document remains to lint")
    route = Route.FULL if reasons else Route.DOCS
    return RouteDecision(route, tuple(sorted(documents)), tuple(reasons))


def changes_from_raw(raw: bytes) -> tuple[ChangedPath, ...]:
    """Parse ``git diff --raw --no-renames -z`` output.

    :param raw: Complete NUL-separated raw diff output.
    :returns: One change per record, with absent sides as None.
    :raises DiffUnavailable: The output is malformed or not rename-free.
    """
    try:
        fields = raw.decode("utf-8").split("\0")
    except UnicodeDecodeError:
        raise DiffUnavailable("raw diff is not UTF-8") from None
    if fields and fields[-1] == "":
        fields.pop()
    if len(fields) % 2:
        raise DiffUnavailable("raw diff record is incomplete")
    changes: list[ChangedPath] = []

    for header, path in zip(fields[::2], fields[1::2], strict=True):
        parts = header.split(" ")
        if len(parts) != 5 or not parts[0].startswith(":") or not path:
            raise DiffUnavailable("raw diff record is invalid")
        old_mode, new_mode, status = parts[0][1:], parts[1], parts[4]
        if status not in ("A", "D", "M", "T"):
            raise DiffUnavailable("raw diff status is not supported")
        old_present = status != "A"
        new_present = status != "D"
        if (old_mode == RAW_ABSENT_MODE) == old_present or (
            new_mode == RAW_ABSENT_MODE
        ) == new_present:
            raise DiffUnavailable("raw diff mode differs from its status")

        changes.append(
            ChangedPath(
                path if old_present else None,
                path if new_present else None,
                _mode(old_mode, present=old_present),
                _mode(new_mode, present=new_present),
            )
        )
    return tuple(changes)


def checkout_head(root: Path) -> str:
    """Read the checkout HEAD commit."""
    result = subprocess.run(
        ("git", "-C", str(root), "rev-parse", "--verify", "HEAD^{commit}"),
        check=False,
        capture_output=True,
        timeout=GIT_DIFF_SECONDS,
    )
    head = result.stdout.decode("ascii", "replace").strip()
    if result.returncode or GIT_COMMIT_ID.fullmatch(head) is None:
        raise DiffUnavailable("checkout HEAD is unavailable")
    return head


def local_changes(root: Path, base: str, candidate: str) -> tuple[ChangedPath, ...]:
    """Read every changed path between two local commits without rename pairing.

    :param root: Checkout that contains both commits.
    :param base: Verified merge request diff base.
    :param candidate: Exact pipeline commit.
    :returns: Parsed changes from git diff --raw --no-renames -z.
    :raises DiffUnavailable: A commit is absent or Git fails.
    """
    if (
        GIT_COMMIT_ID.fullmatch(base) is None
        or GIT_COMMIT_ID.fullmatch(candidate) is None
    ):
        raise DiffUnavailable("diff commits are invalid")
    result = subprocess.run(
        (
            "git",
            "-C",
            str(root),
            "diff",
            "--raw",
            "--no-renames",
            "--no-ext-diff",
            # Report gitlinks whatever diff.ignoreSubmodules the image sets.
            "--ignore-submodules=none",
            "-z",
            base,
            candidate,
            "--",
        ),
        check=False,
        capture_output=True,
        timeout=GIT_DIFF_SECONDS,
    )
    if result.returncode or len(result.stdout) > GIT_DIFF_LIMIT:
        raise DiffUnavailable("the candidate diff cannot be read")
    return changes_from_raw(result.stdout)


def merge_request_scope(environment: Mapping[str, str]) -> tuple[str, ...]:
    """Return why this merge request pipeline must take the code route.

    :param environment: Native merge request pipeline variables.
    :returns: Empty for a same-project detached MR to the default branch.
    :raises ValueError: The project or default branch identity is missing.
    """
    project = required_env(environment, PROJECT_ID)
    reasons: list[str] = []
    if environment.get(MERGE_REQUEST_EVENT_TYPE) != DETACHED_EVENT:
        reasons.append("merge request pipeline is not detached")
    if (
        environment.get("CI_MERGE_REQUEST_SOURCE_PROJECT_ID") != project
        or environment.get("CI_MERGE_REQUEST_PROJECT_ID") != project
    ):
        reasons.append("merge request source project differs")
    if environment.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME") != required_env(
        environment, DEFAULT_BRANCH
    ):
        reasons.append("merge request target is not the default branch")
    return tuple(reasons)


def verified_base(
    api: RouteApi, environment: Mapping[str, str], deadline: float
) -> str:
    """Bind the pipeline diff base and candidate to the open merge request.

    :param api: GitLab client for the current project.
    :param environment: Native merge request pipeline variables.
    :param deadline: Monotonic deadline for the merge request read.
    :returns: The verified diff base commit.
    :raises DiffUnavailable: The merge request no longer matches this pipeline.
    :raises GitLabApiError: The merge request read fails.
    """
    iid = required_positive_integer(environment, MERGE_REQUEST_IID)
    candidate = required_env(environment, COMMIT_SHA)
    base = required_env(environment, MERGE_REQUEST_DIFF_BASE)
    if (
        GIT_COMMIT_ID.fullmatch(candidate) is None
        or GIT_COMMIT_ID.fullmatch(base) is None
    ):
        raise DiffUnavailable("pipeline diff commits are invalid")
    request = read_open_merge_request(
        api, iid, project_id=api.project_id, commit=candidate, deadline=deadline
    )
    refs = request.get("diff_refs") if request is not None else None
    if (
        request is None
        or not isinstance(refs, Mapping)
        or request.get("project_id") != api.project_id
        or request.get("target_branch") != required_env(environment, DEFAULT_BRANCH)
        or refs.get("head_sha") != candidate
        or refs.get("base_sha") != base
    ):
        raise DiffUnavailable("merge request identity differs from this pipeline")
    return base


def child_configuration(route: Route, root_ci: object) -> dict[str, object]:
    """Compile the child that mr.validation triggers for the selected route.

    :param route: Selected route.
    :param root_ci: Decoded .gitlab-ci.yml whose ordinary includes form the code route.
    :returns: The docs child, or the ordinary includes with their stages and inputs.
    :raises TypeError: The tracked root configuration is invalid.
    """
    if route is Route.DOCS:
        return {"include": [{"local": DOCS_CI}]}

    includes = root_ci.get("include") if isinstance(root_ci, Mapping) else None
    stages = root_ci.get("stages") if isinstance(root_ci, Mapping) else None

    if not isinstance(includes, list) or not isinstance(stages, list):
        raise TypeError("tracked root CI configuration is invalid")

    children: list[dict[str, object]] = []

    for entry in includes:
        rules = entry.get("rules") if isinstance(entry, Mapping) else None
        if not isinstance(rules, list) or DOCS_CANDIDATE_EXCLUSION not in rules:
            continue
        local = entry.get("local")
        if not isinstance(local, str) or not local:
            raise TypeError("tracked ordinary include is invalid")
        child: dict[str, object] = {"local": local}
        if "inputs" in entry:
            child["inputs"] = entry["inputs"]
        children.append(child)

    if not children or any(not isinstance(stage, str) for stage in stages):
        raise TypeError("tracked ordinary includes are missing")

    return {
        "stages": list(stages),
        "workflow": {"rules": [{"if": PARENT_PIPELINE_RULE}]},
        "include": children,
    }


def _write_json(path: Path, document: Mapping[str, object]) -> None:
    """Write one deterministic JSON document; JSON is also valid GitLab YAML."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, sort_keys=True) + "\n", encoding="utf-8")


def write_plan(
    root: Path,
    environment: Mapping[str, str],
    output: Path,
    api: RouteApi | None,
) -> RouteDecision:
    """Classify this merge request pipeline and write its plan and child file.

    :param root: Exact candidate checkout with the diff base available.
    :param environment: Native mr.route job variables.
    :param output: Directory for plan.json and child.yml.
    :param api: GitLab client, or None to skip reads for an out-of-scope MR.
    :returns: The selected decision.
    :raises DiffUnavailable: The diff or merge request identity cannot be trusted.
    :raises ValueError: The job identity or a required variable is invalid.
    """
    if (
        environment.get(JOB_NAME) != MR_ROUTE_JOB
        or environment.get(PIPELINE_SOURCE) != PipelineSource.MERGE_REQUEST_EVENT
    ):
        raise ValueError("route selection requires its merge request job")
    candidate = required_env(environment, COMMIT_SHA)
    if checkout_head(root) != candidate:
        raise DiffUnavailable("checkout HEAD differs from CI_COMMIT_SHA")
    scope = merge_request_scope(environment)
    base: str | None = None

    if scope:
        decision = RouteDecision(Route.FULL, (), scope)
    else:
        if api is None:
            raise ValueError("route selection requires the GitLab project client")
        base = verified_base(api, environment, time.monotonic() + ROUTE_READ_SECONDS)
        decision = classify(local_changes(root, base, candidate))
    child = child_configuration(decision.route, read_yaml(root / ROOT_CI))
    _write_json(
        output / TOOLBOX_PLAN_FILE,
        {
            "route": decision.route.value,
            "base": base,
            "candidate": candidate,
            "documents": list(decision.documents),
            "reasons": list(decision.reasons),
            "pipeline_id": required_positive_integer(environment, PIPELINE_ID),
            "job_id": required_positive_integer(environment, JOB_ID),
            "merge_request_iid": required_positive_integer(
                environment, MERGE_REQUEST_IID
            ),
        },
    )
    _write_json(output / TOOLBOX_CHILD_FILE, child)
    return decision


def docs_image_verified(environment: Mapping[str, str]) -> bool:
    """Require docs.required to run on the promoted digest-pinned toolbox image.

    :param environment: Native docs.required job variables.
    :returns: Whether PRISM_TOOLBOX_IMAGE is immutable and GitLab reports that
        the job image is that value or its declared reference.
    """
    image = environment.get(TOOLBOX_IMAGE, "")
    job_image = environment.get("CI_JOB_IMAGE")
    return IMMUTABLE_IMAGE.fullmatch(image) is not None and job_image in (
        image,
        DOCS_IMAGE_REFERENCE,
    )


def verify_local(
    root: Path, environment: Mapping[str, str], output: Path
) -> RouteDecision:
    """Classify the exact docs child subject again and record the result.

    :param root: Exact candidate checkout with the diff base available.
    :param environment: Native docs.required job variables.
    :param output: Directory for route.json.
    :returns: The local decision; the caller fails unless it is the docs route.
    :raises DiffUnavailable: The diff cannot be read or the checkout differs.
    :raises ValueError: The job identity or a required variable is invalid.
    """
    if (
        environment.get(JOB_NAME) != DOCS_REQUIRED_JOB
        or environment.get(PIPELINE_SOURCE) != PipelineSource.PARENT_PIPELINE
    ):
        raise ValueError("local route verification requires docs.required")
    required_positive_integer(environment, MERGE_REQUEST_IID)
    candidate = required_env(environment, COMMIT_SHA)
    base = required_env(environment, MERGE_REQUEST_DIFF_BASE)
    if checkout_head(root) != candidate:
        raise DiffUnavailable("checkout HEAD differs from CI_COMMIT_SHA")
    decision = classify(local_changes(root, base, candidate))
    _write_json(
        output / ROUTE_EVIDENCE_FILE,
        {
            "route": decision.route.value,
            "base": base,
            "candidate": candidate,
            "documents": list(decision.documents),
            "reasons": list(decision.reasons),
            "image_verified": docs_image_verified(environment),
        },
    )
    return decision


def _route_evidence(path: Path) -> Mapping[str, object]:
    """Read route.json when it is an ordinary bounded JSON object."""
    document = read_bounded_json(path)
    return document if isinstance(document, dict) else {}


def make_docs_smoke_record(
    *,
    inventory_path: Path,
    route_evidence_path: Path,
    static_evidence_path: Path,
    bless_result_path: Path,
    bless_schema_path: Path,
    standards_binding_path: Path,
    job_name: str,
    smoke_class: str,
    commit: str,
    pipeline_id: str,
    job_id: str,
    runner_id: str,
    run_id: str,
    toolbox_image: str,
    static_exit: int,
    negative_path: bool,
) -> dict[str, object]:
    """Construct docs.required evidence from its route, Bless and cleanup results.

    The record has the shape toolbox_smoke.validate_smoke_record accepts.
    readback requires route.json to name the docs route for this candidate and
    the same base the static core blessed; tools requires the promoted image
    proof and every tool the inventory lists for job_name.

    :returns: A passed or failed smoke record.
    :raises ValueError: The CI identity or inventory entry is invalid.
    """
    toolbox_digest = static_job_digest(
        job_name=job_name,
        commit=commit,
        pipeline_id=pipeline_id,
        job_id=job_id,
        runner_id=runner_id,
        run_id=run_id,
        toolbox_image=toolbox_image,
        static_exit=static_exit,
    )
    required_tools = _static_inventory(read_yaml(inventory_path), job_name)
    revision = _standards_revision(read_yaml(standards_binding_path))
    observed = static_observation(
        static_evidence_path,
        bless_result_path,
        bless_schema_path,
        commit=commit,
        toolbox_image=toolbox_image,
        run_id=run_id,
        static_exit=static_exit,
    )
    route = _route_evidence(route_evidence_path)
    documents = route.get("documents")
    image_verified = route.get("image_verified") is True
    route_valid = (
        route.get("route") == Route.DOCS
        and route.get("candidate") == commit
        and route.get("base") == observed.environment.get("STATIC_BASE_SHA")
        and route.get("reasons") == []
        and isinstance(documents, list)
        and bool(documents)
    )
    checks = {
        "startup": bool(observed.environment) and image_verified,
        "tools": image_verified and all(shutil.which(tool) for tool in required_tools),
        "entrypoint": observed.entrypoint,
        "negative_path": negative_path,
        "readback": route_valid and observed.readback,
        "cleanup": observed.cleanup,
    }
    identity = RunIdentity(
        commit=commit,
        standards_revision=revision,
        pipeline_id=pipeline_id,
        runner_id=runner_id,
        runner_digest=toolbox_digest,
    )
    return make_smoke_record(
        job=job_name,
        smoke_class=smoke_class,
        identity=identity,
        job_id=job_id,
        run_id=run_id,
        candidate_digest=toolbox_digest,
        checks=checks,
        warnings=observed.warnings,
        skipped_required_tests=0,
        remaining_resources=[] if observed.cleanup else ["static temporary resources"],
        evidence_sanitized=observed.sanitized,
    )
