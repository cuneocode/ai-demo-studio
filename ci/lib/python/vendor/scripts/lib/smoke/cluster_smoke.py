"""Collect one bounded original-state create and repeated healthy no-op journey.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Final

from yaml import YAMLError

from scripts.lib.bootstrap_diagnostics import (
    DIAGNOSTICS_DIRECTORY,
    NAME_PATTERN,
    OBSERVATION_FIELD,
    CollectionResult,
)
from scripts.lib.deployment_spec import InputMode, load_schema, validate_input
from scripts.lib.diagnostics import WarningTally, warning_count
from scripts.lib.gitlab_api import decode_json
from scripts.lib.k8s.cluster_access import (
    ACCESS_SCHEMA_PATH,
    document_from_receipt,
    verify_access_result,
)
from scripts.lib.k8s.cluster_observation import validate_target_proofs
from scripts.lib.k8s.cluster_state import (
    StateRepository,
    StateSnapshot,
    StorageIdentity,
    capture_manifest,
    operation_lock,
    verify_workspace,
)
from scripts.lib.k8s.cluster_state.contracts import (
    INSTALLER_KUBECONFIG_PATH,
    INSTALLER_METADATA_PATH,
    ClusterCredentials,
    ClusterSmokeError,
    CredentialReceipt,
    OperationAllocation,
    OperationBudget,
    StateError,
)
from scripts.lib.k8s.cluster_state.credentials import (
    NativeKeyTools,
    read_attempt_credentials,
    retire_attempt_credentials,
    write_original_credentials,
)
from scripts.lib.k8s.cluster_state.lifecycle import (
    PhaseAccounting,
    checkpoint_operation_budget,
    restore_operation_budget,
)
from scripts.lib.k8s.cluster_state.workspace import (
    CLUSTER_CREATED_PROOF,
    INSTALLER_METADATA_FILE,
    RETAINED_IDENTITY_FILE,
    TARGET_OBSERVATIONS_PROOF,
)
from scripts.lib.nutanix.prism_connection import PrismEnvironment
from scripts.lib.ocp.installer_observation import (
    COLLECTOR_PHASES,
    COLLECTOR_SMOKE_DIRECTORY,
    COUNTED_INSTALLER_WARNINGS,
    INITIAL_REQUEST,
    INSTALLER_FRESH_OUTPUT,
    MAX_EVIDENCE_BYTES,
    OPERATION_RECEIPT,
    PENDING_OPERATION_RECEIPT,
    REPEAT_REQUEST,
    InstallerStream,
    OperationEvidenceError,
    artifact_record,
    installer_failure_lines,
    installer_failure_summary,
    validate_operation_receipt,
)
from scripts.lib.project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    OperationLimits,
    ci_key,
    project_name,
    read_yaml,
    required_env,
    required_positive_integer,
)
from scripts.lib.release_mirror import RELEASE_MIRROR_RECEIPT
from scripts.lib.smoke.smoke_contract import (
    ACCESS_FILE_GATE_IDS,
    EVIDENCE_SCAN_TIMEOUT,
    INSTALLER_GATE_IDS,
    TARGET_GATE_IDS,
)
from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_openshift import (
    _build_log_secrets,
    _scan,
    resolve_run_identity,
)
from scripts.lib.toolbox.toolbox_output import (
    NativeRunner,
    StageOutput,
    sanitize_json,
    sanitize_output,
)
from scripts.lib.toolbox.toolbox_process import run_command
from scripts.lib.toolbox.toolbox_signals import recoverable_signals

from .toolbox_smoke import SmokeStatus, make_smoke_record, write_smoke

INSTALL_CONFIG_BACKUP: Final = "install-config.yaml.backup"
INSTALLER_SSH_KEY: Final = "sshKey"

# Written by ocp_nutanix_write_create_completion in openshift_nutanix.sh.
CREATE_COMPLETION_RECEIPT: Final = "evidence/installer-create-completion.json"
CREATE_COMPLETION_GATE: Final = "installer.create.completed"
# Written by ocp_nutanix_write_retained_identity in openshift_nutanix.sh.
RETAINED_IDENTITY: Final = RETAINED_IDENTITY_FILE
# Bash library every native installer step sources, relative to the repository.
INSTALLER_SHELL_LIBRARY: Final = "scripts/lib/openshift_nutanix.sh"
# Health read of a retained installation. umask 077 gives the proofs it rewrites
# the mode 0600 the create path recorded, so the inventory stays unchanged.
# Installer operation receipt openshift_nutanix.sh writes in the retained directory.
INSTALLER_OPERATION_RAW: Final = "evidence/installer-operation-raw.json"
CLUSTER_HEALTH_SCRIPT: Final = (
    'umask 077; source "$1"; input=$(cat); ocp_nutanix_verify_cluster "$input" "${@:2}"'
)
COLLECTOR_OBSERVATIONS: Final = "observations.json"
# observations.json field with warning-line counts written by other programs,
# by source; the smoke record's warnings count only our own lines.
OTHER_WARNINGS_FIELD: Final = "otherProgramWarnings"
OTHER_WARNINGS_INSTALLER: Final = "installerLogs"
OTHER_WARNINGS_STAGES: Final = "stages"
# observations.json field of a failed run: installer_failure_summary of this
# run's installer log; null when the run did not fail, when this run's create
# completed (installer_create_completed), or when no installer log was read.
INSTALLER_FAILURE_FIELD: Final = "installerFailure"
# observations.json field beside it: the exception type when the create
# completion check or the installer log summary failed (installerFailure is
# then null); null otherwise. The run's own error stays in ERROR_TYPE_FIELD.
INSTALLER_FAILURE_ERROR_FIELD: Final = "installerFailureErrorType"
# observations.json field: the exception type of the run's own error, or null.
ERROR_TYPE_FIELD: Final = "errorType"
# First line of a failed run's ClusterSmokeError; installer_failure_lines follow.
SMOKE_FAILED: Final = (
    "cluster smoke failed; preserve original state and inspect observations"
)
# The branch each observations.json records: this run installed, or it found
# a healthy cluster and changed nothing.
BRANCH_CREATED: Final = "created"
BRANCH_NOOP: Final = "noop"
# GitLab Runner's FF_ environment variables configure public feature flags.
RUNNER_FEATURE_FLAG_PREFIX: Final = "FF_"
# Prefix of the failed-create diagnostics files published from
# bootstrap_diagnostics.DIAGNOSTICS_DIRECTORY; observations.json carries their
# outcome under bootstrap_diagnostics.OBSERVATION_FIELD.
BOOTSTRAP_DIAGNOSTICS_PREFIX: Final = "bootstrap-diagnostics-"
# observations.json errors entries for a record that does not decode and for a
# recorded file name that fails bootstrap_diagnostics.NAME_PATTERN.
BOOTSTRAP_DIAGNOSTICS_INVALID_RECORD: Final = "invalid-record"
BOOTSTRAP_DIAGNOSTICS_INVALID_NAME: Final = "invalid-name"
# Escaping levels a private value can carry in a published installer log: the
# native log Go-quotes msg, and a provider record inside msg escapes it again.
PRIVATE_ESCAPE_DEPTH: Final = 2
# Characters Go's strconv.Quote writes as a named escape.
GO_NAMED_ESCAPES: Final = MappingProxyType(
    {
        "\a": "\\a",
        "\b": "\\b",
        "\f": "\\f",
        "\n": "\\n",
        "\r": "\\r",
        "\t": "\\t",
        "\v": "\\v",
        "\\": "\\\\",
        '"': '\\"',
    }
)
# Characters zap's JSON encoder (zapcore safeAppendStringLike) writes as a
# named escape; it writes every other control character as \u00XX and keeps
# 0x7f and non-ASCII characters raw, unlike Python's json.dumps.
ZAP_NAMED_ESCAPES: Final = MappingProxyType(
    {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}
)
# Installer log reference of the native log text that predates this run.
NATIVE_LOG_BEFORE: Final = "nativeLogBefore"
# Published artifact of each installer log, in collection order.
INSTALLER_LOG_ARTIFACTS: Final = MappingProxyType(
    {
        InstallerStream.STDOUT: "installer-stdout.log",
        InstallerStream.STDERR: "installer-stderr.log",
        InstallerStream.NATIVE_LOG: "installer-native.log",
    }
)


class PrismInstallPhase(StrEnum):
    """Name each Prism read ocp_nutanix_write_prism_observation keeps.

    openshift_nutanix.sh writes one evidence file per phase of an install.
    """

    BEFORE = "before"
    DURING = "during"
    AFTER = "after"

    @property
    def evidence(self) -> str:
        """Return this phase's evidence path inside the installer directory."""
        return "evidence/prism-install-" + self.value + ".json"


def write_json(path: Path, document: Mapping[str, object]) -> None:
    """Write explicit evidence or private input with owner-only permissions."""
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(document, stream, sort_keys=True, indent=2)
        stream.write("\n")


def read_provider_absence(
    root,
    resolved,
    metadata,
    infrastructure_id,
    *,
    timeout: float,
    execute: NativeRunner,
    temporary_paths: list[Path] | None = None,
    call_timeout=None,
):
    """Read complete native VM/image absence using independently bound metadata."""
    with tempfile.TemporaryDirectory(prefix="completed-provider-read-") as temporary:
        private = Path(temporary)
        if temporary_paths is not None:
            temporary_paths.append(private)
        write_json(private / INSTALLER_METADATA_FILE, metadata)
        (private / "evidence").mkdir(mode=0o700)
        command = (
            "bash",
            "-c",
            'source "$1"; input=$(cat); ocp_nutanix_verify_provider_absence "$input" "$2"',
            "completed-provider-read",
            str(root / INSTALLER_SHELL_LIBRARY),
            str(private),
        )
        if call_timeout is not None:
            timeout_key = ci_key(project_name(root), PrismEnvironment.TIMEOUT)
            command = ("env", f"{timeout_key}={call_timeout}", *command)
        observed = execute(
            command,
            input_text=json.dumps(resolved),
            timeout=timeout,
        )
        proof = decode_json(observed.stdout.encode())
    if private.exists():
        raise StateError("completed provider read-back temporary directory remains")
    if (
        proof.get("infrastructureID") != infrastructure_id
        or proof.get("allInstallerOwnedResourceKindsVerified") is not True
        or proof.get("observedOwnedVMCount") != 0
        or proof.get("observedOwnedImageCount") != 0
    ):
        raise StateError("completed installation provider absence is incomplete")
    return proof


def _receipt(path: Path) -> dict[str, object]:
    """Read one strict, bounded ordinary private receipt.

    :param path: Original observer output, never a credential path.
    :returns: Decoded object.
    :raises ClusterSmokeError: Receipt is absent, oversized or malformed.
    """
    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_size > MAX_EVIDENCE_BYTES
    ):
        raise ClusterSmokeError("fresh operation receipt is unavailable")
    value = decode_json(path.read_bytes())
    if not isinstance(value, dict):
        raise ClusterSmokeError("operation receipt must be an object")
    return value


def _receipt_signature(path: Path) -> tuple[int, ...] | None:
    """Read file identity before an invocation without inventing a missing receipt.

    :param path: Exact observer output in the original directory.
    :returns: Device, inode, size and nanosecond change identity, or absence.
    """
    try:
        observed = path.lstat()
    except FileNotFoundError:
        return None
    return (
        observed.st_dev,
        observed.st_ino,
        observed.st_size,
        observed.st_mtime_ns,
        observed.st_ctime_ns,
    )


def _fresh_receipt(path: Path, previous: tuple[int, ...] | None) -> dict[str, object]:
    """Require a stable receipt actually produced by the current invocation.

    :param path: Exact expected observer output.
    :param previous: File identity measured immediately before invocation.
    :returns: Strict decoded observation from the changed ordinary file.
    :raises ClusterSmokeError: Output is stale or changed while being read.
    """
    current = _receipt_signature(path)
    if current is None or current == previous:
        raise ClusterSmokeError("operation did not produce a fresh observer receipt")
    result = _receipt(path)
    if _receipt_signature(path) != current:
        raise ClusterSmokeError("observer receipt changed during read-back")
    return result


def installer_create_completed(installation_dir: Path, run_id: str) -> bool:
    """Report whether this run's official create cluster command exited 0.

    The receipt is written before target verification, so a verification
    failure after a finished install still identifies an installed cluster.

    :param installation_dir: Original installer directory on the retained volume.
    :param run_id: Run identity passed to install_cluster.sh as --run-id.
    :returns: True when the completion receipt names this run and the
        infrastructure ID in selected-infrastructure.json, and metadata.json and
        auth/kubeconfig are ordinary files; otherwise False, including read errors.
    """
    try:
        receipt = _receipt(installation_dir / CREATE_COMPLETION_RECEIPT)
        retained = _receipt(installation_dir / RETAINED_IDENTITY)
        installed = all(
            not path.is_symlink() and path.is_file()
            for path in (
                installation_dir / INSTALLER_METADATA_FILE,
                installation_dir / INSTALLER_KUBECONFIG_PATH,
            )
        )
    except (OSError, RuntimeError, ValueError):
        return False
    return (
        installed
        and receipt.get("gate") == CREATE_COMPLETION_GATE
        and receipt.get("status") == "passed"
        and receipt.get("nativeCreateCompleted") is True
        and bool(run_id)
        and receipt.get("runID") == run_id
        and isinstance(retained.get("infrastructureID"), str)
        and bool(retained["infrastructureID"])
        and receipt.get("infrastructureID") == retained["infrastructureID"]
    )


def store_installed_credentials(
    repository: StateRepository,
    fqdn: str,
    installation_dir: Path,
    *,
    attempt_directory: Path,
    attempt_identity: Mapping[str, object],
) -> CredentialReceipt:
    """Publish all three originals together, then retire private attempt copies.

    :param repository: State backend bound to the state project and its ref.
    :param fqdn: Exact cluster FQDN bound by its original manifest.
    :param installation_dir: Original installer directory containing auth/kubeconfig.
    :param attempt_directory: Private access directory on the existing retained PVC.
    :param attempt_identity: Original producing pipeline and source identity.
    :returns: Credential receipt; an equal stored kubeconfig is a no-op.
    :raises StateConflict: A different kubeconfig is already stored.
    :raises StateError: Credential read-back or authorization fails.
    :raises OSError: auth/kubeconfig cannot be read.
    """
    current = repository.read_credential_receipt(fqdn, for_delivery=True)
    originals = (
        current.credentials
        if current.state_commit is not None
        else read_attempt_credentials(
            fqdn, attempt_directory, expected_identity=attempt_identity
        )
    )
    if originals is None:
        raise StateError("credential publication requires original SSH inputs")
    stored = repository.store_credentials(
        fqdn,
        ClusterCredentials(
            originals.ssh_private_key,
            originals.ssh_public_key,
            (installation_dir / INSTALLER_KUBECONFIG_PATH).read_bytes(),
        ),
    )
    retire_attempt_credentials(
        fqdn,
        attempt_directory,
        expected_identity=attempt_identity,
        expected=stored.credentials,
    )
    return stored


def verify_stored_cluster_health(
    root: Path,
    repository: StateRepository,
    fqdn: str,
    installation_dir: Path,
    resolved: Mapping[str, object],
    *,
    locations: object,
    original_source: str,
    run_id: str,
    deadline: float,
    execute: Callable,
) -> dict[str, object]:
    """Read original access files by commit and use those bytes for live health.

    :param root: Exact checked-out implementation and schema root.
    :param repository: Existing state authority for the selected full identity.
    :param fqdn: Requested cluster, never inferred from credential contents.
    :param installation_dir: Original retained installer directory and tools.
    :param resolved: Validated final deployment specification.
    :param locations: Immutable access receipt from the independently read install job.
    :param original_source: Original deployment SHA from the verified state manifest.
    :param run_id: Current native caller pipeline identity.
    :param deadline: Existing monotonic lifecycle deadline.
    :param execute: Existing bounded process owner and diagnostic collector.
    :returns: Original locations, access-file checks and validated live health proof.
    :raises StateError: Access identity, original bytes or live health differs.
    """
    proof_path = installation_dir / TARGET_OBSERVATIONS_PROOF
    before_proof = _receipt_signature(proof_path)
    with (
        recoverable_signals(),
        tempfile.TemporaryDirectory(prefix="cluster-access-health-") as temporary,
    ):
        original = verify_access_result(
            locations,
            repository=repository,
            fqdn=fqdn,
            schema=load_schema(root / ACCESS_SCHEMA_PATH),
            key_tools=NativeKeyTools(Path(temporary), execute=execute),
        )
        try:
            config = read_yaml(installation_dir / INSTALL_CONFIG_BACKUP)
        except YAMLError:
            raise StateError("original installer input is invalid") from None
        if not isinstance(config, Mapping):
            raise StateError("original installer input is invalid")
        installer_key = config.get(INSTALLER_SSH_KEY)
        public_key = original.credentials.ssh_public_key
        if (
            not isinstance(installer_key, str)
            or public_key is None
            or installer_key.strip().encode() != public_key.strip()
        ):
            raise StateError(
                "stored public key differs from the original installer input"
            )
        kubeconfig = original.credentials.kubeconfig
        if (
            kubeconfig is None
            or (installation_dir / INSTALLER_KUBECONFIG_PATH).read_bytes() != kubeconfig
        ):
            raise StateError("stored kubeconfig differs from the retained original")
        files = write_original_credentials(original.credentials, Path(temporary))
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            raise StateError("stored access health deadline has elapsed")
        execute(
            (
                "bash",
                "-c",
                CLUSTER_HEALTH_SCRIPT,
                "cluster-target",
                str(root / INSTALLER_SHELL_LIBRARY),
                str(installation_dir),
                str(remaining) + "s",
                run_id,
                str(files["kubeconfig"]),
                original_source,
            ),
            input_text=json.dumps(resolved),
            timeout=remaining,
        )
        proof = _fresh_receipt(proof_path, before_proof)
        validate_target_proofs(
            proof,
            resolved_input=resolved,
            retained_identity=_receipt(installation_dir / RETAINED_IDENTITY_FILE),
            spec_schema=load_schema(root / "spec.schema"),
            receipt_schema=load_schema(
                root / "inventory/ci/cluster-created.schema.json"
            ),
            run_id=run_id,
        )
    return {
        "credentials": document_from_receipt(original),
        "accessFileGates": list(ACCESS_FILE_GATE_IDS),
        "storedKubeconfigSHA256": hashlib.sha256(kubeconfig).hexdigest(),
        "healthGates": list(TARGET_GATE_IDS),
        "targetProofs": proof,
    }


def retain_installed_credentials(
    repository: StateRepository,
    fqdn: str,
    installation_dir: Path,
    run_id: str,
    *,
    attempt_directory: Path,
    attempt_identity: Mapping[str, object],
) -> CredentialReceipt | None:
    """Store the kubeconfig of a finished install whose later checks failed.

    :param repository: State backend bound to the state project and its ref.
    :param fqdn: Exact cluster FQDN bound by its original manifest.
    :param installation_dir: Original installer directory on the retained volume.
    :param run_id: Run identity passed to install_cluster.sh as --run-id.
    :param attempt_directory: Private access directory for this original attempt.
    :param attempt_identity: Original producing pipeline and source identity.
    :returns: Credential receipt, or None when this run did not finish the install.
    :raises StateConflict: A different kubeconfig is already stored.
    :raises StateError: Credential read-back or authorization fails.
    :raises OSError: auth/kubeconfig cannot be read.
    """
    if not installer_create_completed(installation_dir, run_id):
        return None
    return store_installed_credentials(
        repository,
        fqdn,
        installation_dir,
        attempt_directory=attempt_directory,
        attempt_identity=attempt_identity,
    )


def _go_quoted(value: str) -> str:
    """Return value as Go's %q (strconv.Quote) writes it, without the quotes."""
    escaped = []
    for character in value:
        if character in GO_NAMED_ESCAPES:
            escaped.append(GO_NAMED_ESCAPES[character])
        elif character.isprintable():
            escaped.append(character)
        elif ord(character) < 0x80:
            escaped.append(f"\\x{ord(character):02x}")
        elif ord(character) < 0x10000:
            escaped.append(f"\\u{ord(character):04x}")
        else:
            escaped.append(f"\\U{ord(character):08x}")
    return "".join(escaped)


def _zap_quoted(value: str) -> str:
    """Return value as zap's JSON encoder writes a string, without the quotes."""
    escaped = []
    for character in value:
        if character in ZAP_NAMED_ESCAPES:
            escaped.append(ZAP_NAMED_ESCAPES[character])
        elif ord(character) < 0x20:
            escaped.append(f"\\u{ord(character):04x}")
        else:
            escaped.append(character)
    return "".join(escaped)


def _json_quoted(value: str) -> str:
    """Return value as Python's json.dumps writes a string, without the quotes."""
    return json.dumps(value)[1:-1]


def _escaped_forms(value: str) -> set[str]:
    """Return value and its escapes, nested PRIVATE_ESCAPE_DEPTH deep.

    The escapes are Python's JSON, Go's %q and zap's JSON. The native installer
    log Go-quotes msg and a provider record inside msg is zap JSON, so a value
    with a quote, a backslash, a control or a non-ASCII character is published
    escaped unless each escaped form is redacted too.
    """
    forms = level = {value}
    for _ in range(PRIVATE_ESCAPE_DEPTH):
        level = {
            escape(item)
            for item in level
            for escape in (_json_quoted, _go_quoted, _zap_quoted)
        }
        forms = forms | level
    return forms


def _private_values(
    resolved: Mapping[str, object], environment: Mapping[str, str]
) -> tuple[str, ...]:
    """Resolve existing explicit redaction values without opening credential files.

    Each value is returned with its escaped forms (_escaped_forms), so every
    sanitizer that receives these values also redacts the escaped text.

    :param resolved: Original in-memory resolved deployment request.
    :param environment: Caller-owned CI values.
    :returns: Unique private values and their escaped forms, longest first,
        excluding runner feature flags.
    """
    values = [
        value
        for key, value in resolved.items()
        if key
        in (
            "PRISM_CENTRAL_PASSWORD_FILE",
            "OPENSHIFT_PULL_SECRET_FILE",
            "STATE_WRITE_AUTH_FILE",
        )
        and isinstance(value, str)
        and value
    ]
    values.extend(
        value
        for key, value in environment.items()
        if not key.startswith(RUNNER_FEATURE_FLAG_PREFIX)
        and any(word in key.upper() for word in ("TOKEN", "PASSWORD", "SECRET"))
        and value
    )
    values.extend(_build_log_secrets(environment))
    forms = {form for value in values for form in _escaped_forms(value)}
    return tuple(sorted(forms, key=len, reverse=True))


def _stamp(epoch: Callable[[], float]) -> str:
    """Preserve UTC precision when closing persisted allocation intervals.

    :param epoch: Injected UTC epoch clock.
    :returns: Explicit timezone-bearing observation time.
    """
    return datetime.fromtimestamp(epoch(), UTC).isoformat()


@dataclass
class EvidenceWriter:
    """Publish only sanitized artifacts under one exact operation binding.

    :param root: Fresh phase evidence directory.
    :param binding: Candidate/run/original-target/generation identity.
    :param secrets: Explicit redaction values.
    """

    root: Path
    binding: Mapping[str, object]
    secrets: tuple[str, ...]

    def text(self, name: str, text: str, observed_at: str) -> dict[str, object]:
        """Write sanitized bytes and return their actual digest reference.

        :param name: Controlled root-relative artifact basename.
        :param text: Observer output before redaction.
        :param observed_at: Actual observer timestamp.
        :returns: Exact artifact reference.
        """
        return self._write(name, sanitize_output(text, self.secrets), observed_at)

    def json_text(
        self, name: str, value: object, observed_at: str
    ) -> dict[str, object]:
        """Write decoded JSON with every string sanitized, keeping it valid JSON.

        :param name: Controlled root-relative artifact basename.
        :param value: Decoded JSON observation that may hold free text.
        :param observed_at: Actual observer timestamp.
        :returns: Exact artifact reference.
        """
        encoded = json.dumps(
            sanitize_json(value, self.secrets),
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
        return self._write(name, encoded + "\n", observed_at)

    def _write(self, name: str, text: str, observed_at: str) -> dict[str, object]:
        """Write already sanitized text owner-only and return its reference.

        :param name: Controlled root-relative artifact basename.
        :param text: Sanitized artifact content.
        :param observed_at: Actual observer timestamp.
        :returns: Exact artifact reference.
        """
        destination = self.root / name
        destination.write_text(text, encoding="utf-8")
        destination.chmod(0o600)
        return artifact_record(self.root, destination, self.binding, observed_at)

    def document(self, name: str, value: object, observed_at: str) -> dict[str, object]:
        """Write a JSON observation without altering its semantic values.

        :param name: Controlled artifact basename.
        :param value: Sanitized semantic observation.
        :param observed_at: Actual observation timestamp.
        :returns: Exact artifact reference.
        :raises ClusterSmokeError: Redaction would alter a semantic receipt.
        """
        encoded = json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n"
        if sanitize_output(encoded, self.secrets) != encoded:
            raise ClusterSmokeError(
                "semantic operation evidence contains a private value"
            )
        return self.text(name, encoded, observed_at)


def _read_log(directory: Path, relative: object) -> str:
    """Read only an original bounded ordinary log beneath the retained directory.

    :param directory: Original installer workspace.
    :param relative: Relative path supplied by its lifecycle observer.
    :returns: Original log text; an individually empty stream is valid.
    :raises ClusterSmokeError: The log is missing, escapes or is oversized.
    """
    path = directory / str(relative)
    if (
        not path.resolve().is_relative_to(directory.resolve())
        or any(item.is_symlink() for item in (path, *path.parents))
        or not path.is_file()
        or path.stat().st_size > MAX_EVIDENCE_BYTES
    ):
        raise ClusterSmokeError("native installer log is unavailable")
    return path.read_text(encoding="utf-8")


def _target_snapshot(
    writer: EvidenceWriter,
    phase: str,
    receipt: Mapping[str, object],
    target: Mapping[str, object],
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """Bind a shared-verifier target bundle and its unchanged health receipt.

    :param writer: Current phase artifact owner.
    :param phase: before or after.
    :param receipt: Existing created-cluster receipt.
    :param target: Shared target verifier's sanitized raw observations.
    :returns: Snapshot and seven named references to the actual observation bundle.
    """
    stamp = str(target["observedAt"])
    evidence = writer.document(phase + "-target.json", target, stamp)
    health = writer.document(
        phase + "-cluster.json", receipt, str(receipt["observedAt"])
    )
    snapshot = {
        "state": "healthy",
        "observedAt": stamp,
        "runID": writer.binding["runID"],
    }
    observation = writer.document(phase + "-snapshot.json", snapshot, stamp)
    proofs = [
        {
            **{key: proof[key] for key in ("gate", "status", "order", "observedAt")},
            "binding": dict(writer.binding),
            "evidence": evidence,
        }
        for proof in target["proofs"]
    ]
    return {
        "state": "healthy",
        "observedAt": stamp,
        "evidence": observation,
        "clusterReceipt": health,
    }, proofs


@dataclass(frozen=True, slots=True)
class InstallerLogs:
    """Retain available diagnostics separately from passing operation evidence.

    :param references: Existing artifact records for observed log sources.
    :param other_warnings: Warning lines in openshift-install's own streams. They
        are recorded in observations and never counted by the smoke gate.
    :param errors: Controlled source names whose diagnostics could not be retained.
    :param native_log_produced: Whether the native observer reported a native log.
    :param failure_source: (log name, unredacted text) that _installer_failure
        summarizes: the native log, or stderr when no native log was read;
        None when neither was read.
    """

    references: Mapping[str, dict[str, object]] = field(default_factory=dict)
    other_warnings: int = 0
    errors: tuple[str, ...] = ()
    native_log_produced: bool = False
    failure_source: tuple[str, str] | None = field(default=None, repr=False)


def _installer_logs(
    writer: EvidenceWriter, raw: Mapping[str, object], directory: Path
) -> InstallerLogs:
    """Collect bounded current-run logs even when the native operation failed.

    :param writer: Current phase artifact owner.
    :param raw: Existing lifecycle owner's run-bound execution observations.
    :param directory: Original retained installer directory.
    :returns: Sanitized references, source warnings and unavailable source names.
    """
    logs = raw.get("logs")
    if not isinstance(logs, Mapping):
        return InstallerLogs(errors=("logs",))
    finished = _installer_finished_at(raw)
    references: dict[str, dict[str, object]] = {}
    streams: dict[str, str] = {}
    native_text: str | None = None
    warnings = 0
    errors: list[str] = []
    native_produced = logs.get(InstallerStream.NATIVE_LOG) is not None
    for name, artifact in INSTALLER_LOG_ARTIFACTS.items():
        if name == InstallerStream.NATIVE_LOG and not native_produced:
            continue
        try:
            text = _read_log(directory, logs[name])
            if name == InstallerStream.NATIVE_LOG and logs.get(NATIVE_LOG_BEFORE):
                text = text.removeprefix(_read_log(directory, logs[NATIVE_LOG_BEFORE]))
            warnings += warning_count(text)
            references[name] = writer.text(artifact, text, finished)
            if name == InstallerStream.NATIVE_LOG:
                native_text = text
            else:
                streams[name] = text
        except (OSError, RuntimeError, ValueError, TypeError, LookupError):
            errors.append(name)
    if streams:
        try:
            references[INSTALLER_FRESH_OUTPUT] = writer.text(
                "installer-fresh.log",
                "".join(
                    streams.get(name, "")
                    for name in (InstallerStream.STDOUT, InstallerStream.STDERR)
                ),
                finished,
            )
        except (OSError, RuntimeError, ValueError, TypeError, LookupError):
            errors.append(INSTALLER_FRESH_OUTPUT)
    failure_source = (
        (InstallerStream.NATIVE_LOG, native_text)
        if native_text is not None
        else (InstallerStream.STDERR, streams[InstallerStream.STDERR])
        if InstallerStream.STDERR in streams
        else None
    )
    return InstallerLogs(
        references, warnings, tuple(errors), native_produced, failure_source
    )


def _installer_failure(
    logs: InstallerLogs, secrets: tuple[str, ...]
) -> dict[str, object] | None:
    """Summarize why this run's installer failed, redacted twice.

    The raw text is sanitized first; installer_failure_summary then redacts
    every string it decodes, since a private value escaped in the raw log is
    plain text again once decoded.

    :param logs: This run's collected installer logs.
    :param secrets: Explicit redaction values of the run.
    :returns: installer_failure_summary, or None when no installer log was read.
    """
    if logs.failure_source is None:
        return None
    source, text = logs.failure_source
    return installer_failure_summary(
        sanitize_output(text, secrets),
        source,
        lambda value: sanitize_output(value, secrets),
    )


def _installer_finished_at(raw: Mapping[str, object]) -> str:
    """Return the installer finish time recorded in the raw observation.

    :param raw: Existing lifecycle owner's run-bound execution observations.
    :returns: installerFinishedAt, else finishedAt, else startedAt.
    """
    for key in ("installerFinishedAt", "finishedAt"):
        if key in raw:
            return str(raw[key])
    return str(raw["startedAt"])


def _bootstrap_diagnostics(
    writer: EvidenceWriter, raw: Mapping[str, object], directory: Path
) -> dict[str, object] | None:
    """Publish this run's failed-create cloud-controller and network diagnostics.

    ocp_nutanix_collect_bootstrap_diagnostics merges the collector's
    CollectionResult into the raw observation; only the files that record names
    inside DIAGNOSTICS_DIRECTORY are published.

    :param writer: Current phase artifact owner.
    :param raw: Existing lifecycle owner's run-bound execution observations.
    :param directory: Original retained installer directory.
    :returns: None when no collection ran; otherwise the decoded record (None
        when it does not decode), the published artifact references, and the
        names that were not published.
    """
    recorded = raw.get(OBSERVATION_FIELD)
    if recorded is None:
        return None
    try:
        result = CollectionResult.from_record(recorded)
    except (TypeError, ValueError, LookupError):
        return {
            "record": None,
            "artifacts": {},
            "errors": [BOOTSTRAP_DIAGNOSTICS_INVALID_RECORD],
        }
    references: dict[str, dict[str, object]] = {}
    errors: list[str] = []
    names = () if result.summary is None else (result.summary, *result.logs)
    for name in names:
        if NAME_PATTERN.fullmatch(name) is None:
            errors.append(BOOTSTRAP_DIAGNOSTICS_INVALID_NAME)
            continue
        try:
            text = _read_log(directory, DIAGNOSTICS_DIRECTORY + "/" + name)
            published = BOOTSTRAP_DIAGNOSTICS_PREFIX + name
            if name == result.summary:
                references[name] = writer.json_text(
                    published, json.loads(text), result.collected_at
                )
            else:
                references[name] = writer.text(published, text, result.collected_at)
        except (OSError, RuntimeError, ValueError, TypeError, LookupError):
            errors.append(name)
    return {"record": result.record(), "artifacts": references, "errors": errors}


def _installer_evidence(
    writer: EvidenceWriter,
    raw: Mapping[str, object],
    directory: Path,
    relative: str,
    logs: InstallerLogs,
) -> tuple[dict[str, object], dict[str, object]]:
    """Package actual child, collected logs and independently observed Prism records.

    :param writer: Current phase artifact owner.
    :param raw: Existing lifecycle owner's run-bound execution observations.
    :param directory: Original retained installer directory.
    :param relative: Original workspace-relative directory.
    :param logs: Already collected diagnostics, never proof of successful execution.
    :returns: Installer and Prism evidence conforming to the approved schema.
    :raises ClusterSmokeError: Actual child or required fresh logs are unavailable.
    """
    process = raw.get("process")
    if not isinstance(process, Mapping):
        raise ClusterSmokeError("actual retained installer child was not observed")
    started, finished = str(raw["startedAt"]), str(raw["installerFinishedAt"])
    required = {InstallerStream.STDOUT, InstallerStream.STDERR, INSTALLER_FRESH_OUTPUT}
    if logs.errors or not required <= logs.references.keys():
        raise ClusterSmokeError("native installer log is unavailable")
    fresh_output = logs.references[INSTALLER_FRESH_OUTPUT]
    if not fresh_output["size"]:
        raise ClusterSmokeError("actual installer produced no fresh output")
    native = logs.references.get(InstallerStream.NATIVE_LOG)
    if logs.native_log_produced and (native is None or not native["size"]):
        raise ClusterSmokeError("native installer log has no fresh execution bytes")
    child = {
        **{
            key: process[key]
            for key in (
                "pid",
                "executable",
                "sha256",
                "version",
                "arguments",
                "startedAt",
            )
        },
        "gate": INSTALLER_GATE_IDS[0],
        "status": "passed",
        "binding": dict(writer.binding),
        "directory": relative,
        "processEvidence": writer.document(
            "installer-process.json", process, str(process["startedAt"])
        ),
        INSTALLER_FRESH_OUTPUT: fresh_output,
    }
    installer = {
        "started": child,
        "logs": {
            "gate": INSTALLER_GATE_IDS[1],
            "status": "passed",
            "binding": dict(writer.binding),
            "startedAt": started,
            "finishedAt": finished,
            **{
                name: logs.references[name]
                for name in (InstallerStream.STDOUT, InstallerStream.STDERR)
            },
            "nativeLogProduced": logs.native_log_produced,
            InstallerStream.NATIVE_LOG: native,
        },
    }
    prism = raw["prism"]
    observations = [
        decode_json(_read_log(directory, path).encode())
        for path in (prism["before"], *prism["duringOrAfter"])
    ]
    references = [
        writer.document(f"prism-{index}.json", value, str(value["observedAt"]))
        for index, value in enumerate(observations)
    ]
    before_ids = {vm["uuid"] for vm in observations[0]["vms"]}
    after_ids = {vm["uuid"] for value in observations[1:] for vm in value["vms"]}
    return installer, {
        "gate": INSTALLER_GATE_IDS[2],
        "status": "passed",
        "binding": dict(writer.binding),
        "before": references[0],
        "duringOrAfter": references[1:],
        "newlyOwnedVMs": sorted(after_ids - before_ids),
    }


def installed_candidate(installation_dir: Path) -> bool:
    """Tell whether an earlier native create already left a cluster in this directory.

    A create then verifies that cluster instead of reaching the native installer.
    """
    return any(
        (installation_dir / name).exists()
        for name in (INSTALLER_METADATA_PATH, INSTALLER_KUBECONFIG_PATH)
    )


def _checkpoint(
    repository: StateRepository,
    workspace_root: Path,
    directory: Path,
    storage: StorageIdentity,
    run: Mapping[str, str],
    result: str,
    operation: Mapping[str, object],
    *,
    preserve_original_evidence: Callable[[Path], None] | None = None,
) -> StateSnapshot:
    """Capture and independently read back the original directory under its lock.

    :param repository: Delivered original-state backend.
    :param workspace_root: Existing retained mount.
    :param directory: Original installer directory.
    :param storage: Independently observed original PVC/PV identities.
    :param run: Existing candidate job identity, retaining one run ID.
    :param result: Actual prepared/creating/created/failed state.
    :param operation: Original deadline and shared allocation accounting.
    :param preserve_original_evidence: Optional retention before the first native create.
    :returns: Accepted state generation, independently read after checkpoint.
    :raises ClusterSmokeError: Checkpoint read-back does not match delivered bytes.
    """
    with operation_lock(directory):
        retained = _receipt(directory / RETAINED_IDENTITY)
        previous = repository.read(str(retained["clusterFQDN"]))
        if preserve_original_evidence is not None:
            preserve_original_evidence(directory)
        manifest = capture_manifest(
            workspace_root,
            directory.relative_to(workspace_root).as_posix(),
            retained,
            storage,
            run,
            generation=previous.manifest.generation + 1 if previous else 1,
            previous_generation=previous.manifest.generation if previous else 0,
            previous_commit=previous.commit if previous else None,
            dependencies=previous.manifest.document["dependencies"] if previous else (),
            operation_result=result,
            operation=operation,
            schema=repository.schema,
            spec_schema=repository.spec_schema,
        )
        saved = repository.checkpoint(manifest, previous).snapshot
        observed = repository.read(manifest.fqdn)
        if observed != saved:
            raise ClusterSmokeError("state checkpoint independent read-back differs")
        verify_workspace(workspace_root, observed.manifest, storage)
        return observed


def _cleanup(
    root: Path,
    directory: Path,
    private: Path,
    raw: Mapping[str, object] | None,
    stages: StageOutput,
    fqdn: str,
    relative: str,
    run_id: str,
    epoch: Callable[[], float],
) -> dict[str, object]:
    """Independently observe process, private-directory and lock release.

    :param root: Exact source checkout.
    :param directory: Original installer directory, intentionally retained.
    :param private: Exact temporary directory after its context exits.
    :param raw: Actual lifecycle cleanup observations, if available.
    :param stages: Existing bounded process owner for cleanup reads.
    :param fqdn: Intentionally retained target.
    :param relative: Intentionally retained workspace directory.
    :param run_id: Existing operation identity.
    :param epoch: Observation clock.
    :returns: Honest temporary resource and lock observations, including leftovers.
    """
    temporary = [{"kind": "directory", "identity": private.name}]
    remaining = list(temporary) if private.exists() else []
    groups = raw.get("cleanup", {}) if raw else {}
    monitor_directory = groups.get("temporaryDirectory")
    if monitor_directory is not None:
        selected = directory / str(monitor_directory)
        resource = {"kind": "directory", "identity": str(monitor_directory)}
        temporary.append(resource)
        if (
            not selected.resolve().is_relative_to(directory.resolve())
            or selected.exists()
            or selected.is_symlink()
        ):
            remaining.append(resource)
    for group in {
        groups.get(key) for key in ("processGroup", "monitorProcessGroup")
    } - {None}:
        resource = {"kind": "process-group", "identity": str(group)}
        temporary.append(resource)
        try:
            result = stages.run(
                "cleanup-processes",
                (
                    "bash",
                    "-c",
                    'source "$1"; ci_process_group_members "$2"',
                    "cluster-cleanup",
                    str(root / "scripts/lib/bash/core/signals.bash"),
                    str(group),
                ),
                timeout=30,
                cleaning=True,
            )
            if result.stdout.strip():
                remaining.append(resource)
        except (OSError, RuntimeError, ValueError):
            remaining.append(resource)
    lock_released = False
    try:
        if directory.parent.is_dir():
            with operation_lock(directory):
                lock_released = True
    except (OSError, RuntimeError, ValueError):
        remaining.append({"kind": "lock", "identity": relative})
    return {
        "runID": run_id,
        "observedAt": _stamp(epoch),
        "temporaryResources": temporary,
        "remainingResources": remaining,
        "lockReleased": lock_released,
        "retainedCluster": fqdn,
        "retainedWorkspace": relative,
    }


def run_cluster_smokes(
    root: Path,
    resolved: Mapping[str, object],
    installation_dir: Path,
    output: Path,
    environment: Mapping[str, str],
    *,
    limits: OperationLimits,
    deadline_epoch: int,
    run_id: str,
    workspace_root: Path,
    storage: StorageIdentity,
    repository: StateRepository,
    execute: NativeRunner = run_command,
    identity: RunIdentity | None = None,
    pod_uid: str | None = None,
    preserve_original_evidence: Callable[[Path], None] | None = None,
    now: Callable[[], float] = time.monotonic,
    epoch: Callable[[], float] = time.time,
    timeout: str | None = None,
) -> tuple[int, ...]:
    """Run initial create-or-healthy-noop and repeat against one original workspace.

    :param root: Exact candidate checkout.
    :param resolved: Validated request containing the selected deployment values.
    :param installation_dir: Original directory on the retained volume.
    :param output: Fresh sanitized evidence root, outside retained state.
    :param environment: Explicit native CI inputs.
    :param limits: Explicit immutable lifecycle allocations.
    :param deadline_epoch: Caller-owned absolute UTC deadline for the whole journey.
    :param run_id: One nonempty original run ID, unchanged across both requests.
    :param workspace_root: Existing original volume mount.
    :param storage: Independently observed PVC/PV identities.
    :param repository: Delivered state backend bound to its approved project/ref.
    :param execute: Existing native process runner, injectable for fixture tests.
    :param identity: Optional already verified native job identity.
    :param pod_uid: Optional already verified native runner Pod UID.
    :param preserve_original_evidence: Optional native evidence retention before create.
    :param now: Monotonic clock used for budget accounting.
    :param epoch: UTC clock used for absolute deadline and observations.
    :param timeout: Optional create cap; cannot extend the configured allocation.
    :returns: In-memory exception counts derived from each accepted operation.
    :raises ClusterSmokeError: Any lifecycle, target, evidence or cleanup gate fails.
    """
    spec_schema = load_schema(root / "spec.schema")
    validate_input(
        resolved, spec_schema, mode=InputMode.RESOLVED, expected_action="create"
    )
    cluster = resolved["cluster"]
    if not run_id.strip():
        raise ClusterSmokeError("run identity is empty")
    create_cap = limits.create_seconds
    if timeout is not None:
        duration = re.fullmatch(r"([1-9][0-9]*)([smh])", timeout)
        if duration is None:
            raise ValueError(
                "installer timeout requires positive seconds, minutes or hours"
            )
        create_cap = min(
            create_cap,
            int(duration[1]) * {"s": 1, "m": 60, "h": 3600}[duration[2]],
        )
    consumer_started = now()
    budget = OperationBudget(deadline_epoch, now, epoch, limits=limits)
    budget.start()
    for path in (workspace_root, installation_dir, output):
        if not path.is_absolute() or any(
            item.is_symlink() for item in (path, *path.parents)
        ):
            raise ValueError(
                "original workspace and evidence require ordinary absolute paths"
            )
    if (
        not workspace_root.is_dir()
        or installation_dir == workspace_root
        or not installation_dir.is_relative_to(workspace_root)
        or output.exists()
        or output.is_relative_to(installation_dir)
        or installation_dir.is_relative_to(output)
    ):
        raise ValueError("fresh evidence must remain outside original retained state")
    relative = installation_dir.relative_to(workspace_root).as_posix()
    fqdn = str(cluster["name"]) + "." + str(cluster["baseDomain"])
    project = project_name(root)
    scan_seconds = required_positive_integer(
        environment, ci_key(project, EVIDENCE_SCAN_TIMEOUT)
    )
    if identity is None or pod_uid is None:
        identity, pod_uid = resolve_run_identity(
            root,
            environment,
            project,
            Path(required_env(environment, ci_key(project, BOOTSTRAP_KUBECONFIG))),
            required_env(environment, ci_key(project, CI_NAMESPACE)),
            required_env(environment, "TOOLBOX_CANDIDATE_IMAGE"),
            deadline=min(budget.deadline, now() + budget.remaining("combined")),
        )
    job_id, job_name = (
        required_env(environment, "CI_JOB_ID"),
        required_env(environment, "CI_JOB_NAME"),
    )
    run = {
        "runID": run_id,
        "pipelineID": identity.pipeline_id,
        "jobID": job_id,
        "standardsRevision": identity.standards_revision,
        "runnerDigest": identity.runner_digest,
    }
    repository.deadline = min(repository.deadline, budget.deadline)
    tools = all(
        shutil.which(command)
        for command in (
            "bash",
            "python3",
            "jq",
            "curl",
            "dig",
            "flock",
            "timeout",
            "gitleaks",
        )
    )
    if not tools:
        raise ClusterSmokeError("required collector tools are unavailable")
    private_values = _private_values(resolved, environment)
    serialized = json.dumps(dict(resolved)) + "\n"
    operation_schema = load_schema(
        root / "inventory/ci/installer-operation.schema.json"
    )
    created_schema = load_schema(root / "inventory/ci/cluster-created.schema.json")
    budget.combined_used += now() - consumer_started
    original_infrastructure: str | None = None
    accepted_counts: list[int] = []
    for request, filename in COLLECTOR_PHASES:
        phase_output = output / request
        phase_output.mkdir(parents=True, mode=0o700)
        # Stage output mixes our ci_log lines with openshift-install/ccoctl lines;
        # only our own warning lines reach stages.warnings.
        stage_warnings = WarningTally()
        stages = StageOutput(
            phase_output, private_values, budget.deadline, execute, stage_warnings, now
        )
        started = _stamp(epoch)
        error: BaseException | None = None
        raw: Mapping[str, object] | None = None
        observer_before: tuple[tuple[int, ...] | None, ...] | None = None
        installer_logs = InstallerLogs()
        bootstrap_diagnostics: dict[str, object] | None = None
        accepted_warnings = 0
        before_receipt = before_target = after_receipt = after_target = None
        snapshot = None
        branch = BRANCH_NOOP
        before_time = started
        cleanup: dict[str, object] = {}
        private_path: Path | None = None
        negative_passed = False
        pending = phase_output / PENDING_OPERATION_RECEIPT
        state_write_started = False
        checkpoint_error: str | None = None
        accounting = PhaseAccounting(budget, now(), budget.combined_used)

        def native(
            stage: str,
            arguments: tuple[str, ...],
            allocation: str,
            phase: PhaseAccounting = accounting,
            stage_output: StageOutput = stages,
        ) -> None:
            """Charge this native stage to its single shared allocation."""
            phase.refresh()
            limit = phase.budget.remaining(allocation)
            began = now()
            try:
                stage_output.run(
                    stage,
                    arguments,
                    secret=serialized,
                    timeout=min(limit, create_cap) if allocation == "create" else limit,
                )
            finally:
                elapsed = now() - began
                if allocation != OperationAllocation.COMBINED:
                    phase.noncombined_used += elapsed
                if allocation == OperationAllocation.NOOP:
                    phase.budget.noop_used += elapsed
                phase.refresh()

        def checkpoint(
            result: str,
            active_allocation: OperationAllocation = OperationAllocation.COMBINED,
            phase: PhaseAccounting = accounting,
        ) -> StateSnapshot:
            """Use the same remaining allocation for state writes and read-back."""
            phase.refresh()
            limit = phase.budget.remaining("combined")
            repository.deadline = min(phase.budget.deadline, now() + limit)
            try:
                return _checkpoint(
                    repository,
                    workspace_root,
                    installation_dir,
                    storage,
                    run,
                    result,
                    phase.budget.checkpoint(
                        identity.commit, active_allocation=active_allocation
                    ),
                    preserve_original_evidence=(
                        preserve_original_evidence if result == "creating" else None
                    ),
                )
            finally:
                phase.refresh()

        try:
            with (
                recoverable_signals(),
                tempfile.TemporaryDirectory(prefix="cluster-smoke-") as private,
            ):
                private_path = Path(private)
                lifecycle = private_path / "lifecycle.json"
                arguments = (
                    "env",
                    "CI_COMMIT_SHA=" + identity.commit,
                    "bash",
                    "-c",
                    'exec bash "$1" "${@:3}" >"$2"',
                    "cluster-smoke",
                    str(root / "install_cluster.sh"),
                    str(lifecycle),
                    "--action",
                    "create",
                    "--installation-dir",
                    str(installation_dir),
                    "--input",
                    "-",
                    "--apply",
                    "--confirm-create",
                    fqdn,
                    "--timeout",
                    str(min(create_cap, budget.remaining("combined"))) + "s",
                    "--run-id",
                    run_id,
                    # Written by release.mirror, a need of cluster.install (C1).
                    "--release-mirror-receipt",
                    str(root / RELEASE_MIRROR_RECEIPT),
                )
                repository.deadline = min(
                    budget.deadline, now() + budget.remaining("combined")
                )
                previous = repository.read(fqdn)
                original_source = ""
                if (
                    request == INITIAL_REQUEST
                    and previous is not None
                    and previous.manifest.document["run"]["runID"] == run_id
                ):
                    budget = restore_operation_budget(
                        previous,
                        environment,
                        run_id=run_id,
                        deadline_epoch=deadline_epoch,
                        started=consumer_started,
                        deadline=repository.deadline,
                        now=now,
                        epoch=epoch,
                        limits=limits,
                    )
                    accounting.budget = budget
                    accounting.started = now()
                    accounting.combined_at_start = budget.combined_used
                    stages.deadline = budget.deadline
                    repository.deadline = min(
                        budget.deadline, now() + budget.remaining("combined")
                    )
                if previous is not None:
                    with operation_lock(installation_dir):
                        if request == INITIAL_REQUEST:
                            accounting.refresh()
                            previous = checkpoint_operation_budget(
                                repository,
                                previous,
                                budget,
                                run,
                                source_commit=identity.commit,
                            )
                        verify_workspace(workspace_root, previous.manifest, storage)
                        original_source = previous.manifest.document["identity"][
                            "sourceCommit"
                        ]
                healthy_candidate = installed_candidate(installation_dir)
                if request == REPEAT_REQUEST and not healthy_candidate:
                    raise ClusterSmokeError(
                        "repeat lost the original installed cluster"
                    )
                if healthy_candidate:
                    state_write_started = True
                    health_path = installation_dir / CLUSTER_CREATED_PROOF
                    target_path = installation_dir / TARGET_OBSERVATIONS_PROOF
                    before_health = _receipt_signature(health_path)
                    before_proofs = _receipt_signature(target_path)
                    native(
                        "before-target",
                        (
                            "bash",
                            "-c",
                            CLUSTER_HEALTH_SCRIPT,
                            "cluster-target",
                            str(root / INSTALLER_SHELL_LIBRARY),
                            str(installation_dir),
                            str(budget.remaining("combined")) + "s",
                            run_id,
                            "",
                            original_source,
                        ),
                        "combined",
                    )
                    before_receipt = _fresh_receipt(health_path, before_health)
                    before_target = _fresh_receipt(target_path, before_proofs)
                    before_time = str(before_target["observedAt"])
                else:
                    if previous is not None and previous.manifest.document[
                        "operationResult"
                    ] in (
                        "creating",
                        "failed",
                        "created",
                    ):
                        raise ClusterSmokeError(
                            "original unfinished operation requires recovery; create is refused"
                        )
                    if not installation_dir.exists():
                        prepare_arguments = list(arguments)
                        prepare_arguments[
                            prepare_arguments.index("--confirm-create")
                        ] = "--confirm-prepare"
                        native(
                            "prepare",
                            (*prepare_arguments, "--prepare-only"),
                            "combined",
                        )
                    state_write_started = True
                    checkpoint("creating", OperationAllocation.CREATE)
                    branch = BRANCH_CREATED
                allocation = (
                    "create"
                    if branch == BRANCH_CREATED
                    else ("noop" if request == REPEAT_REQUEST else "combined")
                )
                operation_arguments = list(arguments)
                if healthy_candidate and original_source:
                    operation_arguments.extend(("--original-source", original_source))
                operation_arguments[operation_arguments.index("--timeout") + 1] = (
                    str(min(create_cap, budget.remaining(allocation))) + "s"
                )
                observer_paths = tuple(
                    installation_dir / relative
                    for relative in (
                        CLUSTER_CREATED_PROOF,
                        TARGET_OBSERVATIONS_PROOF,
                        INSTALLER_OPERATION_RAW,
                    )
                )
                observer_before = tuple(
                    _receipt_signature(path) for path in observer_paths
                )
                if allocation == OperationAllocation.NOOP:
                    checkpoint("created", OperationAllocation.NOOP)
                native("lifecycle", tuple(operation_arguments), allocation)
                lifecycle_result = _receipt(lifecycle)
                expected_status = "succeeded" if branch == BRANCH_CREATED else "no-op"
                if (
                    lifecycle_result.get("status") != expected_status
                    or lifecycle_result.get("action") != "create"
                    or lifecycle_result.get("cluster") != fqdn
                    or lifecycle_result.get("installationDirectory")
                    != str(installation_dir)
                    or lifecycle_result.get("installerOwnedVMWorkflow") is not True
                    or lifecycle_result.get("retainedState") is not True
                ):
                    raise ClusterSmokeError(
                        "native lifecycle result contradicts the selected branch"
                    )
                after_receipt, after_target, observed = (
                    _fresh_receipt(path, previous)
                    for path, previous in zip(
                        observer_paths, observer_before, strict=True
                    )
                )
                if observed.get("runID") != run_id or observed.get("branch") != branch:
                    raise ClusterSmokeError(
                        "native operation observation identity differs"
                    )
                raw = observed
                state_write_started = True
                snapshot = checkpoint("created")
        except (
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            LookupError,
            SystemExit,
        ) as failure:
            error = failure
            if state_write_started:
                # This run's finished install stays created when later checks fail.
                operation_result = (
                    "created"
                    if installer_create_completed(installation_dir, run_id)
                    else "failed"
                )
                try:
                    snapshot = checkpoint(operation_result)
                except (
                    OSError,
                    RuntimeError,
                    ValueError,
                    TypeError,
                    LookupError,
                ) as checkpoint_failure:
                    # Preserve the last accepted generation and all original files.
                    checkpoint_error = type(checkpoint_failure).__name__
            if raw is None and observer_before is not None:
                try:
                    observed = _fresh_receipt(
                        installation_dir / INSTALLER_OPERATION_RAW,
                        observer_before[-1],
                    )
                    if (
                        observed.get("runID") == run_id
                        and observed.get("branch") == branch
                        and str(observed.get("startedAt", "")) >= started
                    ):
                        raw = observed
                except (OSError, RuntimeError, ValueError, TypeError, LookupError):
                    pass
        finally:
            if private_path is not None:
                cleanup = _cleanup(
                    root,
                    installation_dir,
                    private_path,
                    raw,
                    stages,
                    fqdn,
                    relative,
                    run_id,
                    epoch,
                )
            if not cleanup.get("lockReleased") or cleanup.get("remainingResources"):
                error = error or ClusterSmokeError(
                    "operation temporary-resource cleanup failed"
                )
        try:
            binding: dict[str, object] = {
                "sourceCommit": identity.commit,
                "runID": run_id,
                "pipelineID": identity.pipeline_id,
                "jobID": job_id,
                "podUID": pod_uid,
                "clusterFQDN": fqdn,
            }
            if snapshot is not None:
                original = snapshot.manifest.document["identity"]
                binding.update(
                    inputFingerprint=original["inputFingerprint"],
                    infrastructureID=original["infrastructureID"],
                    stateGeneration=snapshot.manifest.generation,
                )
            writer = EvidenceWriter(phase_output, binding, private_values)
            if raw is not None and branch == BRANCH_CREATED:
                installer_logs = _installer_logs(writer, raw, installation_dir)
                bootstrap_diagnostics = _bootstrap_diagnostics(
                    writer, raw, installation_dir
                )
            if error is None and snapshot is not None:
                if (
                    original_infrastructure is not None
                    and original_infrastructure != original["infrastructureID"]
                ):
                    raise ClusterSmokeError(
                        "repeat replaced the original infrastructure identity"
                    )
                original_infrastructure = str(original["infrastructureID"])
                after, after_proofs = _target_snapshot(
                    writer, "after", after_receipt, after_target
                )
                target_proofs = {"after": after_proofs}
                if branch == BRANCH_NOOP:
                    before, before_proofs = _target_snapshot(
                        writer, "before", before_receipt, before_target
                    )
                    target_proofs["before"] = before_proofs
                    installer = prism = None
                else:
                    observed_before = {
                        "state": "absent",
                        "observedAt": before_time,
                        "runID": run_id,
                        "metadataExists": False,
                        "kubeconfigExists": False,
                    }
                    before = {
                        "state": "absent",
                        "observedAt": before_time,
                        "clusterReceipt": None,
                        "evidence": writer.document(
                            "before-snapshot.json", observed_before, before_time
                        ),
                    }
                    installer, prism = _installer_evidence(
                        writer, raw, installation_dir, relative, installer_logs
                    )
                stamp = _stamp(epoch)
                journal = {"runID": run_id, **raw["mutationJournal"]}
                document = {
                    "schemaVersion": "1.0.0",
                    "status": "passed",
                    "request": request,
                    "branch": branch,
                    "binding": binding,
                    "originalIdentity": original,
                    "stateManifest": writer.document(
                        "state-manifest.json", snapshot.manifest.document, stamp
                    ),
                    "workspace": {
                        key: snapshot.manifest.document["workspace"][key]
                        for key in ("claimUID", "volumeUID", "relativeDirectory")
                    },
                    "startedAt": started,
                    "finishedAt": stamp,
                    "deadlineEpoch": deadline_epoch,
                    "before": before,
                    "after": after,
                    "targetProofs": target_proofs,
                    "installer": installer,
                    "prism": prism,
                    "mutationJournal": {
                        "evidence": writer.document(
                            "mutation-journal.json", journal, stamp
                        ),
                        **{
                            key: journal[key]
                            for key in ("installerCreateInvocations", "vmMutationCalls")
                        },
                    },
                    "cleanup": {
                        **{
                            key: cleanup[key]
                            for key in (
                                "observedAt",
                                "temporaryResources",
                                "remainingResources",
                                "retainedCluster",
                                "retainedWorkspace",
                            )
                        },
                        "evidence": writer.document(
                            "cleanup.json", cleanup, str(cleanup["observedAt"])
                        ),
                    },
                    "evidenceSanitized": True,
                }
                validate_operation_receipt(
                    document,
                    artifact_root=phase_output,
                    operation_schema=operation_schema,
                    state_schema=repository.schema,
                    created_schema=created_schema,
                    spec_schema=spec_schema,
                    expected_binding=binding,
                    deadline_epoch=deadline_epoch,
                    resolved_input=resolved,
                    limits=limits,
                )
                accepted_warnings = COUNTED_INSTALLER_WARNINGS
                try:
                    validate_operation_receipt(
                        document,
                        artifact_root=phase_output,
                        operation_schema=operation_schema,
                        state_schema=repository.schema,
                        created_schema=created_schema,
                        spec_schema=spec_schema,
                        expected_binding={**binding, "runID": run_id + "-rejected"},
                        deadline_epoch=deadline_epoch,
                        resolved_input=resolved,
                        limits=limits,
                    )
                except OperationEvidenceError:
                    negative_passed = True
                if not negative_passed:
                    raise ClusterSmokeError(
                        "operation verifier accepted a mismatched run"
                    )
                writer.document(pending.name, document, stamp)
        except (OSError, RuntimeError, ValueError, TypeError, LookupError) as failure:
            error = error or failure
        # A failure after this run's create completed is not the installer's.
        # It is summarized only when the run already failed, so a failing
        # summary keeps that error and records its own type with no summary;
        # the observations, the smoke record and the pending-file cleanup run.
        installer_failure = None
        summary_error: str | None = None
        if error is not None:
            try:
                if not installer_create_completed(installation_dir, run_id):
                    installer_failure = _installer_failure(
                        installer_logs, private_values
                    )
            except (
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                LookupError,
            ) as summary_failure:
                summary_error = type(summary_failure).__name__
        details = {
            "request": request,
            "branch": branch,
            "runID": run_id,
            "clusterFQDN": fqdn,
            "deadlineEpoch": deadline_epoch,
            "cleanup": cleanup,
            ERROR_TYPE_FIELD: type(error).__name__ if error else None,
            "checkpointErrorType": checkpoint_error,
            "installerLogs": installer_logs.references,
            INSTALLER_FAILURE_FIELD: installer_failure,
            INSTALLER_FAILURE_ERROR_FIELD: summary_error,
            OBSERVATION_FIELD: bootstrap_diagnostics,
            OTHER_WARNINGS_FIELD: {
                OTHER_WARNINGS_INSTALLER: installer_logs.other_warnings,
                OTHER_WARNINGS_STAGES: stage_warnings.other,
            },
        }
        # Every string is sanitized, as EvidenceWriter.json_text does; that
        # writer may not exist yet when the run failed before its binding.
        (phase_output / COLLECTOR_OBSERVATIONS).write_text(
            json.dumps(sanitize_json(details, private_values), sort_keys=True) + "\n",
            encoding="utf-8",
        )
        accounting.refresh()
        sanitized, scan_warnings = False, 0
        try:
            # Start scanning only when its configured bound fits the allocation.
            if budget.remaining("combined") < scan_seconds:
                raise ClusterSmokeError(
                    "insufficient original budget for evidence scanning"
                )
            sanitized, scan_warnings = _scan(phase_output, timeout=scan_seconds)
        except (OSError, RuntimeError, ValueError, TypeError, LookupError) as failure:
            error = error or failure
        accounting.refresh()
        if budget.combined_used > limits.combined_seconds:
            error = error or ClusterSmokeError(
                "shared verification and cleanup allocation expired"
            )
        if epoch() > deadline_epoch:
            error = error or ClusterSmokeError("original acceptance deadline expired")
        if pending.exists() and error is None:
            # The finish covers cleanup, evidence validation and the completed scan.
            document["finishedAt"] = _stamp(epoch)
            writer.document(pending.name, document, document["finishedAt"])
        record = make_smoke_record(
            job=job_name,
            smoke_class="protected-live",
            identity=identity,
            job_id=job_id,
            run_id=run_id,
            candidate_digest=identity.runner_digest,
            checks={
                "startup": bool(pod_uid),
                "tools": tools,
                "entrypoint": error is None,
                "negative_path": negative_passed,
                "readback": error is None and snapshot is not None,
                "cleanup": bool(cleanup.get("lockReleased"))
                and not cleanup.get("remainingResources"),
            },
            warnings=stages.warnings + scan_warnings,
            accepted_warning_count=accepted_warnings,
            skipped_required_tests=0,
            remaining_resources=[
                str(resource["kind"]) + "/" + str(resource["identity"])
                for resource in cleanup.get(
                    "remainingResources",
                    [{"kind": "unknown", "identity": "cleanup-unobserved"}],
                )
            ],
            evidence_sanitized=sanitized,
        )
        write_smoke(output.parent / COLLECTOR_SMOKE_DIRECTORY / filename, record)
        if pending.exists():
            if error is None and record["status"] == SmokeStatus.PASSED:
                pending.rename(phase_output / OPERATION_RECEIPT)
            else:
                pending.unlink()
        if isinstance(error, SystemExit):
            raise error
        if error is not None or record["status"] != SmokeStatus.PASSED:
            # The summary is also in observations.json, so it reaches the job
            # log only after the evidence scan of that file came back clean.
            summary = (
                installer_failure_lines(installer_failure)
                if sanitized and installer_failure
                else []
            )
            raise ClusterSmokeError("\n".join([SMOKE_FAILED, *summary])) from error
        accepted_counts.append(accepted_warnings)
    return tuple(accepted_counts)
