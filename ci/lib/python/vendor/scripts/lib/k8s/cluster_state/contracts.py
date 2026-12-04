"""Validate immutable bookkeeping for the original retained installer directory.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Final, Self

from jsonschema import Draft202012Validator, FormatChecker, SchemaError
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable

from scripts.lib.dns.dns_pipeline import _identifier
from scripts.lib.gitlab_api import GIT_COMMIT_ID, GitLabApiError, decode_json
from scripts.lib.project_config import OperationLimits
from scripts.lib.smoke.smoke_contract import Action
from scripts.lib.toolbox.toolbox_manifest import SHA256

STATE_JOB: Final = "cluster.state.verify"
STATE_SCHEMA_VERSION: Final = "1.0.0"
LIFECYCLE_STATE_SCHEMA_VERSION: Final = "1.1.0"
STATE_FAILURES: Final = (
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    LookupError,
    AttributeError,
    StopIteration,
)
SSH_PRIVATE_KEY_VARIABLE: Final = "K8S_DEPLOYER_SSH_PRIVATE_KEY_FILE"
SSH_PUBLIC_KEY_VARIABLE: Final = "SSH_PUBLIC_KEY_FILE"
TARGET_KUBECONFIG_VARIABLE: Final = "K8S_DEPLOYER_TARGET_KUBECONFIG"
INSTALLER_KUBECONFIG_PATH: Final = "auth/kubeconfig"
# Written by openshift-install create cluster once it has created infrastructure.
INSTALLER_METADATA_PATH: Final = "metadata.json"
CREDENTIAL_FIELDS: Final = ("ssh_private_key", "ssh_public_key", "kubeconfig")
DNS_LABEL: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class StateError(RuntimeError):
    """Report a controlled state failure without private installer contents."""


class ClusterSmokeError(StateError):
    """Reject an incomplete journey while retaining the original installer state."""


class OperationAllocation(StrEnum):
    """Name the existing shared allocations defined by the lifecycle plan."""

    CREATE = "create"
    NOOP = "noop"
    COMBINED = "combined"


class OperationResult(StrEnum):
    """Name the operationResult values of schemas/installer-state-manifest.schema.json."""

    PREPARED = "prepared"
    CREATING = "creating"
    CREATED = "created"
    FAILED = "failed"


class InventoryKind(StrEnum):
    """Name the kind of one workspace.files entry that inventory_directory records."""

    FILE = "file"
    DIRECTORY = "directory"
    SYMLINK = "symlink"


class StateConflict(StateError):
    """Reject a changed generation or original identity without overwriting it."""


def cluster_access_paths(name: str, base_domain: str) -> dict[str, str]:
    """Resolve the three A3 repository paths from validated caller identity.

    :param name: The caller's single DNS-label cluster name.
    :param base_domain: The caller's complete base domain.
    :returns: Credential field names mapped to their sole canonical paths.
    :raises StateError: Either identity component is unsafe or malformed.
    """
    if (
        not isinstance(name, str)
        or not isinstance(base_domain, str)
        or DNS_LABEL.fullmatch(name) is None
        or len(name + "." + base_domain) > 253
        or not base_domain
        or any(DNS_LABEL.fullmatch(label) is None for label in base_domain.split("."))
    ):
        raise StateError("cluster access path identity is invalid")
    directory = "artifacts/" + name + "/"
    return dict(
        zip(
            CREDENTIAL_FIELDS,
            (
                directory + "ssh_" + name + ".priv_key",
                directory + "ssh_" + name + ".pub_key",
                directory + "kubeconfig",
            ),
            strict=True,
        )
    )


STATUS_FILE: Final = "status.json"
OWNER: Final = "owner"
NOOP: Final = "noop"


class ClaimField(StrEnum):
    """Name the fields of one stored cluster admission claim (STATUS_FILE)."""

    CLUSTER = "cluster"
    ACTION = "action"
    PIPELINE_ID = "pipeline_id"
    JOB_ID = "job_id"
    SOURCE_SHA = "source_sha"
    SUBMITTED_SHA256 = "submitted_sha256"


def claim_path(cluster: str) -> str:
    """Resolve the marker next to this cluster's canonical access files."""
    name, _, domain = cluster.partition(".")
    kubeconfig = cluster_access_paths(name, domain)["kubeconfig"]
    return str(PurePosixPath(kubeconfig).with_name(STATUS_FILE))


def request_claim(
    cluster: str,
    action: str,
    pipeline_id: int,
    job_id: int,
    source_sha: str,
    submitted_sha256: str,
) -> dict[str, object]:
    """Validate and normalize an immutable external request identity."""
    claim_path(cluster)
    if not GIT_COMMIT_ID.fullmatch(source_sha) or not SHA256.fullmatch(
        submitted_sha256
    ):
        raise StateError("admission request has an invalid source or input digest")
    return {
        ClaimField.CLUSTER: cluster,
        ClaimField.ACTION: Action(action).value,
        ClaimField.PIPELINE_ID: _identifier(pipeline_id),
        ClaimField.JOB_ID: _identifier(job_id),
        ClaimField.SOURCE_SHA: source_sha,
        ClaimField.SUBMITTED_SHA256: submitted_sha256,
    }


def stored_claim(content: bytes) -> dict[str, object]:
    """Refuse malformed ownership records before deciding a request is a duplicate."""
    document = decode_json(content)
    if not isinstance(document, dict):
        raise StateError("cluster admission owner is invalid")
    try:
        return request_claim(**document)
    except (TypeError, ValueError, AttributeError):
        raise StateError("cluster admission owner is invalid") from None


@dataclass(frozen=True, slots=True)
class ClusterCredentials:
    """Carry original secret bytes without exposing them in object representations.

    Omitted files have not been supplied or created yet. The target kubeconfig
    comes from the installer; it is separate from bootstrap infrastructure access.
    """

    ssh_private_key: bytes | None = field(default=None, repr=False)
    ssh_public_key: bytes | None = field(default=None, repr=False)
    kubeconfig: bytes | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """Require nonempty UTF-8 file bytes without normalizing their contents."""
        for value in self.variables.values():
            if value is None:
                continue
            if not isinstance(value, bytes) or not value:
                raise StateError("cluster credentials require nonempty file bytes")
            try:
                value.decode("utf-8")
            except UnicodeError:
                raise StateError("cluster credential file is not UTF-8") from None

    @property
    def variables(self) -> dict[str, bytes | None]:
        """Retain existing fingerprint keys without selecting a storage backend."""
        return {
            SSH_PRIVATE_KEY_VARIABLE: self.ssh_private_key,
            SSH_PUBLIC_KEY_VARIABLE: self.ssh_public_key,
            TARGET_KUBECONFIG_VARIABLE: self.kubeconfig,
        }


class CredentialOutcome(StrEnum):
    """Name the existing credential-storage outcomes without changing wire values."""

    STORED = "stored"
    NO_OP = "no-op"


@dataclass(frozen=True, slots=True)
class CredentialFileReference:
    """Identify one immutable original without including secret bytes."""

    name: str
    path: str
    sha256: str
    url: str


@dataclass(frozen=True, slots=True)
class CredentialReceipt:
    """Return verified originals and the installer digest at the publication commit."""

    status: CredentialOutcome
    credentials: ClusterCredentials = field(repr=False)
    changed: bool
    state_commit: str | None = None
    files: tuple[CredentialFileReference, ...] = ()
    generation_commit: str | None = None
    state_project_id: int | None = None
    state_ref: str | None = None
    installer_kubeconfig_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class StorageIdentity:
    """Carry independently observed original PVC and PV UIDs."""

    claim_uid: str
    volume_uid: str


@dataclass(frozen=True, slots=True)
class StateManifest:
    """Retain immutable canonical bytes produced by ``validate_manifest``."""

    content: bytes

    def __post_init__(self) -> None:
        """Require immutable bytes even when callers construct the value directly."""
        if not isinstance(self.content, bytes):
            raise StateError("state manifest requires immutable bytes")

    @property
    def document(self) -> dict[str, object]:
        """Return an isolated decoded copy; callers cannot mutate retained bytes."""
        try:
            value = decode_json(self.content)
        except GitLabApiError:
            raise StateError("state manifest is not strict bounded JSON") from None
        if not isinstance(value, dict):
            raise StateError("state manifest must be an object")
        return value

    @property
    def fqdn(self) -> str:
        """Return the validated original cluster identity."""
        return str(self.document["identity"]["clusterFQDN"])

    @property
    def generation(self) -> int:
        """Return the validated positive generation."""
        return int(self.document["generation"])

    @property
    def run_pipeline_id(self) -> int:
        """Return the pipeline that wrote this manifest (run.pipelineID)."""
        return int(self.document["run"]["pipelineID"])

    @property
    def digest(self) -> str:
        """Return the digest of the exact canonical manifest bytes."""
        return hashlib.sha256(self.content).hexdigest()

    def preserves_original_identity(self, original: Self) -> bool:
        """Retain the original owner while allowing initial infrastructure discovery.

        :param original: Earlier validated manifest for the original installation.
        :returns: Whether all established identity fields remain unchanged.
        """
        before = dict(original.document["identity"])
        after = dict(self.document["identity"])
        original_infrastructure = before.pop("infrastructureID")
        current_infrastructure = after.pop("infrastructureID")
        return before == after and (
            original_infrastructure is None
            or original_infrastructure == current_infrastructure
        )


@dataclass(frozen=True, slots=True)
class StateSnapshot:
    """Bind a validated manifest to its native per-file commit and path."""

    manifest: StateManifest
    commit: str
    path: str


@dataclass(frozen=True, slots=True)
class StateReceipt:
    """Return an independently verified checkpoint or unchanged generation."""

    status: str
    snapshot: StateSnapshot
    changed: bool


@dataclass
class OperationBudget:
    """Account for the original epoch and shared allocations across native jobs.

    :param deadline_epoch: Original UTC epoch deadline; never renewed.
    :param limits: Explicit immutable operation and shared reserve settings.
    :param now: Monotonic clock for the local execution bound.
    :param epoch: UTC clock for cross-job deadline and completion evidence.
    """

    deadline_epoch: int
    limits: OperationLimits = field(kw_only=True)
    now: Callable[[], float] = time.monotonic
    epoch: Callable[[], float] = time.time
    combined_used: float = field(default=0, init=False)
    noop_used: float = field(default=0, init=False)
    deadline: float = field(default=0, init=False)

    def start(self) -> None:
        """Translate the original epoch without granting a new timeout.

        :raises ClusterSmokeError: The original deadline is malformed or expired.
        """
        if isinstance(self.deadline_epoch, bool) or not isinstance(
            self.deadline_epoch, int
        ):
            raise ClusterSmokeError("original operation deadline is invalid or expired")
        remaining = self.deadline_epoch - self.epoch()
        if not 0 < remaining <= self.limits.total_seconds:
            raise ClusterSmokeError("original operation deadline is invalid or expired")
        self.deadline = self.now() + remaining

    def remaining(self, allocation: str) -> int:
        """Clamp work to its remaining original allocation and epoch.

        :param allocation: Existing create, noop or combined allocation.
        :returns: Positive seconds after preserving the other shared reserves.
        :raises ClusterSmokeError: The selected shared allocation is exhausted.
        """
        available = min(self.deadline - self.now(), self.deadline_epoch - self.epoch())
        combined = self.limits.combined_seconds - self.combined_used
        noop = self.limits.noop_seconds - self.noop_used
        if allocation == OperationAllocation.CREATE:
            limit = min(
                self.limits.create_seconds,
                available - max(0, noop) - max(0, combined),
            )
        elif allocation == OperationAllocation.NOOP:
            limit = min(noop, available - max(0, combined))
        elif allocation == OperationAllocation.COMBINED:
            limit = min(combined, available)
        else:
            raise ValueError("unknown operation allocation")
        if limit < 1 or combined < 0 or noop < 0:
            raise ClusterSmokeError("shared operation allocation is exhausted")
        return math.floor(limit)

    def checkpoint(
        self,
        source_commit: str,
        *,
        active_allocation: OperationAllocation | None,
    ) -> dict[str, object]:
        """Capture accounting for the existing durable state checkpoint.

        :param source_commit: Current operation source, distinct from original assets.
        :param active_allocation: Work continuing after this checkpoint, or none.
        :returns: State-manifest operation fields; no file or provider write occurs.
        """
        return {
            "sourceCommit": source_commit,
            "deadlineEpoch": self.deadline_epoch,
            "accountedAtEpoch": self.epoch(),
            "activeAllocation": active_allocation,
            "combinedUsedSeconds": self.combined_used,
            "noopUsedSeconds": self.noop_used,
        }

    @classmethod
    def from_checkpoint(
        cls,
        manifest: StateManifest,
        *,
        limits: OperationLimits,
        expected_binding: Mapping[str, object],
        deadline_epoch: int,
        completed_at_epoch: float | None,
        now: Callable[[], float] = time.monotonic,
        epoch: Callable[[], float] = time.time,
    ) -> Self:
        """Restore shared accounting from validated state and native completion.

        :param manifest: Schema-validated original state read from its repository.
        :param limits: Explicit settings selected for this unchanged operation.
        :param expected_binding: Accepted source, producer run/job/pipeline and target.
        :param deadline_epoch: Original epoch independently carried by phase evidence.
        :param completed_at_epoch: Validated producer completion, not queue exit time.
        :param now: Local monotonic clock.
        :param epoch: Current UTC clock; queue time consumes the original deadline.
        :returns: One budget with persisted consumption and the unchanged epoch.
        :raises StateError: Identity, deadline or required completion evidence differs.
        """
        try:
            document = manifest.document
            if document["schemaVersion"] != LIFECYCLE_STATE_SCHEMA_VERSION:
                raise StateError("lifecycle state lacks its original operation budget")
            operation = document["operation"]
            identity, run = document["identity"], document["run"]
            actual = {
                "sourceCommit": operation["sourceCommit"],
                "runID": run["runID"],
                "pipelineID": run["pipelineID"],
                "jobID": run["jobID"],
                "clusterFQDN": identity["clusterFQDN"],
                "inputFingerprint": identity["inputFingerprint"],
                "infrastructureID": identity["infrastructureID"],
                "stateGeneration": manifest.generation,
            }
            if any(
                key not in expected_binding or expected_binding[key] != value
                for key, value in actual.items()
            ):
                raise StateError("operation checkpoint identity differs")
            if operation["deadlineEpoch"] != deadline_epoch:
                raise StateError("operation checkpoint deadline differs")
            accounted = operation["accountedAtEpoch"]
            combined = operation["combinedUsedSeconds"]
            noop = operation["noopUsedSeconds"]
            if any(
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                for value in (accounted, combined, noop)
            ):
                raise StateError("operation checkpoint accounting is malformed")
            if (
                not deadline_epoch - limits.total_seconds
                <= accounted
                <= min(deadline_epoch, epoch())
                or combined < 0
                or noop < 0
            ):
                raise StateError("operation checkpoint accounting is inconsistent")
            active = operation["activeAllocation"]
            if active is not None:
                allocation = OperationAllocation(active)
                if (
                    isinstance(completed_at_epoch, bool)
                    or not isinstance(completed_at_epoch, (int, float))
                    or not math.isfinite(completed_at_epoch)
                    or not accounted
                    <= completed_at_epoch
                    <= min(deadline_epoch, epoch())
                ):
                    raise StateError(
                        "active allocation lacks matching completion evidence"
                    )
                elapsed = completed_at_epoch - accounted
                if allocation == OperationAllocation.COMBINED:
                    combined += elapsed
                elif allocation == OperationAllocation.NOOP:
                    noop += elapsed
            result = cls(deadline_epoch, now, epoch, limits=limits)
            result.start()
            result.combined_used, result.noop_used = combined, noop
            if combined > limits.combined_seconds or noop > limits.noop_seconds:
                raise StateError("persisted operation allocation is exhausted")
            return result
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("operation checkpoint recovery failed") from None


def validate_manifest(
    document: object,
    *,
    schema: Mapping[str, object],
    spec_schema: Mapping[str, object],
) -> StateManifest:
    """Validate schema and cross-field identity before freezing canonical JSON.

    :param document: Sanitized bookkeeping, never raw installer assets.
    :param schema: Exact approved state schema.
    :param spec_schema: Existing deployment schema used by its offline URN refs.
    :returns: Immutable canonical state with no external reference resolution.
    :raises StateError: Shape, identity, generation or entry uniqueness differs.
    """
    try:
        registry = Registry().with_resource(
            str(spec_schema["$id"]), Resource.from_contents(dict(spec_schema))
        )
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(
            schema, registry=registry, format_checker=FormatChecker()
        )
        if next(validator.iter_errors(document), None) is not None:
            raise StateError("state manifest does not satisfy its schema")
        identity = document["identity"]
        if (
            identity["clusterFQDN"]
            != identity["clusterName"] + "." + identity["baseDomain"]
        ):
            raise StateError("state cluster identity is inconsistent")
        previous = document["previousGeneration"]
        if document["generation"] != previous + 1 or (
            (previous == 0) != (document["previousCommit"] is None)
        ):
            raise StateError("state generation does not bind its predecessor")
        if (
            document["operationResult"] == "created"
            and identity["infrastructureID"] is None
        ):
            raise StateError("created state requires original infrastructure identity")
        paths = [entry["path"] for entry in document["workspace"]["files"]]
        names = [entry["name"] for entry in document["dependencies"]]
        if len(paths) != len(set(paths)) or len(names) != len(set(names)):
            raise StateError("state entries must have unique identities")
        content = (
            json.dumps(
                document, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
            + b"\n"
        )
        decode_json(content)
    except StateError:
        raise
    except (*STATE_FAILURES, SchemaError, Unresolvable):
        raise StateError("state manifest validation failed") from None
    return StateManifest(content)
