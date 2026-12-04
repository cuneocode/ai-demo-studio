"""Bind installer operation receipts to their actual retained observations.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Final

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable

from scripts.lib.deployment_spec import load_schema
from scripts.lib.gitlab_api import decode_json
from scripts.lib.k8s.cluster_observation import (
    validate_owned_vm_observations,
    validate_receipt,
    validate_target_proofs,
)
from scripts.lib.k8s.cluster_state import validate_manifest
from scripts.lib.project_config import OperationLimits
from scripts.lib.smoke.smoke_contract import INSTALL_JOB

from .installer_workflow import NATIVE_ACTIONS

MAX_EVIDENCE_BYTES: Final = 32 * 1024 * 1024
COLLECTOR_PHASES: Final = (
    ("initial", "cluster-create.json"),
    ("repeat", "cluster-noop.json"),
)
COLLECTOR_REQUESTS: Final = tuple(request for request, _ in COLLECTOR_PHASES)
# The create request, then the repeat that must change nothing.
INITIAL_REQUEST: Final = COLLECTOR_REQUESTS[0]
REPEAT_REQUEST: Final = COLLECTOR_REQUESTS[1]
# Directory under the lifecycle output (reports/cluster-lifecycle) holding the
# collector's COLLECTOR_PHASES smoke records.
COLLECTOR_SMOKE_DIRECTORY: Final = "smoke"
STABLE_TARGET_FIELDS: Final = (
    "inputFingerprint",
    "clusterFQDN",
    "infrastructureID",
    "infrastructure",
    "expectedNodes",
    "nodes",
    "ownedVMs",
)

# Counted installer-log warning lines a smoke record may accept. Installer logs
# are openshift-install output, written by another program, so none of their
# lines is counted (a3 completion plan, "Warnings written by other programs",
# 21 November 2026); validate_operation_receipt still verifies their bytes.
COUNTED_INSTALLER_WARNINGS: Final = 0
# openshift-install arguments of the create action, as installer_workflow names it.
(CREATE_CLUSTER_ARGUMENTS,) = NATIVE_ACTIONS["create"]


class ProcessReceiptField(StrEnum):
    """Fields of the installer process receipt observe_process writes.

    validate_operation_receipt and cluster_cleanup's scheduled start check read
    the same receipt by these names.
    """

    PID = "pid"
    EXECUTABLE = "executable"
    OBSERVED_EXECUTABLE = "observedExecutable"
    SHA256 = "sha256"
    VERSION = "version"
    ARGUMENTS = "arguments"
    DIRECTORY = "directory"
    RUN_ID = "runID"
    STARTED_AT = "startedAt"
    COMMAND_LINE = "observedCommandLine"


# Bounds of the failure summary a failed create prints and records in
# observations.json (cluster_smoke): level=error lines kept, machines kept, and
# characters kept of each text.
INSTALLER_ERROR_LIMIT: Final = 10
MACHINE_ERROR_LIMIT: Final = 20
INSTALLER_FAILURE_TEXT_LIMIT: Final = 500
TRUNCATED_MARK: Final = " [truncated]"
# One openshift-install log line. The native log Go-quotes msg
# (time="..." level=error msg="..."); stderr leaves it bare to the end of the
# line (level=error msg=...). Group 2 is the quoted form, group 3 the bare one.
INSTALLER_LOG_LINE: Final = re.compile(
    r'\blevel=(\w+)\s+msg=(?:"((?:[^"\\]|\\.)*)"|(.*))'
)
INSTALLER_ERROR_LEVEL: Final = "error"
# Provider controllers log through the installer as one JSON object in msg; a
# machine reconciler's controllerKind ends with this suffix (NutanixMachine).
MACHINE_KIND_SUFFIX: Final = "Machine"


class FailureKey(StrEnum):
    """Fields of installer_failure_summary and of each entry of its machines."""

    SOURCE = "source"
    ERROR_LINES = "errorLines"
    ERRORS = "errors"
    MACHINES_WITH_ERRORS = "machinesWithErrors"
    MACHINES = "machines"
    MACHINE = "machine"
    KIND = "kind"
    MESSAGE = "message"
    ERROR = "error"


class ProviderKey(StrEnum):
    """Fields read from a provider controller record relayed in an installer msg."""

    LEVEL = "level"
    MSG = "msg"
    CONTROLLER_KIND = "controllerKind"
    ERROR = "error"
    NAME = "name"


class InstallerStream(StrEnum):
    """Name each installer log the lifecycle observation records under logs.

    The values are the installer-operation schema keys and the
    installerFailure source of observations.json.
    """

    STDOUT = "stdout"
    STDERR = "stderr"
    NATIVE_LOG = "nativeLog"


# Installer start reference of the combined stdout and stderr artifact.
INSTALLER_FRESH_OUTPUT: Final = "freshOutput"
# Accepted operation receipt of one collector phase, and the name cluster_smoke
# writes it under until the phase's smoke record passes.
OPERATION_RECEIPT: Final = "operation.json"
PENDING_OPERATION_RECEIPT: Final = "operation.pending.json"


class OperationEvidenceError(RuntimeError):
    """Reject incomplete or contradictory operation evidence without private data."""


def _bounded(text: str) -> str:
    """Return text cut to INSTALLER_FAILURE_TEXT_LIMIT characters, marked when cut."""
    if len(text) <= INSTALLER_FAILURE_TEXT_LIMIT:
        return text
    return text[:INSTALLER_FAILURE_TEXT_LIMIT] + TRUNCATED_MARK


def _log_message(quoted: str) -> str:
    """Decode the Go-quoted msg value of one installer log line.

    :param quoted: Characters between the quotes of msg="...".
    :returns: The message; the raw characters when an escape is not JSON's.
    """
    try:
        decoded = json.loads('"' + quoted + '"')
    except ValueError:
        return quoted
    return decoded if isinstance(decoded, str) else quoted


def _machine_error(
    message: str, redact: Callable[[str], str]
) -> tuple[str, dict[str, str]] | None:
    """Return the machine and entry of one provider controller error message.

    :param message: Decoded msg of an installer log line.
    :param redact: Removes private values from one decoded string.
    :returns: (machine, FailureKey entry) for an error-level record of a
        machine reconciler, else None. Each text is redacted, then bounded.
    """
    if not message.startswith("{"):
        return None
    try:
        record = json.loads(message)
    except ValueError:
        return None
    if (
        not isinstance(record, dict)
        or record.get(ProviderKey.LEVEL) != INSTALLER_ERROR_LEVEL
    ):
        return None
    kind = record.get(ProviderKey.CONTROLLER_KIND)
    if not isinstance(kind, str) or not kind.endswith(MACHINE_KIND_SUFFIX):
        return None
    machine = record.get(kind)
    name = machine.get(ProviderKey.NAME) if isinstance(machine, dict) else None
    if not isinstance(name, str) or not name:
        return None
    decoded = {
        FailureKey.MACHINE: name,
        FailureKey.KIND: kind,
        FailureKey.MESSAGE: str(record.get(ProviderKey.MSG, "")),
        FailureKey.ERROR: str(record.get(ProviderKey.ERROR, "")),
    }
    entry = {key: _bounded(redact(text)) for key, text in decoded.items()}
    return entry[FailureKey.MACHINE], entry


def installer_failure_summary(
    text: str, source: str, redact: Callable[[str], str]
) -> dict[str, object]:
    """Name what failed in one openshift-install log, within fixed bounds.

    The installer's own level=error lines are kept in order, at most
    INSTALLER_ERROR_LIMIT; when there are more, the last line, the installer's
    final reason, replaces the last one kept. Each machine's first error-level
    provider record (a controllerKind ending in MACHINE_KIND_SUFFIX) is kept
    in order of first appearance, at most MACHINE_ERROR_LIMIT machines.

    Decoding a quoted msg, and the provider record inside it, turns an escaped
    private value back into plain text, so every decoded string goes through
    redact before it is cut to INSTALLER_FAILURE_TEXT_LIMIT characters.

    :param text: Installer log text: the native log or installer stderr.
    :param source: Name of the log the text came from, recorded as given.
    :param redact: Removes private values from one decoded string.
    :returns: FailureKey fields: source, errorLines (all level=error lines),
        errors, machinesWithErrors (all machines with a provider error) and
        machines.
    """
    errors: list[str] = []
    machines: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        match = INSTALLER_LOG_LINE.search(line)
        if match is None:
            continue
        quoted, bare = match.group(2), match.group(3)
        message = _log_message(quoted) if quoted is not None else bare
        if match.group(1) == INSTALLER_ERROR_LEVEL:
            errors.append(_bounded(redact(message)))
            continue
        found = _machine_error(message, redact)
        if found is not None and found[0] not in machines:
            machines[found[0]] = found[1]
    kept = errors
    if len(errors) > INSTALLER_ERROR_LIMIT:
        kept = [*errors[: INSTALLER_ERROR_LIMIT - 1], errors[-1]]
    return {
        FailureKey.SOURCE: source,
        FailureKey.ERROR_LINES: len(errors),
        FailureKey.ERRORS: kept,
        FailureKey.MACHINES_WITH_ERRORS: len(machines),
        FailureKey.MACHINES: list(machines.values())[:MACHINE_ERROR_LIMIT],
    }


def installer_failure_lines(summary: Mapping[str, object]) -> list[str]:
    """Render installer_failure_summary for the job log.

    :param summary: Value returned by installer_failure_summary.
    :returns: One heading and one line per kept error and machine; empty when
        the log names neither.
    """
    errors = summary.get(FailureKey.ERRORS)
    machines = summary.get(FailureKey.MACHINES)
    lines: list[str] = []
    if isinstance(errors, list) and errors:
        lines.append(
            f"installer errors ({len(errors)} of"
            f" {summary.get(FailureKey.ERROR_LINES)} level=error lines in"
            f" {summary.get(FailureKey.SOURCE)}):"
        )
        lines.extend("  " + str(message) for message in errors)
    if isinstance(machines, list) and machines:
        lines.append(
            f"first provider error of each machine ({len(machines)} of"
            f" {summary.get(FailureKey.MACHINES_WITH_ERRORS)} machines):"
        )
        lines.extend(
            f"  {item[FailureKey.MACHINE]} ({item[FailureKey.KIND]}):"
            f" {item[FailureKey.MESSAGE]}: {item[FailureKey.ERROR]}"
            for item in machines
            if isinstance(item, Mapping)
        )
    return lines


@dataclass(frozen=True, slots=True)
class InstallerEvidenceContext:
    """Supply independent candidate schemas, original input and operation limits."""

    root: Path
    resolved_input: Mapping[str, object]
    limits: OperationLimits


OperationEvidence = tuple[Mapping[str, object], Mapping[str, object], int]


@dataclass(frozen=True, slots=True)
class CollectorEvidence:
    """Carry the verified operation pair and its exact native producer."""

    job_id: int
    pipeline_id: str
    source: str
    started_at: float
    finished_at: float
    initial: OperationEvidence
    repeat: OperationEvidence

    def matches_producer(
        self, job: Mapping[str, object], *, pipeline_id: str, source: str
    ) -> bool:
        """Match a freshly selected successful native install job.

        :param job: Fresh job selected and validated by the caller.
        :param pipeline_id: Independently selected pipeline identity.
        :param source: Independently selected source commit.
        :returns: Whether the same producer and execution supplied the pair.
        """
        return (
            self.job_id == job.get("id")
            and self.pipeline_id == pipeline_id
            and self.source == source
            and self.started_at == _time(job.get("started_at"))
            and self.finished_at == _time(job.get("finished_at"))
        )


def _object(value: object) -> Mapping[str, object]:
    """Require an object at an evidence boundary.

    :param value: Decoded evidence.
    :returns: Original object.
    :raises OperationEvidenceError: Evidence is not an object.
    """
    if not isinstance(value, Mapping):
        raise OperationEvidenceError("operation evidence requires an object")
    return value


def _time(value: object) -> float:
    """Decode an explicit UTC-aware observation time.

    :param value: RFC3339 time supplied by the actual observer.
    :returns: Seconds since the UTC epoch.
    :raises OperationEvidenceError: The timestamp lacks a timezone or is invalid.
    """
    try:
        result = datetime.fromisoformat(str(value))
        if result.tzinfo is None:
            raise ValueError("timezone required")
        return result.timestamp()
    except (ValueError, TypeError, OverflowError):
        raise OperationEvidenceError("operation observation time is invalid") from None


def _bytes(root: Path, relative: object) -> bytes:
    """Read one bounded ordinary artifact strictly beneath its evidence root.

    :param root: Published evidence directory.
    :param relative: Root-relative artifact name.
    :returns: Exact retained bytes.
    :raises OperationEvidenceError: The path escapes, aliases or is unavailable.
    """
    path = Path(str(relative))
    if path.is_absolute() or any(part in (".", "..") for part in path.parts):
        raise OperationEvidenceError("operation artifact path is invalid")
    selected = root / path
    try:
        if (
            not path.parts
            or str(path) != str(relative)
            or not selected.resolve().is_relative_to(root.resolve())
            or any(item.is_symlink() for item in (selected, *selected.parents))
            or not selected.is_file()
            or selected.stat().st_size > MAX_EVIDENCE_BYTES
        ):
            raise OperationEvidenceError("operation artifact is unavailable")
        return selected.read_bytes()
    except OSError:
        raise OperationEvidenceError("operation artifact could not be read") from None


def artifact_record(
    root: Path, path: Path, binding: Mapping[str, object], observed_at: str
) -> dict[str, object]:
    """Describe actual artifact bytes without assuming a nonempty stream.

    :param root: Root that owns the sanitized artifact.
    :param path: Ordinary artifact beneath root.
    :param binding: Exact candidate, original target and native run identities.
    :param observed_at: Actual observation time.
    :returns: Digest, byte count and identity-bound reference.
    :raises OperationEvidenceError: The path or timestamp is invalid.
    """
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        raise OperationEvidenceError("operation artifact is outside its root") from None
    raw = _bytes(root, relative)
    _time(observed_at)
    return {
        "path": relative,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size": len(raw),
        "observedAt": observed_at,
        "binding": dict(binding),
    }


def _artifact_records(value: object) -> list[Mapping[str, object]]:
    """Find all artifact references in an already schema-validated document.

    :param value: Operation evidence tree.
    :returns: Every artifact reference, including repeated proof references.
    """
    if isinstance(value, Mapping):
        if {"path", "sha256", "size", "observedAt", "binding"} <= value.keys():
            return [value]
        return [item for child in value.values() for item in _artifact_records(child)]
    if isinstance(value, list):
        return [item for child in value for item in _artifact_records(child)]
    return []


def _json_artifact(root: Path, reference: object) -> Mapping[str, object]:
    """Decode strict JSON from an already digest-checked reference.

    :param root: Published evidence root.
    :param reference: Validated artifact reference.
    :returns: Decoded evidence object.
    :raises OperationEvidenceError: Artifact JSON is not an object.
    """
    return _object(decode_json(_bytes(root, _object(reference)["path"])))


def _health(
    snapshot: Mapping[str, object],
    proof_records: Sequence[Mapping[str, object]],
    *,
    root: Path,
    resolved: Mapping[str, object],
    original: Mapping[str, object],
    spec: Mapping[str, object],
    created_schema: Mapping[str, object],
    run_id: str,
) -> Mapping[str, object]:
    """Replay the single shared target verifier and compare its retained receipt.

    :param snapshot: Healthy before or after snapshot.
    :param proof_records: Seven schema-ordered proof references.
    :param root: Published evidence root.
    :param resolved: Original resolved request kept only in memory.
    :param original: Original installer identity.
    :param spec: Deployment schema.
    :param created_schema: Existing created-cluster receipt schema.
    :param run_id: One run ID shared by initial and repeat requests.
    :returns: Independently validated created-cluster receipt.
    :raises OperationEvidenceError: Referenced observations and receipt disagree.
    """
    receipt = _json_artifact(root, snapshot["clusterReceipt"])
    validate_receipt(receipt, spec, created_schema)
    payloads = [_json_artifact(root, proof["evidence"]) for proof in proof_records]
    if not payloads or any(payload != payloads[0] for payload in payloads):
        raise OperationEvidenceError(
            "target proofs do not share one observation sequence"
        )
    payload = payloads[0]
    if payload.get("observedAt") != snapshot["observedAt"]:
        raise OperationEvidenceError(
            "healthy snapshot time differs from its actual target reads"
        )
    replayed = validate_target_proofs(
        payload,
        resolved_input=resolved,
        retained_identity=original,
        spec_schema=spec,
        receipt_schema=created_schema,
        run_id=run_id,
    )
    if replayed != receipt:
        raise OperationEvidenceError(
            "target observations contradict the health receipt"
        )
    raw_proofs = payload["proofs"]
    for proof, raw in zip(proof_records, raw_proofs, strict=True):
        if any(
            proof[key] != raw[key] for key in ("gate", "status", "order", "observedAt")
        ):
            raise OperationEvidenceError(
                "target proof chronology differs from actual reads"
            )
    return receipt


def _creation(
    document: Mapping[str, object],
    root: Path,
    binding: Mapping[str, object],
    original: Mapping[str, object],
    after: Mapping[str, object],
) -> None:
    """Verify real child identity, fresh logs and new selected Prism resources.

    :param document: Schema-valid created operation.
    :param root: Published artifact root.
    :param binding: Exact operation binding.
    :param original: Original installer identity.
    :param after: Shared-verifier accepted target receipt.
    :raises OperationEvidenceError: Child, log or independent Prism evidence differs.
    """
    installer = document["installer"]
    started = installer["started"]
    if any(
        item["binding"] != binding
        for item in (started, installer["logs"], document["prism"])
    ):
        raise OperationEvidenceError("installer or Prism gate binding differs")
    process = _json_artifact(root, started["processEvidence"])
    expected_installer = original["installer"]
    for key in (
        ProcessReceiptField.PID,
        ProcessReceiptField.SHA256,
        ProcessReceiptField.VERSION,
        ProcessReceiptField.ARGUMENTS,
        ProcessReceiptField.STARTED_AT,
    ):
        if process.get(key) != started[key]:
            raise OperationEvidenceError("actual installer process identity differs")
    argv = process.get(ProcessReceiptField.COMMAND_LINE)
    executable = process.get(ProcessReceiptField.OBSERVED_EXECUTABLE)
    directory = process.get(ProcessReceiptField.DIRECTORY)
    if (
        process.get(ProcessReceiptField.RUN_ID) != binding["runID"]
        or process.get(ProcessReceiptField.EXECUTABLE) != started["executable"]
        or started["sha256"] != expected_installer["sha256"]
        or started["version"] != expected_installer["version"]
        or started["directory"] != document["workspace"]["relativeDirectory"]
        or not isinstance(argv, list)
        or len(argv) < 5
        or argv[:3] != [executable, *CREATE_CLUSTER_ARGUMENTS]
        or "--dir" not in argv
        or argv[argv.index("--dir") + 1] != directory
        or not isinstance(directory, str)
        or executable != str(Path(directory) / started["executable"])
    ):
        raise OperationEvidenceError("retained installer child was not observed")
    logs = installer["logs"]
    stdout = _bytes(root, logs[InstallerStream.STDOUT]["path"])
    stderr = _bytes(root, logs[InstallerStream.STDERR]["path"])
    fresh = _bytes(root, started[INSTALLER_FRESH_OUTPUT]["path"])
    if not fresh or fresh not in (stdout, stderr, stdout + stderr):
        raise OperationEvidenceError("installer start has no fresh execution output")
    prism = document["prism"]
    inventories = [prism["before"], *prism["duringOrAfter"]]
    observed_sets = []
    bootstrap_ids: set[str] = set()
    for index, reference in enumerate(inventories):
        observation = _json_artifact(root, reference)
        if (
            observation.get("runID") != binding["runID"]
            or observation.get("infrastructureID") != original["infrastructureID"]
            or observation.get("observedAt") != reference["observedAt"]
        ):
            raise OperationEvidenceError("Prism observation run or target differs")
        records = validate_owned_vm_observations(observation.get("vms"), original)
        if index:
            bootstrap_ids.update(
                str(item["uuid"])
                for item in records
                if item["name"] == str(original["infrastructureID"]) + "-bootstrap"
            )
        observed_sets.append({item["uuid"] for item in records})
    new_ids = set().union(*observed_sets[1:]) - observed_sets[0]
    if (
        not bootstrap_ids.intersection(new_ids)
        or not new_ids
        or new_ids != set(prism["newlyOwnedVMs"])
        or not {item["uuid"] for item in after["ownedVMs"]}
        <= set().union(*observed_sets[1:])
    ):
        raise OperationEvidenceError(
            "Prism reads do not demonstrate selected provisioning"
        )


def validate_operation_receipt(
    document: object,
    *,
    limits: OperationLimits,
    artifact_root: Path,
    operation_schema: Mapping[str, object],
    state_schema: Mapping[str, object],
    created_schema: Mapping[str, object],
    spec_schema: Mapping[str, object],
    expected_binding: Mapping[str, object],
    deadline_epoch: int,
    resolved_input: Mapping[str, object],
) -> dict[str, object]:
    """Validate the approved operation contract and all referenced observations.

    :param document: Passing operation receipt to verify.
    :param limits: Explicit original operation limits, independent of environment.
    :param artifact_root: Directory containing sanitized supporting artifacts.
    :param operation_schema: Exact approved operation schema.
    :param state_schema: Delivered original-state manifest schema.
    :param created_schema: Unchanged created-cluster schema.
    :param spec_schema: Existing deployment schema.
    :param expected_binding: Independently supplied candidate/run/target/generation.
    :param deadline_epoch: Original absolute deadline, never reset by a consumer.
    :param resolved_input: Original validated request, never persisted here.
    :returns: Isolated validated receipt.
    :raises OperationEvidenceError: Schema, identity, freshness or actual evidence fails.
    """
    try:
        registry = Registry()
        for schema in (spec_schema, state_schema, created_schema):
            registry = registry.with_resource(
                str(schema["$id"]), Resource.from_contents(dict(schema))
            )
        Draft202012Validator.check_schema(operation_schema)
        validator = Draft202012Validator(
            operation_schema, registry=registry, format_checker=FormatChecker()
        )
        if next(validator.iter_errors(document), None) is not None:
            raise OperationEvidenceError(
                "operation receipt does not satisfy its schema"
            )
        value = _object(document)
        binding = value["binding"]
        if binding != expected_binding or value["deadlineEpoch"] != deadline_epoch:
            raise OperationEvidenceError(
                "operation candidate binding or deadline differs"
            )
        start, finish = _time(value["startedAt"]), _time(value["finishedAt"])
        if not (
            deadline_epoch - limits.total_seconds <= start <= finish <= deadline_epoch
        ):
            raise OperationEvidenceError("operation exceeded its original deadline")
        for reference in _artifact_records(value):
            raw = _bytes(artifact_root, reference["path"])
            if (
                reference["binding"] != binding
                or len(raw) != reference["size"]
                or hashlib.sha256(raw).hexdigest() != reference["sha256"]
                or not start <= _time(reference["observedAt"]) <= finish
            ):
                raise OperationEvidenceError(
                    "operation artifact binding, bytes or freshness differs"
                )
        for phase in value["targetProofs"].values():
            for proof in phase:
                if (
                    proof["binding"] != binding
                    or not start <= _time(proof["observedAt"]) <= finish
                ):
                    raise OperationEvidenceError(
                        "target proof binding or freshness differs"
                    )
        manifest = validate_manifest(
            _json_artifact(artifact_root, value["stateManifest"]),
            schema=state_schema,
            spec_schema=spec_schema,
        ).document
        original = value["originalIdentity"]
        if (
            manifest["identity"] != original
            or manifest["generation"] != binding["stateGeneration"]
            or any(
                manifest["workspace"][key] != expected
                for key, expected in value["workspace"].items()
            )
            or any(
                manifest["run"][key] != binding[key]
                for key in ("runID", "pipelineID", "jobID")
            )
            or original["inputFingerprint"] != binding["inputFingerprint"]
            or original["clusterFQDN"] != binding["clusterFQDN"]
            or original["infrastructureID"] != binding["infrastructureID"]
        ):
            raise OperationEvidenceError(
                "operation differs from its original state generation"
            )
        for phase in ("before", "after"):
            snapshot = value[phase]
            observed = _json_artifact(artifact_root, snapshot["evidence"])
            if (
                observed.get("state") != snapshot["state"]
                or observed.get("runID") != binding["runID"]
                or observed.get("observedAt") != snapshot["observedAt"]
                or snapshot["observedAt"] != snapshot["evidence"]["observedAt"]
                or not start <= _time(snapshot["observedAt"]) <= finish
            ):
                raise OperationEvidenceError(
                    "operation snapshot contradicts its observation"
                )
        after = _health(
            value["after"],
            value["targetProofs"]["after"],
            root=artifact_root,
            resolved=resolved_input,
            original=original,
            spec=spec_schema,
            created_schema=created_schema,
            run_id=binding["runID"],
        )
        if value["branch"] == "noop":
            before = _health(
                value["before"],
                value["targetProofs"]["before"],
                root=artifact_root,
                resolved=resolved_input,
                original=original,
                spec=spec_schema,
                created_schema=created_schema,
                run_id=binding["runID"],
            )
            if any(before[key] != after[key] for key in STABLE_TARGET_FIELDS):
                raise OperationEvidenceError(
                    "no-op changed original cluster resource identities"
                )
            if _time(value["before"]["observedAt"]) > _time(
                value["targetProofs"]["after"][0]["observedAt"]
            ):
                raise OperationEvidenceError(
                    "no-op after qualification preceded its before observation"
                )
        else:
            absent = _json_artifact(artifact_root, value["before"]["evidence"])
            if (
                absent.get("metadataExists") is not False
                or absent.get("kubeconfigExists") is not False
            ):
                raise OperationEvidenceError(
                    "creation did not start from observed absence"
                )
            _creation(value, artifact_root, binding, original, after)
        journal = value["mutationJournal"]
        observed_journal = _json_artifact(artifact_root, journal["evidence"])
        if observed_journal.get("runID") != binding["runID"] or any(
            observed_journal.get(key) != journal[key]
            for key in ("installerCreateInvocations", "vmMutationCalls")
        ):
            raise OperationEvidenceError(
                "mutation journal contradicts the selected branch"
            )
        cleanup = value["cleanup"]
        observed_cleanup = _json_artifact(artifact_root, cleanup["evidence"])
        if (
            observed_cleanup.get("runID") != binding["runID"]
            or observed_cleanup.get("lockReleased") is not True
            or any(
                observed_cleanup.get(key) != cleanup[key]
                for key in (
                    "observedAt",
                    "temporaryResources",
                    "remainingResources",
                    "retainedCluster",
                    "retainedWorkspace",
                )
            )
            or cleanup["retainedCluster"] != binding["clusterFQDN"]
            or cleanup["retainedWorkspace"] != value["workspace"]["relativeDirectory"]
        ):
            raise OperationEvidenceError(
                "cleanup lacks independent absence and retention evidence"
            )
        if _time(value["before"]["observedAt"]) > _time(value["after"]["observedAt"]):
            raise OperationEvidenceError(
                "before and after observations are out of order"
            )
        return dict(value)
    except OperationEvidenceError:
        raise
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        LookupError,
        SchemaError,
        Unresolvable,
    ):
        raise OperationEvidenceError(
            "operation evidence could not be verified"
        ) from None


def read_operation_evidence(
    read_artifact: Callable[[str], bytes],
    context: InstallerEvidenceContext,
    job: Mapping[str, object],
    *,
    pipeline_id: str,
    source: str,
    request: str,
    branch: str | None,
    temporary: Path,
) -> OperationEvidence:
    """Replay bounded native artifacts using the shared operation verifier.

    :param read_artifact: Reader bound to the independently selected native job.
    :param context: Caller-owned schemas, resolved request and immutable limits.
    :param job: Independently observed successful native producer and timestamps.
    :param pipeline_id: Caller-selected pipeline identity.
    :param source: Caller-selected exact source commit.
    :param request: Initial or repeat operation within that native job.
    :param branch: Required branch, or None for initial create-or-noop.
    :param temporary: Caller-owned temporary directory, cleaned by its caller.
    :returns: Validated operation, target health and derived warning occurrences.
    """
    if (
        re.fullmatch(r"[1-9][0-9]*", pipeline_id) is None
        or type(job.get("id")) is not int
        or job["id"] <= 0
        or request not in COLLECTOR_REQUESTS
        or job.get("name") != INSTALL_JOB
        or job.get("status") != "success"
        or job.get("allow_failure") is not False
        or str(_object(job.get("pipeline")).get("id")) != pipeline_id
        or _object(job.get("commit")).get("id") != source
    ):
        raise OperationEvidenceError("installer native producer identity differs")
    prefix = f"reports/cluster-lifecycle/operations/{request}/"
    raw = read_artifact(prefix + OPERATION_RECEIPT)
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise OperationEvidenceError("installer operation exceeds its input bound")
    document = _object(decode_json(raw))
    binding = dict(_object(document.get("binding")))
    cluster = _object(context.resolved_input["cluster"])
    expected = {
        "sourceCommit": source,
        "pipelineID": pipeline_id,
        "jobID": str(job["id"]),
        "runID": pipeline_id,
        "clusterFQDN": str(cluster["name"]) + "." + str(cluster["baseDomain"]),
    }
    if (
        any(binding.get(key) != value for key, value in expected.items())
        or document.get("request") != request
        or (branch is not None and document.get("branch") != branch)
        or not _time(job.get("started_at"))
        <= _time(document.get("startedAt"))
        <= _time(document.get("finishedAt"))
        <= _time(job.get("finished_at"))
    ):
        raise OperationEvidenceError(
            "installer operation identity or freshness differs"
        )
    destination = temporary / pipeline_id / request
    destination.mkdir(parents=True, mode=0o700)
    seen, total = set(), 0
    for record in _artifact_records(document):
        path = record["path"]
        if not isinstance(path, str):
            raise OperationEvidenceError("installer operation artifact path is invalid")
        relative = PurePosixPath(path)
        if (
            not relative.parts
            or relative.is_absolute()
            or ".." in relative.parts
            or relative.as_posix() != path
        ):
            raise OperationEvidenceError("installer artifact escapes its evidence root")
        if path in seen:
            continue
        seen.add(path)
        if len(seen) > 128:
            raise OperationEvidenceError("installer artifact count exceeds its bound")
        raw = read_artifact(prefix + path)
        total += len(raw)
        if total > MAX_EVIDENCE_BYTES:
            raise OperationEvidenceError(
                "installer supporting evidence exceeds its bound"
            )
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        target.write_bytes(raw)
        target.chmod(0o600)
    root = context.root
    accepted = validate_operation_receipt(
        document,
        artifact_root=destination,
        operation_schema=load_schema(
            root / "inventory/ci/installer-operation.schema.json"
        ),
        state_schema=load_schema(root / "schemas/installer-state-manifest.schema.json"),
        created_schema=load_schema(root / "inventory/ci/cluster-created.schema.json"),
        spec_schema=load_schema(root / "spec.schema"),
        expected_binding=binding,
        deadline_epoch=document["deadlineEpoch"],
        resolved_input=context.resolved_input,
        limits=context.limits,
    )
    health = _json_artifact(destination, accepted["after"]["clusterReceipt"])
    return (
        accepted,
        health,
        COUNTED_INSTALLER_WARNINGS,
    )


def read_collector_evidence(
    read_artifact: Callable[[str], bytes],
    context: InstallerEvidenceContext,
    job: Mapping[str, object],
    *,
    pipeline_id: str,
    source: str,
) -> CollectorEvidence:
    """Read both operations and verify their original identity and chronology.

    :param read_artifact: Reader bound to the independently selected native job.
    :param context: Original request, schemas and operation limits.
    :param job: Native install producer and its observed timestamps.
    :param pipeline_id: Independently selected pipeline identity.
    :param source: Independently selected source commit.
    :returns: Verified operations and their validated native producer.
    :raises OperationEvidenceError: Native operation or pair evidence differs.
    """
    with tempfile.TemporaryDirectory(prefix="installer-evidence-") as temporary:
        initial, repeat = (
            read_operation_evidence(
                read_artifact,
                context,
                job,
                pipeline_id=pipeline_id,
                source=source,
                request=request,
                branch="noop" if index else None,
                temporary=Path(temporary),
            )
            for index, request in enumerate(COLLECTOR_REQUESTS)
        )
    first_operation, first_health, _ = initial
    repeat_operation, repeat_health, _ = repeat
    if (
        first_operation["originalIdentity"] != repeat_operation["originalIdentity"]
        or first_operation["workspace"] != repeat_operation["workspace"]
        or _time(first_operation["finishedAt"]) > _time(repeat_operation["startedAt"])
        or any(first_health[key] != repeat_health[key] for key in STABLE_TARGET_FIELDS)
    ):
        raise OperationEvidenceError(
            "installer repeat changed its original cluster or chronology"
        )
    job_id = job["id"]
    if type(job_id) is not int:
        raise OperationEvidenceError("installer native producer identity differs")
    return CollectorEvidence(
        job_id,
        pipeline_id,
        source,
        _time(job.get("started_at")),
        _time(job.get("finished_at")),
        initial,
        repeat,
    )


def observe_process(
    process_group: int,
    installer: Path,
    directory: Path,
    run_id: str,
    *,
    timeout: float = 1.0,
) -> dict[str, object] | None:
    """Observe the actual retained executable in an existing Linux process group.

    :param process_group: Existing timeout process group; no process is launched.
    :param installer: Original retained installer executable.
    :param directory: Original installer working directory.
    :param run_id: Existing operation run identity.
    :param timeout: At most one second of bounded observation.
    :returns: Actual process evidence, or None when no child could be observed.
    :raises OperationEvidenceError: Original identity or inputs are invalid.
    """
    if process_group <= 0 or not 0 < timeout <= 1 or not run_id:
        raise OperationEvidenceError("installer process observation inputs are invalid")
    retained = _object(
        decode_json((directory / "selected-infrastructure.json").read_bytes())
    )
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for candidate in Path("/proc").iterdir():
            if not candidate.name.isdigit():
                continue
            pid = int(candidate.name)
            try:
                observed = (candidate / "exe").resolve(strict=True)
                if os.getpgid(pid) != process_group or observed != installer.resolve(
                    strict=True
                ):
                    continue
                argv = (
                    (candidate / "cmdline")
                    .read_bytes()
                    .rstrip(b"\0")
                    .decode()
                    .split("\0")
                )
                if (
                    argv[:3] != [str(installer), *CREATE_CLUSTER_ARGUMENTS]
                    or "--dir" not in argv
                ):
                    continue
                if argv[argv.index("--dir") + 1] != str(directory):
                    continue
                with (candidate / "exe").open("rb") as binary:
                    digest = hashlib.file_digest(binary, "sha256").hexdigest()
                if digest != retained["installer"]["sha256"]:
                    raise OperationEvidenceError(
                        "actual installer executable digest differs"
                    )
                stat = (candidate / "stat").read_text().rsplit(")", 1)[1].split()
                boot = next(
                    int(line.split()[1])
                    for line in Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime ")
                )
                started = boot + int(stat[19]) / os.sysconf("SC_CLK_TCK")
                return {
                    ProcessReceiptField.PID: pid,
                    ProcessReceiptField.EXECUTABLE: installer.relative_to(
                        directory
                    ).as_posix(),
                    ProcessReceiptField.OBSERVED_EXECUTABLE: str(observed),
                    ProcessReceiptField.SHA256: digest,
                    ProcessReceiptField.VERSION: retained["installer"]["version"],
                    ProcessReceiptField.ARGUMENTS: list(CREATE_CLUSTER_ARGUMENTS),
                    ProcessReceiptField.DIRECTORY: str(directory),
                    ProcessReceiptField.RUN_ID: run_id,
                    ProcessReceiptField.STARTED_AT: datetime.fromtimestamp(
                        started, UTC
                    ).isoformat(),
                    ProcessReceiptField.COMMAND_LINE: argv,
                }
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
        time.sleep(min(0.01, max(0, end - time.monotonic())))
    return None


def main(arguments: Sequence[str] | None = None) -> int:
    """Expose the bounded process observer to the existing lifecycle owner.

    :param arguments: Command arguments; None reads the process arguments.
    :returns: Zero after recording observed evidence or explicit null.
    """
    parser = argparse.ArgumentParser(
        description="Observe an existing retained installer child; never launch it."
    )
    parser.add_argument("operation", choices=("observe-process",))
    parser.add_argument("--process-group", type=int, required=True)
    parser.add_argument("--installer", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=1.0)
    args = parser.parse_args(arguments)
    result = observe_process(
        args.process_group,
        args.installer,
        args.directory,
        args.run_id,
        timeout=args.timeout,
    )
    args.output.write_text(json.dumps(result, sort_keys=True) + "\n", encoding="utf-8")
    args.output.chmod(0o600)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
