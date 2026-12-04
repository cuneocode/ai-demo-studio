"""Validate and persist observed toolbox smoke records."""

import importlib
import json
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol, cast

from scripts.lib.project_config import read_yaml
from scripts.lib.toolbox.toolbox_gates import SHA256, RunIdentity

CLASSES: Final = frozenset(
    (
        "wiring",
        "offline-component",
        "ephemeral-integration",
        "protected-live",
        "recovery",
        "status-reflection",
    )
)
CHECKS: Final = frozenset(
    ("startup", "tools", "entrypoint", "negative_path", "readback", "cleanup")
)
FIELDS: Final = frozenset(
    (
        "version",
        "job",
        "class",
        "commit",
        "standards_revision",
        "pipeline_id",
        "job_id",
        "run_id",
        "runner_digest",
        "candidate_digest",
        "status",
        "checks",
        "warnings",
        "skipped_required_tests",
        "remaining_resources",
        "evidence_sanitized",
    )
)
ENVIRONMENT_EVIDENCE_MAX_BYTES: Final = 16 * 1024
# Upper bound for one JSON evidence file read by read_bounded_json.
EVIDENCE_JSON_MAX_BYTES: Final = 1024 * 1024
STATIC_ENVIRONMENT_FIELDS: Final = frozenset(
    (
        "STATIC_STATUS",
        "STATIC_EXIT_CODE",
        "STATIC_CANDIDATE_SHA",
        "STATIC_BASE_SHA",
        "STATIC_TOOLBOX_IMAGE",
        "STATIC_RUN_ID",
        "STATIC_BLESS_STATUS",
        "STATIC_CLEANUP_STATUS",
    )
)


class SmokeStatus(StrEnum):
    """Preserve the two existing serialized smoke outcomes."""

    PASSED = "passed"
    FAILED = "failed"


class _JsonSchemaValidator(Protocol):
    """Describe the preinstalled JSON Schema API used for bless evidence."""

    ValidationError: type[Exception]
    SchemaError: type[Exception]

    def validate(self, *, instance: object, schema: object) -> None:
        """Validate one instance against one schema."""


def _shape(record: object) -> dict[str, object]:
    """Validate the existing strict toolbox evidence representation."""
    if (
        not isinstance(record, dict)
        or set(record) != FIELDS
        or type(record["version"]) is not int
        or record["version"] != 1
    ):
        raise ValueError("invalid smoke evidence fields")
    for name in (
        "job",
        "class",
        "commit",
        "standards_revision",
        "pipeline_id",
        "job_id",
        "run_id",
        "runner_digest",
        "status",
    ):
        if not isinstance(record[name], str) or not record[name]:
            raise ValueError("missing smoke identity")
    if record["class"] not in CLASSES or record["status"] not in (
        SmokeStatus.PASSED,
        SmokeStatus.FAILED,
    ):
        raise ValueError("invalid smoke state")
    for name in ("commit", "standards_revision"):
        if re.fullmatch(r"[0-9a-f]{40}", record[name]) is None:
            raise ValueError("invalid smoke source identity")
    if SHA256.fullmatch(record["runner_digest"]) is None:
        raise ValueError("invalid smoke runner identity")
    candidate = record["candidate_digest"]
    if candidate is not None and (
        not isinstance(candidate, str) or SHA256.fullmatch(candidate) is None
    ):
        raise ValueError("invalid smoke candidate digest")
    checks = record["checks"]
    if (
        not isinstance(checks, dict)
        or set(checks) != CHECKS
        or any(type(value) is not bool for value in checks.values())
    ):
        raise ValueError("invalid smoke observations")
    for name in ("warnings", "skipped_required_tests"):
        if type(record[name]) is not int or record[name] < 0:
            raise ValueError("invalid smoke diagnostic count")
    remaining = record["remaining_resources"]
    if (
        not isinstance(remaining, list)
        or any(not isinstance(value, str) or not value for value in remaining)
        or type(record["evidence_sanitized"]) is not bool
    ):
        raise ValueError("invalid smoke cleanup or sanitization observations")
    return {str(key): value for key, value in record.items()}


def validate_smoke_record(record: object) -> dict[str, object]:
    """Expose the existing strict 16-field, six-check smoke validator."""
    return _shape(record)


def smoke_record_accepted(
    record: Mapping[str, object], *, accepted_warning_count: int = 0
) -> bool:
    """Apply existing acceptance rules to one already validated smoke record.

    :param record: Strict record returned by the shared shape validator.
    :param accepted_warning_count: Independently verified exception occurrences.
    :returns: Whether its status, observations and cleanup all passed.
    """
    checks = cast(Mapping[str, bool], record["checks"])
    return (
        type(accepted_warning_count) is int
        and accepted_warning_count >= 0
        and record["status"] == SmokeStatus.PASSED
        and all(value is True for value in checks.values())
        and record["warnings"] == accepted_warning_count
        and record["skipped_required_tests"] == 0
        and record["remaining_resources"] == []
        and record["evidence_sanitized"] is True
    )


def make_smoke_record(
    *,
    job: str,
    smoke_class: str,
    identity: RunIdentity,
    job_id: str,
    run_id: str,
    candidate_digest: str | None,
    checks: Mapping[str, bool],
    warnings: int,
    skipped_required_tests: int,
    remaining_resources: Sequence[str],
    evidence_sanitized: bool,
    accepted_warning_count: int = 0,
) -> dict[str, object]:
    """Construct evidence exclusively from explicit observed toolbox inputs."""
    record = _shape(
        {
            "version": 1,
            "job": job,
            "class": smoke_class,
            "commit": identity.commit,
            "standards_revision": identity.standards_revision,
            "pipeline_id": identity.pipeline_id,
            "job_id": job_id,
            "run_id": run_id,
            "runner_digest": identity.runner_digest,
            "candidate_digest": candidate_digest,
            "status": SmokeStatus.PASSED.value,
            "checks": dict(checks),
            "warnings": warnings,
            "skipped_required_tests": skipped_required_tests,
            "remaining_resources": list(remaining_resources),
            "evidence_sanitized": evidence_sanitized,
        }
    )
    if not smoke_record_accepted(record, accepted_warning_count=accepted_warning_count):
        record["status"] = SmokeStatus.FAILED.value
    return record


def write_smoke(path: Path, record: Mapping[str, object]) -> None:
    """Persist strict sanitized toolbox evidence without changing its outcome."""
    data = _shape(dict(record))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def read_bounded_json(path: Path) -> object | None:
    """Read one bounded ordinary JSON evidence file when it exists.

    :param path: Evidence file written by an earlier step of the same job.
    :returns: The decoded document, or None when the file is absent, a
        symlink, larger than EVIDENCE_JSON_MAX_BYTES or not JSON.
    """
    try:
        if (
            not path.is_file()
            or path.is_symlink()
            or path.stat().st_size > EVIDENCE_JSON_MAX_BYTES
        ):
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_environment_evidence(path: Path, allowed: frozenset[str]) -> dict[str, str]:
    """Read bounded allowlisted environment evidence without evaluating it.

    :param path: Existing ordinary evidence file produced by a CI adapter.
    :param allowed: Exact field names owned by the calling evidence producer.
    :returns: Parsed fields, or an empty mapping for unreadable or invalid input.
    """
    try:
        if (
            not path.is_file()
            or path.is_symlink()
            or path.stat().st_size > ENVIRONMENT_EVIDENCE_MAX_BYTES
        ):
            return {}
    except OSError:
        return {}
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for line in lines:
        key, separator, value = line.partition("=")
        if not separator or key not in allowed or key in values or not value:
            return {}
        values[key] = value
    return values


def _static_environment(path: Path) -> dict[str, str]:
    """Read the controlled static evidence environment without evaluating it."""
    return read_environment_evidence(path, STATIC_ENVIRONMENT_FIELDS)


def _static_inventory(document: object, job_name: str) -> tuple[str, ...]:
    """Return the declared tools for the unique static CI smoke record."""
    if not isinstance(document, dict):
        raise TypeError("smoke inventory must be an object")
    spec = document.get("spec")
    tests = spec.get("tests") if isinstance(spec, dict) else None
    if not isinstance(tests, list):
        raise TypeError("smoke inventory tests are unavailable")
    matches = [
        item
        for item in tests
        if isinstance(item, dict) and item.get("name") == job_name
    ]
    if len(matches) != 1:
        raise ValueError("static smoke inventory entry must be unique")
    tools = matches[0].get("requiredTools")
    if (
        not isinstance(tools, list)
        or not tools
        or any(
            not isinstance(item, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", item) is None
            for item in tools
        )
        or len(set(tools)) != len(tools)
    ):
        raise ValueError("static smoke required tools are invalid")
    return tuple(tools)


def _standards_revision(document: object) -> str:
    """Read the exact shared Standards revision from the project binding."""
    spec = document.get("spec") if isinstance(document, dict) else None
    source = spec.get("source") if isinstance(spec, dict) else None
    revision = source.get("revision") if isinstance(source, dict) else None
    if not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise ValueError("standards binding revision is invalid")
    return revision


def static_job_digest(
    *,
    job_name: str,
    commit: str,
    pipeline_id: str,
    job_id: str,
    runner_id: str,
    run_id: str,
    toolbox_image: str,
    static_exit: int,
) -> str:
    """Validate the CI identity shared by static-family jobs.

    :returns: The sha256 digest of the immutable toolbox image.
    :raises ValueError: An identity field or the image reference is invalid.
    """
    if (
        not job_name
        or re.fullmatch(r"[0-9a-f]{40}", commit) is None
        or not pipeline_id.isdigit()
        or not job_id.isdigit()
        or not runner_id.isdigit()
        or run_id != job_id
        or not 0 <= static_exit <= 255
        or re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", toolbox_image) is None
    ):
        raise ValueError("static CI identity is invalid")
    toolbox_digest = toolbox_image.rsplit("@", 1)[1]
    if SHA256.fullmatch(toolbox_digest) is None:
        raise ValueError("static toolbox image must be immutable")
    return toolbox_digest


@dataclass(frozen=True, slots=True)
class StaticObservation:
    """Hold what one static-family job observed from its evidence and Bless result.

    environment is the parsed evidence.env; readback, entrypoint and cleanup
    are the three static checks; warnings is the Bless warning count; and
    sanitized is false only when a Bless result exists and fails its schema.
    """

    environment: Mapping[str, str]
    readback: bool
    entrypoint: bool
    cleanup: bool
    warnings: int
    sanitized: bool


def static_observation(
    static_evidence_path: Path,
    bless_result_path: Path,
    bless_schema_path: Path,
    *,
    commit: str,
    toolbox_image: str,
    run_id: str,
    static_exit: int,
) -> StaticObservation:
    """Read the static core evidence and staged Bless result of one job.

    :param static_evidence_path: evidence.env written by k8s_deployer_run_static.
    :param bless_result_path: bless.json written by ./bless.sh --log-format json.
    :param bless_schema_path: Schema of the Bless result.
    :param commit: Exact candidate commit.
    :param toolbox_image: Immutable image the job ran on.
    :param run_id: Run ID passed to Bless.
    :param static_exit: Exit status of the static core.
    :returns: The observed static checks.
    """
    static_environment = _static_environment(static_evidence_path)
    expected_status = "passed" if static_exit == 0 else "failed"
    static_readback = (
        static_environment.get("STATIC_STATUS") == expected_status
        and static_environment.get("STATIC_EXIT_CODE") == str(static_exit)
        and static_environment.get("STATIC_CANDIDATE_SHA") == commit
        and re.fullmatch(r"[0-9a-f]{40}", static_environment.get("STATIC_BASE_SHA", ""))
        is not None
        and static_environment.get("STATIC_TOOLBOX_IMAGE") == toolbox_image
        and static_environment.get("STATIC_RUN_ID") == run_id
    )

    bless = read_bounded_json(bless_result_path)
    bless_schema = read_bounded_json(bless_schema_path)
    bless_record = bless if isinstance(bless, dict) else {}
    bless_valid = False
    if bless_record and isinstance(bless_schema, dict):
        validator = cast(
            _JsonSchemaValidator,
            importlib.import_module("jsonschema"),
        )
        try:
            validator.validate(instance=bless_record, schema=bless_schema)
        except (validator.ValidationError, validator.SchemaError):
            pass
        else:
            bless_valid = True
    warnings = bless_record.get("warnings", 0)
    if type(warnings) is not int or warnings < 0:
        warnings = 0
        bless_valid = False
    entrypoint = (
        static_exit == 0
        and bless_valid
        and bless_record.get("status") == "passed"
        and bless_record.get("exit_code") == 0
        and bless_record.get("mode") == "staged"
        and bless_record.get("run_id") == run_id
        and warnings == 0
        and bless_record.get("cleanup") == {"status": "passed", "remaining": []}
        and bless_record.get("error_class") is None
        and static_environment.get("STATIC_BLESS_STATUS") == "passed"
    )
    return StaticObservation(
        environment=static_environment,
        readback=static_readback,
        entrypoint=entrypoint,
        cleanup=static_environment.get("STATIC_CLEANUP_STATUS") == "passed",
        warnings=warnings,
        sanitized=bless is None or bless_valid,
    )


def make_static_smoke_record(
    *,
    inventory_path: Path,
    toolbox_present_path: Path,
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
    """Construct static evidence only from current CI and observed job results."""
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
    standards_revision = _standards_revision(read_yaml(standards_binding_path))
    present_raw = read_bounded_json(toolbox_present_path)
    try:
        present = _shape(present_raw)
    except (TypeError, ValueError):
        present = {}
    present_checks = present.get("checks")
    present_valid = (
        present.get("job") == "toolbox.present"
        and present.get("class") == "wiring"
        and present.get("commit") == commit
        and present.get("standards_revision") == standards_revision
        and present.get("pipeline_id") == pipeline_id
        and present.get("candidate_digest") == toolbox_digest
        and present.get("status") == "passed"
        and present.get("warnings") == 0
        and present.get("skipped_required_tests") == 0
        and present.get("remaining_resources") == []
        and present.get("evidence_sanitized") is True
        and isinstance(present_checks, dict)
        and all(value is True for value in present_checks.values())
    )

    observed = static_observation(
        static_evidence_path,
        bless_result_path,
        bless_schema_path,
        commit=commit,
        toolbox_image=toolbox_image,
        run_id=run_id,
        static_exit=static_exit,
    )
    tools = present_valid and all(shutil.which(tool) for tool in required_tools)
    checks = {
        "startup": bool(observed.environment) and bool(toolbox_digest),
        "tools": tools,
        "entrypoint": observed.entrypoint,
        "negative_path": negative_path,
        "readback": present_valid and observed.readback,
        "cleanup": observed.cleanup,
    }
    identity = RunIdentity(
        commit=commit,
        standards_revision=standards_revision,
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
        evidence_sanitized=(
            present.get("evidence_sanitized") is True and observed.sanitized
        ),
    )
