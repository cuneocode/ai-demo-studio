"""Carry original caller bytes through the supplied CI transport bindings.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import base64
import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Final, Literal, Protocol, TypedDict
from urllib.parse import quote, unquote, urlencode, urlsplit

from scripts.lib.dns.dns_pipeline import (
    PipelineObservationError,
    PipelineStatus,
    PipelineTarget,
    _identifier,
    _identity_matches,
    _object,
    _objects,
)
from scripts.lib.gitlab_api import GitLabApiError, GitLabResponse
from scripts.lib.http_api import RESPONSE_LIMIT
from scripts.lib.k8s.cluster_cli import Action, Preview
from scripts.lib.project_config import required_env
from scripts.lib.request_limits import (
    NodeLimits,
    validate_node_floor,
    validate_node_limits,
)
from scripts.lib.smoke.smoke_contract import (
    CALLER_SMOKE_CREATE_PIPELINE,
    CLI_ORIGIN,
    EVIDENCE_SCAN_TIMEOUT,
    LIFECYCLE_JOB,
    LIFECYCLE_RESULT,
    REQUEST_ORIGIN,
    PipelineSource,
)
from scripts.lib.toolbox.toolbox_output import NativeRunner

REDISCOVERY_ROUNDS: Final = 3
REDISCOVERY_CANDIDATE_LIMIT: Final = 20
REDISCOVERY_PADDING_SECONDS: Final = 5
REDISCOVERY_DELAYS: Final = (1, 2)
# Written by cluster_lifecycle.publish_deletion as a cluster.destroy artifact.
DELETION_RECEIPT: Final = "reports/cluster-lifecycle/deletion.json"


class DispatchApi(Protocol):
    """Consume the existing project transport without duplicating its HTTP layer."""

    @property
    def project_id(self) -> int:
        """Return the project binding established by the shared API client."""

    def request(
        self,
        method: str,
        endpoint: str,
        payload: Mapping[str, object] | None = None,
        *,
        deadline: float | None = None,
        max_attempts: int = 1,
    ) -> GitLabResponse:
        """Use the shared request deadline, retry and strict-decoding owner."""

    def collection(
        self,
        endpoint: str,
        *,
        deadline: float | None = None,
        max_attempts: int = 1,
    ) -> tuple[Mapping[str, object], ...]:
        """Read a complete collection through the shared pagination owner."""

    def raw_get(
        self,
        endpoint: str,
        *,
        deadline: float | None = None,
        max_attempts: int = 1,
        response_limit: int = RESPONSE_LIMIT,
    ) -> bytes:
        """Read one bounded native artifact through the shared request owner.

        :param endpoint: Project-relative path of the selected artifact.
        :param deadline: Original absolute monotonic request deadline.
        :param max_attempts: Maximum safe GET attempts.
        :param response_limit: Maximum response bytes for this read.
        :returns: Original artifact bytes within the selected bound.
        """


@dataclass(frozen=True, slots=True)
class DispatchTarget:
    """Supply the selected project URL, source ref and previously resolved SHA."""

    project_path: str
    project_url: str
    source_ref: str
    source_sha: str


@dataclass(frozen=True, slots=True)
class DispatchReceipt:
    """Prove pipeline submission independently of receiving or deployment success."""

    project_id: int
    pipeline_id: int
    pipeline_url: str
    source_ref: str
    source_sha: str
    submitted_sha256: str
    action: Action


@dataclass(frozen=True, slots=True)
class ReadbackIdentity:
    """Supply independently selected source-standard and execution image identities."""

    standards_revision: str
    bootstrap_runner_digest: str
    candidate_digest: str


@dataclass(frozen=True, slots=True)
class DispatchReadback:
    """Separate observed request delivery and CI acceptance from deployment."""

    pipeline_status: PipelineStatus
    receiving_job_id: int | None
    required_job_id: int | None
    delivered: bool
    required_accepted: bool


@dataclass(frozen=True, slots=True)
class AppliedRequest:
    """Separate verified dispatch, code-CI observations and credential delivery."""

    dispatch: DispatchReceipt
    readback: DispatchReadback | None
    deployment: Mapping[str, object] | None = None
    credential_export_failed: bool = False


@dataclass(frozen=True, slots=True)
class ReadbackSource:
    """Supply existing source-file, producer and receipt identities explicitly."""

    standards_binding: str
    inventory: str
    receipt_schema: str
    producer_job: str
    request_job: str
    required_job: str
    receipt_artifact: str


class ProjectApiFactory(Protocol):
    """Construct the existing shared API from one configured project path."""

    def __call__(
        self,
        origin: str,
        project_path: str,
        token: str,
        *,
        deadline: float,
        max_attempts: int = 3,
    ) -> DispatchApi:
        """Resolve the native project without another transport or decoder."""


class VariableType(StrEnum):
    """Identify the two native GitLab pipeline-variable representations."""

    ENVIRONMENT = "env_var"
    FILE = "file"


class DispatchError(ValueError):
    """Report a controlled request failure without retaining caller values."""


@dataclass(frozen=True, slots=True)
class RequestBinding:
    """Supply transport names from the single accepted configuration owner."""

    action_key: str
    file_key: str
    digest_key: str
    source_key: str


@dataclass(frozen=True, slots=True)
class PipelineVariable:
    """Describe one native pipeline variable without changing caller input."""

    key: str
    value: str
    variable_type: VariableType


@dataclass(frozen=True, slots=True)
class RequestDocument:
    """Keep original caller bytes and identity separate from resolved defaults."""

    action: Action
    source_sha: str
    submitted_document: bytes
    submitted_sha256: str


@dataclass(frozen=True, slots=True)
class RequestReceiptIdentity:
    """Bind receiving-job evidence to the exact submitted request and native run."""

    project_id: int
    pipeline_id: int
    job_id: int
    action: Action
    source_sha: str
    submitted_sha256: str
    submitted_bytes: int


class RequestCleanupJson(TypedDict):
    """Describe successful cleanup in the accepted request receipt shape."""

    status: Literal["passed"]
    remaining: list[str]


class RequestReceiptJson(TypedDict):
    """Serialize only the caller-safe identities declared by the receipt schema."""

    version: Literal[1]
    project_id: int
    pipeline_id: int
    job_id: int
    action: Action
    source_sha: str
    submitted_sha256: str
    submitted_bytes: int
    cleanup: RequestCleanupJson


def _validated_document(
    action: str, source_sha: str, document: bytes, submitted_sha256: str
) -> RequestDocument:
    """Validate identities once for both sides of the caller-byte transport.

    :param action: Explicit create or delete operation.
    :param source_sha: Exact lowercase source commit selected before dispatch.
    :param document: Original caller bytes, never a default-expanded snapshot.
    :param submitted_sha256: Digest recorded when the original input was read.
    :returns: Immutable document whose source, operation and byte digest agree.
    :raises DispatchError: The operation, source, bytes or recorded digest fails.
    """
    try:
        selected = Action(action)
        if (
            re.fullmatch(r"[0-9a-f]{40}", source_sha) is None
            or not isinstance(document, bytes)
            or not document
            or hashlib.sha256(document).hexdigest() != submitted_sha256
        ):
            raise ValueError
    except (TypeError, ValueError):
        raise DispatchError(
            "Caller transport identity or byte digest differs."
        ) from None
    return RequestDocument(selected, source_sha, document, submitted_sha256)


def encode_request(
    preview: Preview, *, source_sha: str, binding: RequestBinding
) -> tuple[PipelineVariable, ...]:
    """Encode the original validated preview document for native File transport.

    :param preview: Existing caller preview retaining its original input bytes.
    :param source_sha: Exact source revision selected before dispatch.
    :param binding: Accepted transport variable names supplied by the caller.
    :returns: Action, encoded File content, document digest and source variables.
    :raises DispatchError: The preview digest, source or operation is invalid.
    """
    document = _validated_document(
        preview.action, source_sha, preview.submitted_document, preview.submitted_sha256
    )
    return (
        PipelineVariable(binding.action_key, document.action, VariableType.ENVIRONMENT),
        PipelineVariable(
            binding.file_key,
            base64.b64encode(document.submitted_document).decode("ascii"),
            VariableType.FILE,
        ),
        PipelineVariable(
            binding.digest_key, document.submitted_sha256, VariableType.ENVIRONMENT
        ),
        PipelineVariable(
            binding.source_key, document.source_sha, VariableType.ENVIRONMENT
        ),
    )


def cli_request_variables(
    preview: Preview, *, source_sha: str, binding: RequestBinding
) -> tuple[PipelineVariable, ...]:
    """Encode a CLI request and mark its origin for the cluster book.

    :param preview: Existing caller preview retaining its original input bytes.
    :param source_sha: Exact source revision selected before dispatch.
    :param binding: Accepted transport variable names supplied by the caller.
    :returns: The encode_request variables followed by the CLI origin variable.
    :raises DispatchError: The preview digest, source or operation is invalid.
    """
    return (
        *encode_request(preview, source_sha=source_sha, binding=binding),
        PipelineVariable(REQUEST_ORIGIN, CLI_ORIGIN, VariableType.ENVIRONMENT),
    )


def caller_smoke_variables(
    preview: Preview, environment: Mapping[str, str]
) -> tuple[PipelineVariable, ...]:
    """Forward only the explicitly supplied first-run qualification identity.

    :param preview: Validated caller request whose action must be create.
    :param environment: Explicit CLI process inputs, not persistent configuration.
    :returns: No metadata, or the single canonical first-pipeline selector.
    :raises DispatchError: The selector is invalid or attached to a delete request.
    """
    if CALLER_SMOKE_CREATE_PIPELINE not in environment:
        return ()
    value = environment[CALLER_SMOKE_CREATE_PIPELINE]
    if (
        preview.action is not Action.CREATE
        or not isinstance(value, str)
        or re.fullmatch(r"[1-9][0-9]*", value) is None
    ):
        raise DispatchError(
            "Caller qualification requires a positive create pipeline ID."
        )
    return (
        PipelineVariable(CALLER_SMOKE_CREATE_PIPELINE, value, VariableType.ENVIRONMENT),
    )


def decode_request(
    environment: Mapping[str, str], *, binding: RequestBinding
) -> RequestDocument:
    """Decode original bytes from the supplied native File-variable path.

    :param environment: Explicit receiving-job environment mapping.
    :param binding: Accepted transport variable names supplied by the caller.
    :returns: Immutable original caller document and receiving source identity.
    :raises DispatchError: Required input, file bytes, source or digest is invalid.
    """
    try:
        action = required_env(environment, binding.action_key)
        source_sha = required_env(environment, binding.source_key)
        native_sha = required_env(environment, "CI_COMMIT_SHA")
        submitted_sha256 = required_env(environment, binding.digest_key)
        if source_sha != native_sha:
            raise DispatchError("Receiving source differs from the selected source.")
        encoded = Path(required_env(environment, binding.file_key)).read_bytes()
        document = base64.b64decode(encoded, validate=True)
        return _validated_document(action, source_sha, document, submitted_sha256)
    except (OSError, TypeError, ValueError):
        raise DispatchError(
            "Caller transport is invalid; verify its file, action, digest and source."
        ) from None


def _receipt_values(identity: RequestReceiptIdentity) -> RequestReceiptJson:
    """Build the one caller-safe representation used by producer and reader.

    :param identity: Exact request and native receiving-job identities.
    :returns: A fresh v1 receipt object containing no caller or environment data.
    """
    return {
        "version": 1,
        "project_id": identity.project_id,
        "pipeline_id": identity.pipeline_id,
        "job_id": identity.job_id,
        "action": identity.action,
        "source_sha": identity.source_sha,
        "submitted_sha256": identity.submitted_sha256,
        "submitted_bytes": identity.submitted_bytes,
        "cleanup": {"status": "passed", "remaining": []},
    }


def _validate_receipt_document(document: object, schema_path: Path) -> None:
    """Validate a receipt through the explicitly supplied versioned schema.

    :param document: Producer output or independently fetched decoded JSON.
    :param schema_path: Caller-selected receipt schema; no fallback is selected.
    :raises DispatchError: Dependencies, schema or receipt validation fails.
    """
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError
        from referencing.exceptions import Unresolvable

        from scripts.lib.deployment_spec import load_schema
    except ImportError:
        raise DispatchError(
            "Receipt validation requires the environment declared in environment.yml."
        ) from None
    try:
        validator = Draft202012Validator(load_schema(schema_path))
        if next(validator.iter_errors(document), None) is not None:
            raise ValueError
    except (OSError, TypeError, ValueError, SchemaError, Unresolvable):
        raise DispatchError(
            "The request receipt or selected receipt schema is invalid."
        ) from None


def make_request_receipt(
    identity: RequestReceiptIdentity,
    *,
    schema_path: Path,
    remaining_resources: Sequence[str],
) -> RequestReceiptJson:
    """Return validated receiving evidence only after observed cleanup succeeds.

    :param identity: Exact request and native receiving-job identities.
    :param schema_path: Explicit receipt schema used before publishing evidence.
    :param remaining_resources: Cleanup read-back names; the sequence must be empty.
    :returns: A fresh schema-valid v1 receipt ready for the adapter to publish.
    :raises DispatchError: Cleanup is incomplete or schema/identity validation fails.
    """
    if remaining_resources:
        raise DispatchError(
            "Request cleanup is incomplete; no accepted receipt can be published."
        )
    document = _receipt_values(identity)
    _validate_receipt_document(document, schema_path)
    return document


def verify_request_receipt(
    document: object,
    *,
    schema_path: Path,
    expected: RequestReceiptIdentity,
) -> None:
    """Accept independently fetched evidence only for the exact requested run.

    :param document: Decoded receipt read independently from the native job artifact.
    :param schema_path: Explicit receipt schema selected for this source revision.
    :param expected: Independently established request and native job identities.
    :raises DispatchError: Schema, cleanup or any expected receipt identity differs.
    """
    expected_document = _receipt_values(expected)
    _validate_receipt_document(expected_document, schema_path)
    _validate_receipt_document(document, schema_path)
    if document != expected_document:
        raise DispatchError(
            "Request receipt differs from the selected request or native job."
        )


def _receiving_identity(
    environment: Mapping[str, str], document: RequestDocument
) -> RequestReceiptIdentity:
    """Bind the decoded request to positive native receiving identifiers.

    :param environment: Explicit native CI identity and transport values.
    :param document: Exact decoded request whose source has already been checked.
    :returns: The schema's native project, pipeline, job and original-byte identity.
    :raises DispatchError: A native identifier is missing or invalid.
    """
    try:
        identifiers: list[int] = []
        for key in ("CI_PROJECT_ID", "CI_PIPELINE_ID", "CI_JOB_ID"):
            value = required_env(environment, key)
            if not value.isascii() or not value.isdecimal():
                raise ValueError
            identifiers.append(_identifier(int(value)))
        return RequestReceiptIdentity(
            identifiers[0],
            identifiers[1],
            identifiers[2],
            document.action,
            document.source_sha,
            document.submitted_sha256,
            len(document.submitted_document),
        )
    except (TypeError, ValueError, PipelineObservationError):
        raise DispatchError("Receiving native CI identity is invalid.") from None


def _receiving_deadline(timeout: int, clock: Callable[[], float]) -> float:
    """Create one budget for caller validation and native rendering.

    :param timeout: Positive total duration in seconds, supplied by the adapter.
    :param clock: Monotonic clock used by every step of the receiving operation.
    :returns: The single absolute deadline.
    :raises DispatchError: The selected duration is invalid.
    """
    if type(timeout) is not int or timeout <= 0:
        raise DispatchError("Request verification requires positive timeout seconds.")
    return clock() + timeout


def _remaining_seconds(deadline: float, clock: Callable[[], float]) -> int:
    """Keep integer native timeouts inside the original receiving budget.

    :param deadline: Original absolute monotonic deadline.
    :param clock: Monotonic clock sharing the deadline's time basis.
    :returns: Remaining whole seconds available to the next native operation.
    :raises DispatchError: Less than one whole second remains.
    """
    remaining = int(deadline - clock())
    if remaining <= 0:
        raise DispatchError("The request verification deadline has elapsed.")
    return remaining


@contextmanager
def _received_caller(
    environment: Mapping[str, str],
    *,
    binding: RequestBinding,
    schema_path: Path,
    renderer_path: Path,
    deadline: float,
    clock: Callable[[], float],
    temporary_root: Path | None,
    limits: NodeLimits | None = None,
) -> Iterator[tuple[RequestReceiptIdentity, Path]]:
    """Share exact-byte validation, private materialization and cleanup.

    :param environment: Explicit receiving-job transport and native identities.
    :param binding: Transport keys supplied by the accepted configuration owner.
    :param schema_path: Existing caller schema, without a competing defaults table.
    :param renderer_path: Existing renderer owning caller defaults and validation.
    :param deadline: Shared absolute deadline, never reset before rendering.
    :param clock: Monotonic clock used by the native timeout calculation.
    :param temporary_root: Optional existing parent directory for isolated tests.
    :param limits: Optional creation policy, applied after existing defaults.
    :yields: Validated native request identity and its original private caller file.
    :raises DispatchError: Input, preview, cleanup or the receiving budget fails.
    :raises scripts.lib.request_limits.LimitsError: Creation sizing exceeds its policy.
    """
    from scripts.lib.toolbox.toolbox_signals import recoverable_signals

    from . import cluster_cli

    private: Path | None = None
    try:
        document = decode_request(environment, binding=binding)
        identity = _receiving_identity(environment, document)
        with recoverable_signals(), TemporaryDirectory(dir=temporary_root) as name:
            private = Path(name)
            caller = private / "input.json"
            caller.write_bytes(document.submitted_document)
            caller.chmod(0o600)
            result = cluster_cli.preview(
                document.action,
                caller.read_bytes(),
                schema_path=schema_path,
                renderer_path=renderer_path,
                timeout=_remaining_seconds(deadline, clock),
            )
            if (
                result.submitted_document != document.submitted_document
                or result.submitted_sha256 != document.submitted_sha256
                or caller.read_bytes() != document.submitted_document
            ):
                raise DispatchError(
                    "The private caller bytes changed during validation."
                )
            if document.action is Action.CREATE:
                resolved = json.loads(result.resolved_json)
                validate_node_floor(resolved)
                if limits is not None:
                    validate_node_limits(resolved, limits)
            _require_budget(deadline, clock)
            yield identity, caller
    except (OSError, cluster_cli.PreviewError):
        raise DispatchError(
            "The received caller could not be validated privately."
        ) from None
    finally:
        if private is not None and (private.exists() or private.is_symlink()):
            raise DispatchError("Private caller cleanup is incomplete.")


def verify_received_request(
    environment: Mapping[str, str],
    *,
    binding: RequestBinding,
    schema_path: Path,
    receipt_schema_path: Path,
    renderer_path: Path,
    timeout: int,
    temporary_root: Path | None = None,
    clock: Callable[[], float] | None = None,
    limits: NodeLimits | None = None,
) -> RequestReceiptJson:
    """Validate original caller bytes and publish no receipt before cleanup.

    :param environment: Explicit native CI and File-variable request bindings.
    :param binding: Accepted key names from the shared configuration owner.
    :param schema_path: Existing caller schema used by the preview owner.
    :param receipt_schema_path: Explicit versioned schema for sanitized delivery proof.
    :param renderer_path: Existing renderer whose defaults are reused unchanged.
    :param timeout: Total positive caller-validation budget in seconds.
    :param temporary_root: Optional existing temporary parent for isolated tests.
    :param clock: Optional monotonic clock for deterministic deadline tests.
    :param limits: Explicit creation maxima; transport-only library callers may omit.
    :returns: Schema-valid delivery receipt after absence read-back succeeds.
    :raises DispatchError: Validation, source, native identity or cleanup fails.
    :raises scripts.lib.request_limits.LimitsError: Creation sizing exceeds its policy.
    """
    monotonic = clock if clock is not None else time.monotonic
    deadline = _receiving_deadline(timeout, monotonic)
    with _received_caller(
        environment,
        binding=binding,
        schema_path=schema_path,
        renderer_path=renderer_path,
        deadline=deadline,
        clock=monotonic,
        temporary_root=temporary_root,
        limits=limits,
    ) as (identity, _caller):
        pass
    _require_budget(deadline, monotonic)
    receipt = make_request_receipt(
        identity, schema_path=receipt_schema_path, remaining_resources=()
    )
    _require_budget(deadline, monotonic)
    return receipt


def render_received_request(
    environment: Mapping[str, str],
    *,
    action: str,
    binding: RequestBinding,
    schema_path: Path,
    receipt_schema_path: Path,
    renderer_path: Path,
    timeout: int,
    temporary_root: Path | None = None,
    clock: Callable[[], float] | None = None,
) -> str:
    """Pass the exact selected caller file to the existing full CI renderer.

    :param environment: Native job bindings; the renderer inherits its job environment.
    :param action: Explicit operation selected by the existing lifecycle job.
    :param binding: Shared transport key names; zero, partial and empty requests fail.
    :param schema_path: Existing caller/runtime schema used by the full renderer.
    :param receipt_schema_path: Explicit receipt schema checked for a transported request.
    :param renderer_path: Existing full renderer; no DNS or cluster operation is invoked.
    :param timeout: Shared positive validation and rendering budget in seconds.
    :param temporary_root: Optional existing parent for isolated temporary files.
    :param clock: Optional monotonic clock for deterministic deadline tests.
    :returns: Unchanged renderer output, which is private resolved deployment input.
    :raises DispatchError: Transport, operation, rendering, deadline or cleanup fails.
    """
    from scripts.lib.toolbox import toolbox_process

    monotonic = clock if clock is not None else time.monotonic
    deadline = _receiving_deadline(timeout, monotonic)

    def render(caller: Path) -> str:
        """Run the existing renderer without exposing its input or failed output.

        :param caller: Explicit original caller file selected by this operation.
        :returns: Complete successful private renderer output.
        """
        rendered = toolbox_process.run_command(
            (
                "bash",
                str(renderer_path),
                "--input-spec",
                str(caller),
                "--schema",
                str(schema_path),
                "--action",
                action,
            ),
            timeout=_remaining_seconds(deadline, monotonic),
        ).stdout
        _require_budget(deadline, monotonic)
        return rendered

    try:
        Action(action)
        with _received_caller(
            environment,
            binding=binding,
            schema_path=schema_path,
            renderer_path=renderer_path,
            deadline=deadline,
            clock=monotonic,
            temporary_root=temporary_root,
        ) as (identity, caller):
            if identity.action != action:
                raise DispatchError("The receiving action differs from its request.")
            rendered = render(caller)
        make_request_receipt(
            identity, schema_path=receipt_schema_path, remaining_resources=()
        )
        _require_budget(deadline, monotonic)
        return rendered
    except DispatchError:
        raise
    except (OSError, TypeError, ValueError, toolbox_process.NativeCommandError):
        raise DispatchError(
            "The selected caller could not be rendered privately."
        ) from None


def publish_request_verification(
    root: Path,
    environment: Mapping[str, str],
    receipt: RequestReceiptJson,
    *,
    binding: RequestBinding,
    receipt_schema_path: Path,
    output: Path,
    job_name: str,
    run_id: str,
) -> None:
    """Publish registered request evidence using existing native identity owners.

    :param root: Exact candidate checkout containing the accepted gate registry.
    :param environment: Native CI environment and original transport bindings.
    :param receipt: Successful receiving-core output after private-file cleanup.
    :param binding: Accepted request keys supplied by their shared owner.
    :param receipt_schema_path: Explicit receipt schema checked before publication.
    :param output: Existing request-job artifact directory selected by native CI.
    :param job_name: Canonical native request-job name supplied by smoke_contract.
    :param run_id: Diagnostic identity selected by the thin command adapter.
    :raises DispatchError: Registry, native identity, evidence or read-back fails.
    """
    import json
    import shutil

    from scripts.lib.project_config import (
        BOOTSTRAP_KUBECONFIG,
        CI_NAMESPACE,
        ci_key,
        project_name,
        read_yaml,
        required_positive_integer,
    )
    from scripts.lib.smoke.smoke_aggregate import _inventory_expectations
    from scripts.lib.smoke.toolbox_smoke import (
        _static_inventory,
        make_smoke_record,
        write_smoke,
    )
    from scripts.lib.toolbox.toolbox_openshift import _scan, resolve_run_identity

    try:
        if required_env(environment, "CI_JOB_NAME") != job_name:
            raise DispatchError("Request proof must run in its registered native job.")
        inventory = read_yaml(root / "inventory/ci/smoke-tests.yaml")
        expectation = _inventory_expectations(inventory, (job_name,))[job_name]
        tools = _static_inventory(inventory, job_name)
        project = project_name(root)
        identity, pod_uid = resolve_run_identity(
            root,
            environment,
            project,
            Path(required_env(environment, ci_key(project, BOOTSTRAP_KUBECONFIG))),
            required_env(environment, ci_key(project, CI_NAMESPACE)),
            required_env(environment, "TOOLBOX_CANDIDATE_IMAGE"),
        )
        document = decode_request(environment, binding=binding)
        expected = _receiving_identity(environment, document)
        verify_request_receipt(
            receipt, schema_path=receipt_schema_path, expected=expected
        )
        if identity.commit != expected.source_sha or identity.pipeline_id != str(
            expected.pipeline_id
        ):
            raise DispatchError(
                "Request proof differs from the native runner identity."
            )
        rejected = dict(environment)
        rejected[binding.digest_key] = (
            "1" if document.submitted_sha256 == "0" * 64 else "0"
        ) * 64
        negative_path = False
        try:
            decode_request(rejected, binding=binding)
        except DispatchError:
            negative_path = True
        if not negative_path or not all(shutil.which(name) for name in tools):
            raise DispatchError("Request tools or its digest rejection probe failed.")
        output.mkdir(parents=True, exist_ok=True)
        destination = output / "receipt.json"
        destination.write_text(
            json.dumps(receipt, sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )
        from scripts.lib.gitlab_api import decode_json

        verify_request_receipt(
            decode_json(destination.read_bytes()),
            schema_path=receipt_schema_path,
            expected=expected,
        )
        sanitized, warnings = _scan(
            output,
            timeout=required_positive_integer(
                environment, ci_key(project, EVIDENCE_SCAN_TIMEOUT)
            ),
        )
        record = make_smoke_record(
            job=job_name,
            smoke_class=expectation.smoke_class,
            identity=identity,
            job_id=str(expected.job_id),
            run_id=run_id,
            candidate_digest=identity.runner_digest,
            checks={
                "startup": bool(pod_uid),
                "tools": True,
                "entrypoint": True,
                "negative_path": negative_path,
                "readback": True,
                "cleanup": receipt["cleanup"]["status"] == "passed"
                and not receipt["cleanup"]["remaining"],
            },
            warnings=warnings,
            skipped_required_tests=0,
            remaining_resources=receipt["cleanup"]["remaining"],
            evidence_sanitized=sanitized,
        )
        write_smoke(root / expectation.evidence, record)
        if record["status"] != "passed":
            raise DispatchError("Request verification evidence was not accepted.")
    except DispatchError:
        raise
    except (ImportError, OSError, RuntimeError, TypeError, ValueError, KeyError):
        raise DispatchError(
            "Request evidence publication or native read-back failed."
        ) from None


def _require_budget(deadline: float, clock: Callable[[], float]) -> None:
    """Reject an exhausted dispatch budget without starting another operation.

    :param deadline: Original absolute monotonic deadline, never reset on retry.
    :param clock: Monotonic clock sharing the deadline's time basis.
    :raises DispatchError: The deadline is invalid or has already elapsed.
    """
    if isinstance(deadline, bool) or not math.isfinite(deadline) or clock() >= deadline:
        raise DispatchError("The CI dispatch deadline has elapsed.")


def _utc(value: datetime) -> datetime:
    """Normalize an explicit aware timestamp for the fixed discovery window.

    :param value: UTC-clock reading captured around the single POST attempt.
    :returns: The same instant represented in UTC.
    :raises DispatchError: The supplied clock lacks a timezone.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        raise DispatchError("The dispatch clock must supply an aware UTC timestamp.")
    return value.astimezone(UTC)


def _matching_dispatch(
    api: DispatchApi,
    target: DispatchTarget,
    request: RequestDocument,
    variables: Sequence[PipelineVariable],
    pipeline_id: int,
    deadline: float,
) -> DispatchReceipt | None:
    """Read native pipeline details and the complete original variable tuple.

    :param api: Existing project-bound transport with shared GET retry behavior.
    :param target: Selected project, ref and exact source identities.
    :param request: Original caller byte identity and action.
    :param variables: Exact native variables submitted for this request.
    :param pipeline_id: Positive candidate pipeline ID established independently.
    :param deadline: Original absolute monotonic dispatch deadline.
    :returns: Verified submission receipt, or None for another valid request tuple.
    :raises DispatchError: Native source, URL, variable shape or identity differs.
    """
    _read_dispatch_pipeline(api, target, pipeline_id, deadline)
    observed: dict[str, tuple[str, VariableType]] = {}
    for variable in _objects(
        api.collection(
            f"/pipelines/{pipeline_id}/variables", deadline=deadline, max_attempts=3
        )
    ):
        key, value = variable.get("key"), variable.get("value")
        raw_kind = variable.get("variable_type", VariableType.ENVIRONMENT)
        if not isinstance(raw_kind, str):
            raise DispatchError("The native pipeline variable type is invalid.")
        kind = VariableType(raw_kind)
        if (
            not isinstance(key, str)
            or not key
            or key in observed
            or not isinstance(value, str)
        ):
            raise DispatchError("The native pipeline variable collection is invalid.")
        observed[key] = (value, kind)
    if observed != {
        variable.key: (variable.value, variable.variable_type) for variable in variables
    }:
        return None
    return DispatchReceipt(
        api.project_id,
        pipeline_id,
        target.project_url.rstrip("/") + "/-/pipelines/" + str(pipeline_id),
        target.source_ref,
        target.source_sha,
        request.submitted_sha256,
        request.action,
    )


def _native_status(value: object) -> PipelineStatus:
    """Narrow native status input before using the existing status vocabulary.

    :param value: Untrusted decoded native pipeline or job status.
    :returns: The existing native status enum without coercion or new semantics.
    :raises DispatchError: The native status is not text.
    :raises ValueError: The existing enum does not recognize the status.
    """
    if not isinstance(value, str):
        raise DispatchError("The native pipeline or job status is invalid.")
    return PipelineStatus(value)


def _read_dispatch_pipeline(
    api: DispatchApi, target: DispatchTarget, pipeline_id: int, deadline: float
) -> Mapping[str, object]:
    """Read and bind one native pipeline through the existing identity helpers.

    :param api: Existing project-bound shared transport.
    :param target: Original source and project identities.
    :param pipeline_id: Exact positive native pipeline identifier.
    :param deadline: Original absolute operation deadline.
    :returns: Native pipeline with an exact source, project, URL and known status.
    :raises DispatchError: Any selected identity differs.
    """
    native = _object(
        api.request(
            "GET", f"/pipelines/{pipeline_id}", deadline=deadline, max_attempts=3
        ).data
    )
    expected = PipelineTarget(api.project_id, target.source_ref, target.source_sha)
    if (
        _identifier(native.get("id")) != pipeline_id
        or not _identity_matches(native, expected)
        or native.get("web_url")
        != target.project_url.rstrip("/") + "/-/pipelines/" + str(pipeline_id)
    ):
        raise DispatchError(
            "Native pipeline identity differs from the submitted request."
        )
    _native_status(native.get("status"))
    return native


def _selected_result_job(
    jobs: Sequence[Mapping[str, object]],
    *,
    name: str,
    target: DispatchTarget,
    dispatch: DispatchReceipt,
    pipeline_status: PipelineStatus,
) -> Mapping[str, object] | None:
    """Select one current required job without accepting retries or missing proofs.

    :param jobs: Complete native collection excluding retried jobs.
    :param name: Job name selected from the accepted source's gate inventory.
    :param target: Exact source and project route.
    :param dispatch: Independently verified original pipeline receipt.
    :param pipeline_status: Current native pipeline status, never a summary flag.
    :returns: Exact native job, or None while a nonterminal pipeline has not created it.
    :raises DispatchError: Duplication, source drift or a terminal rejection is observed.
    """
    selected = [job for job in jobs if job.get("name") == name]
    if not selected and not pipeline_status.terminal:
        return None
    if len(selected) != 1:
        raise DispatchError("Required result job is missing or duplicated.")
    job = selected[0]
    job_id = _identifier(job.get("id"))
    pipeline = _object(job.get("pipeline"))
    if (
        pipeline.get("id") != dispatch.pipeline_id
        or pipeline.get("sha") != target.source_sha
        or pipeline.get("ref") != target.source_ref
        or ("project_id" in pipeline and pipeline["project_id"] != dispatch.project_id)
        or job.get("ref") != target.source_ref
        or job.get("allow_failure") is not False
        or ("retried" in job and job["retried"] is not False)
        or job.get("web_url")
        != target.project_url.rstrip("/") + "/-/jobs/" + str(job_id)
        or ("commit" in job and _object(job["commit"]).get("id") != target.source_sha)
    ):
        raise DispatchError("Required native job identity or enforcement differs.")
    status = _native_status(job.get("status"))
    if status.terminal and status is not PipelineStatus.SUCCESS:
        raise DispatchError(
            "A required native job failed, was canceled or was skipped."
        )
    if pipeline_status.terminal and status is not PipelineStatus.SUCCESS:
        raise DispatchError("A completed pipeline lacks a successful required job.")
    return job


def admission_execution(
    api: DispatchApi,
    target: DispatchTarget,
    dispatch: DispatchReceipt,
    deadline: float,
) -> tuple[Mapping[str, object], DispatchReceipt | None] | None:
    """Follow the native execution bridge without rewriting producer identities.

    :param api: Existing deployment-project transport.
    :param target: Original independently verified source and project route.
    :param dispatch: Original receiving pipeline returned to the caller.
    :param deadline: Shared observation deadline.
    :returns: Admission and real producer, no producer for a no-op, or legacy None.
    :raises DispatchError: Parent decision or native child lineage differs.
    """
    from scripts.lib.gitlab_api import decode_json
    from scripts.lib.k8s.cluster_admission_route import (
        ADMISSION_JOB,
        ADMISSION_RECEIPT,
        EXECUTION_JOB,
        verified_admission_source,
    )

    jobs = _objects(
        api.collection(
            f"/pipelines/{dispatch.pipeline_id}/jobs?include_retried=false",
            deadline=deadline,
        )
    )
    admissions = [job for job in jobs if job.get("name") == ADMISSION_JOB]
    if not admissions:
        return None
    if len(admissions) != 1 or admissions[0].get("status") != PipelineStatus.SUCCESS:
        raise DispatchError("The request lacks a successful unique admission")
    job = admissions[0]
    receipt = _object(
        decode_json(
            api.raw_get(
                f"/jobs/{_identifier(job.get('id'))}/artifacts/{ADMISSION_RECEIPT}",
                deadline=deadline,
            )
        )
    )
    expected = {
        "pipeline_id": dispatch.pipeline_id,
        "job_id": job.get("id"),
        "source_sha": dispatch.source_sha,
        "submitted_sha256": dispatch.submitted_sha256,
        "action": dispatch.action,
    }
    if any(receipt.get(key) != value for key, value in expected.items()):
        raise DispatchError("Admission differs from the original caller request")
    bridges = [
        bridge
        for bridge in api.collection(
            f"/pipelines/{dispatch.pipeline_id}/bridges", deadline=deadline
        )
        if bridge.get("name") == EXECUTION_JOB and bridge.get("retried") is not True
    ]
    if len(bridges) != 1:
        raise DispatchError("The request lacks its unique execution bridge")
    child_id = _identifier(_object(bridges[0].get("downstream_pipeline")).get("id"))
    child = _object(
        api.request("GET", f"/pipelines/{child_id}", deadline=deadline).data
    )
    selected = verified_admission_source(api, child, deadline)
    if selected is None or selected[0] != receipt:
        raise DispatchError("Execution admission differs from the native parent")
    from .cluster_state.contracts import NOOP

    if receipt["disposition"] == NOOP:
        return receipt, None
    return receipt, DispatchReceipt(
        dispatch.project_id,
        child_id,
        target.project_url.rstrip("/") + "/-/pipelines/" + str(child_id),
        dispatch.source_ref,
        dispatch.source_sha,
        dispatch.submitted_sha256,
        dispatch.action,
    )


def _read_result_smoke(
    api: DispatchApi,
    *,
    artifact: str,
    smoke_class: str,
    name: str,
    job_id: int,
    dispatch: DispatchReceipt,
    expected: ReadbackIdentity,
    runner_digest: str,
    deadline: float,
) -> None:
    """Reuse the strict smoke validator for one independent native artifact read.

    :param api: Shared project transport with one GET retry owner.
    :param artifact: Evidence path supplied by the accepted inventory owner.
    :param smoke_class: Inventory-declared class for this selected job.
    :param name: Exact current native job name.
    :param job_id: Positive job ID selected independently from the native collection.
    :param dispatch: Exact original request's verified pipeline receipt.
    :param expected: Independently selected Standards and candidate identities.
    :param runner_digest: Selected candidate or bootstrap image for this job.
    :param deadline: Original absolute operation deadline.
    :raises DispatchError: Strict shape, identity, status, warnings or cleanup differs.
    """
    from scripts.lib.gitlab_api import decode_json
    from scripts.lib.smoke.toolbox_smoke import (
        smoke_record_accepted,
        validate_smoke_record,
    )

    record = validate_smoke_record(
        decode_json(
            api.raw_get(
                f"/jobs/{job_id}/artifacts/" + quote(artifact, safe="/"),
                deadline=deadline,
                max_attempts=3,
            )
        )
    )
    identities = {
        "job": name,
        "class": smoke_class,
        "commit": dispatch.source_sha,
        "standards_revision": expected.standards_revision,
        "pipeline_id": str(dispatch.pipeline_id),
        "job_id": str(job_id),
        "runner_digest": runner_digest,
        "candidate_digest": expected.candidate_digest,
    }
    if any(
        record[key] != value for key, value in identities.items()
    ) or not smoke_record_accepted(record):
        raise DispatchError(
            "Required smoke identity, result or cleanup was not accepted."
        )


def observe_request_result(
    preview: Preview,
    *,
    api: DispatchApi,
    target: DispatchTarget,
    binding: RequestBinding,
    dispatch: DispatchReceipt,
    inventory: object,
    request_job: str,
    required_job: str,
    receipt_artifact: str,
    receipt_schema_path: Path,
    expected: ReadbackIdentity,
    deadline: float,
    additional_variables: Sequence[PipelineVariable] = (),
    clock: Callable[[], float] | None = None,
) -> DispatchReadback:
    """Read request delivery and the existing required result without deployment claims.

    :param preview: Original validated caller bytes; expanded defaults are not submitted.
    :param api: Existing project-bound transport with shared strict JSON and GET retries.
    :param target: Selected project, source ref and exact source revision.
    :param binding: Accepted native request variable names.
    :param dispatch: Independently verified receipt from the single pipeline POST.
    :param inventory: Accepted source's existing smoke inventory, not a second gate list.
    :param request_job: Native receiving job supplied by the shared contract owner.
    :param required_job: Single final job actually defined by this accepted CI version.
    :param receipt_artifact: Explicit relative path of the receiving job's receipt.
    :param receipt_schema_path: Explicit schema checked before delivery acceptance.
    :param expected: Independently selected Standards, bootstrap and candidate identities.
    :param deadline: Original absolute monotonic budget across dispatch and observation.
    :param additional_variables: Exact explicit qualification metadata submitted originally.
    :param clock: Optional deterministic monotonic clock, defaulting to time.monotonic.
    :returns: Separate delivery and required-CI observations; never deployment success.
    :raises DispatchError: Native source, required job, artifact or deadline is invalid.
    """
    from scripts.lib.gitlab_api import decode_json
    from scripts.lib.smoke.smoke_aggregate import _inventory_expectations
    from scripts.lib.toolbox.toolbox_gates import SHA256

    monotonic = clock if clock is not None else time.monotonic
    try:
        _require_budget(deadline, monotonic)
        _identifier(dispatch.pipeline_id)
        if (
            request_job == required_job
            or not isinstance(receipt_artifact, str)
            or not receipt_artifact
            or Path(receipt_artifact).is_absolute()
            or ".." in Path(receipt_artifact).parts
            or re.fullmatch(r"[0-9a-f]{40}", expected.standards_revision) is None
            or SHA256.fullmatch(expected.bootstrap_runner_digest) is None
            or SHA256.fullmatch(expected.candidate_digest) is None
        ):
            raise DispatchError(
                "Required result selection or expected identity is invalid."
            )
        variables = (
            *cli_request_variables(
                preview, source_sha=target.source_sha, binding=binding
            ),
            *additional_variables,
        )
        verified = _matching_dispatch(
            api,
            target,
            _validated_document(
                preview.action,
                target.source_sha,
                preview.submitted_document,
                preview.submitted_sha256,
            ),
            variables,
            dispatch.pipeline_id,
            deadline,
        )
        if verified != dispatch:
            raise DispatchError("The original pipeline request tuple has changed.")
        _require_budget(deadline, monotonic)
        native = _read_dispatch_pipeline(api, target, dispatch.pipeline_id, deadline)
        status = _native_status(native.get("status"))
        if status.terminal and status is not PipelineStatus.SUCCESS:
            raise DispatchError("The selected native pipeline did not succeed.")
        expectations = _inventory_expectations(inventory, (request_job, required_job))
        jobs = _objects(
            api.collection(
                f"/pipelines/{dispatch.pipeline_id}/jobs?include_retried=false",
                deadline=deadline,
                max_attempts=3,
            )
        )
        selected = tuple(
            _selected_result_job(
                jobs,
                name=name,
                target=target,
                dispatch=dispatch,
                pipeline_status=status,
            )
            for name in (request_job, required_job)
        )
        identifiers = tuple(
            _identifier(job.get("id")) if job is not None else None for job in selected
        )
        delivered = False
        required_accepted = False
        for index, name in enumerate((request_job, required_job)):
            _require_budget(deadline, monotonic)
            job = selected[index]
            if job is None or job.get("status") != PipelineStatus.SUCCESS:
                break
            job_id = _identifier(job.get("id"))
            if index == 0:
                verify_request_receipt(
                    decode_json(
                        api.raw_get(
                            f"/jobs/{job_id}/artifacts/"
                            + quote(receipt_artifact, safe="/"),
                            deadline=deadline,
                            max_attempts=3,
                        )
                    ),
                    schema_path=receipt_schema_path,
                    expected=RequestReceiptIdentity(
                        dispatch.project_id,
                        dispatch.pipeline_id,
                        job_id,
                        dispatch.action,
                        dispatch.source_sha,
                        dispatch.submitted_sha256,
                        len(preview.submitted_document),
                    ),
                )
            expectation = expectations[name]
            _read_result_smoke(
                api,
                artifact=expectation.evidence,
                smoke_class=expectation.smoke_class,
                name=name,
                job_id=job_id,
                dispatch=dispatch,
                expected=expected,
                runner_digest=(
                    expected.candidate_digest
                    if index == 0
                    else expected.bootstrap_runner_digest
                ),
                deadline=deadline,
            )
            if index == 0:
                delivered = True
            else:
                required_accepted = status is PipelineStatus.SUCCESS
        _require_budget(deadline, monotonic)
        return DispatchReadback(
            status, identifiers[0], identifiers[1], delivered, required_accepted
        )
    except DispatchError:
        raise
    except (
        ImportError,
        GitLabApiError,
        PipelineObservationError,
        OSError,
        TypeError,
        ValueError,
    ):
        raise DispatchError(
            "Independent request or required-result read-back failed."
        ) from None


@dataclass(frozen=True, slots=True)
class _DeadlineEvidenceReader:
    """Bind existing aggregate artifact validators to this operation's budget."""

    api: DispatchApi
    deadline: float
    clock: Callable[[], float]

    def collection(self, endpoint: str) -> tuple[Mapping[str, object], ...]:
        """Forward complete native reads through the shared deadline owner."""
        _require_budget(self.deadline, self.clock)
        result = self.api.collection(endpoint, deadline=self.deadline, max_attempts=3)
        _require_budget(self.deadline, self.clock)
        return result

    def raw_get(self, endpoint: str, *, response_limit: int = RESPONSE_LIMIT) -> bytes:
        """Forward one artifact read within its original deadline and byte bound.

        :param endpoint: Project-relative path of the selected artifact.
        :param response_limit: Maximum response bytes for this read.
        :returns: Original bytes read through the existing transport.
        :raises DispatchError: The original operation deadline expires.
        """
        _require_budget(self.deadline, self.clock)
        result = self.api.raw_get(
            endpoint,
            deadline=self.deadline,
            max_attempts=3,
            response_limit=response_limit,
        )
        _require_budget(self.deadline, self.clock)
        return result


def _selected_source_file(
    reader: _DeadlineEvidenceReader, path: str, source_sha: str
) -> bytes:
    """Read an explicit repository file at the dispatched immutable revision.

    :param reader: Existing project transport bound to the original budget.
    :param path: Repository-relative file supplied by the thin CLI adapter.
    :param source_sha: Exact revision already established by native dispatch.
    :returns: Original source bytes without consulting the local checkout.
    :raises DispatchError: The configured path is not repository-relative.
    """
    if not path or Path(path).is_absolute() or ".." in Path(path).parts or "\\" in path:
        raise DispatchError("Selected CI source path is invalid.")
    return reader.raw_get(
        "/repository/files/"
        + quote(path, safe="")
        + "/raw?ref="
        + quote(source_sha, safe="")
    )


def observe_checkout_result(
    preview: Preview,
    *,
    api: DispatchApi,
    target: DispatchTarget,
    dispatch: DispatchReceipt,
    binding: RequestBinding,
    source: ReadbackSource,
    deadline: float,
    additional_variables: Sequence[PipelineVariable] = (),
    clock: Callable[[], float] | None = None,
) -> DispatchReadback | None:
    """Resolve source and producer identities before the existing result reader.

    :param preview: Original caller bytes retained by verified dispatch.
    :param api: Existing project-bound API; no independent HTTP client is created.
    :param target: Original project, ref and immutable source revision.
    :param dispatch: Independently verified pipeline submission receipt.
    :param binding: Existing caller-transport variable names.
    :param source: Explicit source documents, producer and receiving job bindings.
    :param deadline: Original absolute deadline covering every evidence read.
    :param additional_variables: Exact original qualification metadata, if requested.
    :param clock: Optional deterministic monotonic clock.
    :returns: Independent CI observations, or None while the producer is unfinished.
    :raises DispatchError: Source, producer, cleanup or final evidence is rejected.
    """
    from scripts.lib.gitlab_api import decode_json
    from scripts.lib.smoke.smoke_aggregate import (
        TOOLBOX_OUTPUTS,
        _inspect_smoke,
        _inventory_expectations,
        _SmokeSource,
        _toolbox_cleanup,
    )
    from scripts.lib.smoke.toolbox_smoke import (
        _standards_revision,
        validate_smoke_record,
    )
    from scripts.lib.toolbox.toolbox_signals import recoverable_signals

    from .cluster_workspace.configuration import _yaml
    from .cluster_workspace.contracts import WorkspaceError

    monotonic = time.monotonic if clock is None else clock
    reader = _DeadlineEvidenceReader(api, deadline, monotonic)
    private: Path | None = None
    try:
        _require_budget(deadline, monotonic)
        if (
            source.producer_job not in TOOLBOX_OUTPUTS
            or len({source.producer_job, source.request_job, source.required_job}) != 3
            or len({source.standards_binding, source.inventory, source.receipt_schema})
            != 3
        ):
            raise DispatchError("Selected CI producer or source bindings differ.")
        native = _read_dispatch_pipeline(api, target, dispatch.pipeline_id, deadline)
        _require_budget(deadline, monotonic)
        status = _native_status(native.get("status"))
        if status.terminal and status is not PipelineStatus.SUCCESS:
            raise DispatchError("The selected native pipeline did not succeed.")
        jobs = _objects(
            reader.collection(
                f"/pipelines/{dispatch.pipeline_id}/jobs?include_retried=false"
            )
        )
        from scripts.lib.k8s.cluster_admission_route import ADMISSION_JOB

        if any(job.get("name") == ADMISSION_JOB for job in jobs):
            # Execution has authentic child evidence; credential read-back below
            # follows its native bridge after the receiving pipeline completes.
            return None
        if any(job.get("name") == LIFECYCLE_JOB for job in jobs) and not any(
            job.get("name") == source.required_job for job in jobs
        ):
            # Deployment has its own final authority; this optional code-CI
            # observer must not require code-validation jobs in that graph.
            _selected_result_job(
                jobs,
                name=LIFECYCLE_JOB,
                target=target,
                dispatch=dispatch,
                pipeline_status=status,
            )
            return None
        producer = _selected_result_job(
            jobs,
            name=source.producer_job,
            target=target,
            dispatch=dispatch,
            pipeline_status=status,
        )
        if producer is None or producer.get("status") != PipelineStatus.SUCCESS:
            return None
        documents = tuple(
            _selected_source_file(reader, path, target.source_sha)
            for path in (
                source.standards_binding,
                source.inventory,
                source.receipt_schema,
            )
        )
        standards = _standards_revision(_yaml(documents[0].decode("utf-8")))
        inventory = _yaml(documents[1].decode("utf-8"))
        _object(decode_json(documents[2]))
        expectation = _inventory_expectations(inventory, (source.producer_job,))[
            source.producer_job
        ]
        producer_id = _identifier(producer.get("id"))
        producer_record = validate_smoke_record(
            decode_json(
                reader.raw_get(
                    f"/jobs/{producer_id}/artifacts/"
                    + quote(expectation.evidence, safe="/")
                )
            )
        )
        bootstrap = producer_record["runner_digest"]
        candidate = producer_record["candidate_digest"]
        if not isinstance(bootstrap, str) or not isinstance(candidate, str):
            raise DispatchError("The selected CI producer lacks image identities.")
        inspection = _inspect_smoke(
            reader,
            _SmokeSource(
                str(dispatch.pipeline_id), target.source_sha, standards, bootstrap
            ),
            source.producer_job,
            producer_id,
            expectation,
            None,
        )
        if (
            not inspection.identity_matches
            or not inspection.accepted
            or inspection.record.get("candidate_digest") != candidate
        ):
            raise DispatchError("The selected CI producer evidence was not accepted.")
        cleanup = _toolbox_cleanup(
            reader,
            producer_id,
            source.producer_job,
            str(dispatch.pipeline_id),
            target.source_sha,
        )
        if not cleanup.accepted or cleanup.remaining_resources:
            raise DispatchError("The selected CI producer cleanup was not accepted.")
        _require_budget(deadline, monotonic)
        with recoverable_signals(), TemporaryDirectory() as name:
            private = Path(name)
            schema = private / "receipt.schema.json"
            schema.write_bytes(documents[2])
            schema.chmod(0o600)
            result = observe_request_result(
                preview,
                api=api,
                target=target,
                binding=binding,
                dispatch=dispatch,
                inventory=inventory,
                request_job=source.request_job,
                required_job=source.required_job,
                receipt_artifact=source.receipt_artifact,
                receipt_schema_path=schema,
                expected=ReadbackIdentity(standards, bootstrap, candidate),
                deadline=deadline,
                additional_variables=additional_variables,
                clock=monotonic,
            )
        _require_budget(deadline, monotonic)
        return result
    except DispatchError:
        raise
    except (
        ImportError,
        GitLabApiError,
        PipelineObservationError,
        WorkspaceError,
        OSError,
        TypeError,
        ValueError,
        KeyError,
    ):
        raise DispatchError("Selected-source CI result observation failed.") from None
    finally:
        if private is not None and (private.exists() or private.is_symlink()):
            raise DispatchError("Private CI observation cleanup is incomplete.")


def _rediscover_dispatch(
    api: DispatchApi,
    target: DispatchTarget,
    request: RequestDocument,
    variables: Sequence[PipelineVariable],
    *,
    started: datetime,
    finished: datetime,
    deadline: float,
    clock: Callable[[], float],
    wait: Callable[[float], None],
) -> DispatchReceipt:
    """Recover one ambiguous POST through fixed bounded native GET discovery.

    :param api: Existing project-bound transport; this function never sends POST.
    :param target: Original source/project selection, unchanged during recovery.
    :param request: Original caller byte identity and action.
    :param variables: Complete original transport tuple to match independently.
    :param started: Aware timestamp captured immediately before the POST attempt.
    :param finished: Aware timestamp captured when that single attempt failed.
    :param deadline: Original absolute monotonic dispatch deadline.
    :param clock: Monotonic clock sharing the deadline's time basis.
    :param wait: Bounded pause function; tests inject a non-sleeping clock advance.
    :returns: The only complete request match observed within the fixed bounds.
    :raises DispatchError: Discovery is incomplete, ambiguous, stale or exhausted.
    """
    if finished < started:
        raise DispatchError("The dispatch creation window cannot be established.")
    after = started - timedelta(seconds=REDISCOVERY_PADDING_SECONDS)
    before = finished + timedelta(seconds=REDISCOVERY_PADDING_SECONDS)
    query = urlencode(
        {
            "source": PipelineSource.API,
            "ref": target.source_ref,
            "sha": target.source_sha,
            "created_after": after.isoformat(),
            "created_before": before.isoformat(),
            "per_page": REDISCOVERY_CANDIDATE_LIMIT,
            "page": 1,
        }
    )
    for round_number in range(REDISCOVERY_ROUNDS):
        _require_budget(deadline, clock)
        response = api.request(
            "GET", "/pipelines?" + query, deadline=deadline, max_attempts=3
        )
        candidates = _objects(response.data)
        next_page = response.headers.get("x-next-page")
        if (
            len(candidates) > REDISCOVERY_CANDIDATE_LIMIT
            or next_page not in (None, "")
            or (next_page is None and len(candidates) == REDISCOVERY_CANDIDATE_LIMIT)
        ):
            raise DispatchError(
                "Dispatch rediscovery cannot prove a complete bounded candidate set."
            )
        matches: list[DispatchReceipt] = []
        identifiers: set[int] = set()
        for candidate in candidates:
            _require_budget(deadline, clock)
            identifier = _identifier(candidate.get("id"))
            timestamp = candidate.get("created_at")
            if identifier in identifiers or not isinstance(timestamp, str):
                raise DispatchError(
                    "The native discovery candidate identity is invalid."
                )
            identifiers.add(identifier)
            created = _utc(datetime.fromisoformat(timestamp.replace("Z", "+00:00")))
            if not after <= created <= before:
                raise DispatchError(
                    "The native discovery candidate is outside the fixed creation window."
                )
            match = _matching_dispatch(
                api, target, request, variables, identifier, deadline
            )
            if match is not None:
                matches.append(match)
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise DispatchError(
                "Dispatch rediscovery found more than one complete request match."
            )
        if round_number < len(REDISCOVERY_DELAYS):
            delay = REDISCOVERY_DELAYS[round_number]
            _require_budget(deadline, clock)
            if delay >= deadline - clock():
                raise DispatchError("The CI dispatch deadline has elapsed.")
            wait(delay)
    raise DispatchError(
        "The single POST outcome remains unresolved; do not repeat the request blindly."
    )


def _source_revision(api: DispatchApi, source_ref: str, deadline: float) -> str:
    """Resolve the selected native branch or tag through the existing read owner.

    :param api: Existing project-bound transport and bounded GET retry owner.
    :param source_ref: Explicit native source name, never a default in this core.
    :param deadline: Original absolute operation deadline.
    :returns: Exact lowercase source SHA with a matching native source name.
    :raises DispatchError: Source shape, name or SHA differs.
    :raises GitLabApiError: Source lookup fails for both its supported native forms.
    """
    encoded_ref = quote(source_ref, safe="")
    try:
        source = api.request(
            "GET",
            "/repository/branches/" + encoded_ref,
            deadline=deadline,
            max_attempts=3,
        ).data
    except GitLabApiError as error:
        if error.status_code != 404:
            raise
        source = api.request(
            "GET",
            "/repository/tags/" + encoded_ref,
            deadline=deadline,
            max_attempts=3,
        ).data
    selected = _object(source)
    sha = _object(selected.get("commit")).get("id")
    if (
        selected.get("name") != source_ref
        or not isinstance(sha, str)
        or re.fullmatch(r"[0-9a-f]{40}", sha) is None
    ):
        raise DispatchError("The selected native source identity is invalid.")
    return sha


def _configured_remote(remote: str) -> tuple[str, str, str]:
    """Translate the configured Git route without introducing a project default.

    :param remote: Private command output for this checkout's configured origin.
    :returns: HTTPS API origin, literal project path and expected public project URL.
    :raises DispatchError: The remote is absent, ambiguous or carries HTTP credentials.
    """
    value = remote.strip()
    if "://" not in value and ":" in value:
        value = "ssh://" + value.replace(":", "/", 1)
    selected = urlsplit(value)
    hostname = selected.hostname
    if (
        selected.scheme not in ("https", "ssh")
        or not hostname
        or selected.password is not None
        or (selected.scheme == "https" and selected.username is not None)
        or selected.query
        or selected.fragment
        or (selected.scheme == "ssh" and selected.port not in (None, 22))
    ):
        raise DispatchError("Configure an unambiguous authenticated GitLab remote.")
    authority = "[" + hostname + "]" if ":" in hostname else hostname
    if selected.scheme == "https" and selected.port is not None:
        authority += ":" + str(selected.port)
    project_path = (
        unquote(selected.path).rstrip("/").removeprefix("/").removesuffix(".git")
    )
    if (
        "/" not in project_path
        or any(part in ("", ".", "..") for part in project_path.split("/"))
        or "\\" in project_path
    ):
        raise DispatchError("The configured GitLab namespace/project path is invalid.")
    project_url = "https://" + authority + "/" + project_path
    return "https://" + authority + "/api/v4", project_path, project_url


def dispatch_from_checkout(
    preview: Preview,
    *,
    root: Path,
    environment: Mapping[str, str],
    binding: RequestBinding,
    deadline: float,
    source_ref: str | None = None,
    source: ReadbackSource | None = None,
    credentials_directory: Path | None = None,
    choose_credentials_directory: Callable[[str], Path | None] | None = None,
    clock: Callable[[], float] | None = None,
    execute: NativeRunner | None = None,
    api_factory: ProjectApiFactory | None = None,
) -> AppliedRequest:
    """Submit original caller bytes through the checkout's configured project.

    :param preview: Validated original caller input, unchanged by runtime resolution.
    :param root: Checkout whose configured Git origin selects the execution project.
    :param environment: Explicit apply-only credential input; no private files are read.
    :param binding: Existing transport key bindings from their shared owner.
    :param deadline: Original monotonic budget covering configuration and dispatch.
    :param source_ref: Explicit native ref, or the project's live default when omitted.
    :param source: Optional explicit source/producer bindings for CI result observation.
    :param credentials_directory: Optional export directory; create always verifies originals.
    :param choose_credentials_directory: Optional terminal adapter called after verification.
    :param clock: Optional monotonic clock for deterministic tests.
    :param execute: Existing bounded native runner, injectable for configured-Git fixtures.
    :param api_factory: Existing path-addressed shared-client factory, injectable in tests.
    :returns: Verified dispatch with CI evidence kept separate from deployment acceptance.
    :raises DispatchError: Configured route, authentication, source or submission fails.
    """
    from scripts.lib.gitlab_api import GitLabProjectApi
    from scripts.lib.toolbox import toolbox_process

    monotonic = time.monotonic if clock is None else clock
    run = toolbox_process.run_command if execute is None else execute
    factory = GitLabProjectApi.from_project_path if api_factory is None else api_factory
    receipt: DispatchReceipt | None = None
    try:
        _require_budget(deadline, monotonic)
        token = required_env(environment, "GITLAB_TOKEN")
        configured = run(
            ("git", "-C", str(root), "remote", "get-url", "origin"),
            timeout=_remaining_seconds(deadline, monotonic),
        )
        _require_budget(deadline, monotonic)
        origin, project_path, project_url = _configured_remote(configured.stdout)
        api = factory(origin, project_path, token, deadline=deadline, max_attempts=3)
        project = _object(
            api.request("GET", "", deadline=deadline, max_attempts=3).data
        )
        selected_ref = (
            project.get("default_branch") if source_ref is None else source_ref
        )
        if (
            _identifier(project.get("id")) != api.project_id
            or project.get("path_with_namespace") != project_path
            or project.get("web_url") != project_url
            or not isinstance(selected_ref, str)
            or not selected_ref.strip()
        ):
            raise DispatchError(
                "The configured project or selected native source differs."
            )
        source_sha = _source_revision(api, selected_ref, deadline)
        target = DispatchTarget(project_path, project_url, selected_ref, source_sha)
        additional_variables = caller_smoke_variables(preview, environment)
        receipt = submit_request(
            preview,
            api=api,
            target=target,
            binding=binding,
            deadline=deadline,
            additional_variables=additional_variables,
            clock=monotonic,
        )
        _require_budget(deadline, monotonic)
        readback = (
            None
            if source is None
            else observe_checkout_result(
                preview,
                api=api,
                target=target,
                dispatch=receipt,
                binding=binding,
                source=source,
                deadline=deadline,
                additional_variables=additional_variables,
                clock=monotonic,
            )
        )
        _require_budget(deadline, monotonic)
        export_failed = False

        def record_export_failure() -> None:
            """Keep local export status separate from a verified deployment."""
            nonlocal export_failed
            export_failed = True

        deployment = (
            None
            if preview.action is not Action.CREATE
            else retrieve_deployment_credentials(
                preview,
                api=api,
                target=target,
                dispatch=receipt,
                origin=origin,
                token=token,
                root=root,
                directory=credentials_directory,
                choose_directory=choose_credentials_directory,
                on_export_failure=record_export_failure,
                reference_pipeline_id=(
                    int(additional_variables[0].value) if additional_variables else None
                ),
                deadline=deadline,
                clock=monotonic,
            )
        )
        return AppliedRequest(receipt, readback, deployment, export_failed)
    except (
        DispatchError,
        GitLabApiError,
        PipelineObservationError,
        OSError,
        TypeError,
        ValueError,
        toolbox_process.NativeCommandError,
    ) as error:
        if isinstance(error, DispatchError):
            if receipt is None:
                raise
            message = str(error)
        else:
            message = "Configured CLI dispatch or native identity read-back failed."
        if receipt is not None:
            message += (
                f" Verified pipeline {receipt.pipeline_id}: {receipt.pipeline_url}."
                " Inspect this pipeline before resubmitting."
            )
        raise DispatchError(message) from None


def _write_original_credentials(directory: Path, credentials: object) -> dict[str, str]:
    """Write only verified originals to the exact explicitly selected directory."""
    from .cluster_state import ClusterCredentials, StateError
    from .cluster_state.credentials import write_original_credentials

    if not isinstance(credentials, ClusterCredentials):
        raise DispatchError("Original cluster credential values are invalid.")
    try:
        return {
            name: str(path)
            for name, path in write_original_credentials(credentials, directory).items()
        }
    except StateError as error:
        raise DispatchError(str(error)) from None


def retrieve_deployment_credentials(
    preview: Preview,
    *,
    api: DispatchApi,
    target: DispatchTarget,
    dispatch: DispatchReceipt,
    origin: str,
    token: str,
    root: Path,
    directory: Path | None,
    deadline: float,
    choose_directory: Callable[[str], Path | None] | None = None,
    on_export_failure: Callable[[], None] | None = None,
    reference_pipeline_id: int | None = None,
    clock: Callable[[], float] = time.monotonic,
    wait: Callable[[float], None] = time.sleep,
) -> dict[str, object] | None:
    """Return originals only after exact native lifecycle and GitLab read-back agree.

    :param preview: Original caller bytes and validated cluster identity.
    :param api: Existing deployment-project transport.
    :param target: Independently selected source/ref/project.
    :param dispatch: Original verified pipeline submission.
    :param origin: Same configured GitLab API origin.
    :param token: Existing caller GitLab authentication, never published.
    :param root: Existing checkout containing the state/deployment schemas.
    :param directory: Explicit caller export destination, taking precedence over a chooser.
    :param choose_directory: Prompt adapter supplied by an interactive caller only.
    :param on_export_failure: Separate local failure reporting without dropping the receipt.
    :param deadline: Original shared dispatch/observation budget.
    :param reference_pipeline_id: Explicit first-run selector for paired qualification.
    :param clock: The shared monotonic clock.
    :param wait: Bounded polling pause.
    :returns: Sanitized producer identity, original file digests and local export result.
    :raises DispatchError: Lifecycle, caller, originals or output cannot be verified.
    """
    from scripts.lib.gitlab_api import GitLabProjectApi, decode_json
    from scripts.lib.k8s.cluster_access import (
        ACCESS_SCHEMA_PATH,
        document_from_receipt,
        verify_access_result,
    )
    from scripts.lib.toolbox.toolbox_signals import recoverable_signals

    from .cluster_state import StateError, StateRepository
    from .cluster_state.credentials import NativeKeyTools

    try:
        if preview.action is not Action.CREATE:
            raise DispatchError("Credential retrieval requires a create request.")
        while True:
            _require_budget(deadline, clock)
            native = _read_dispatch_pipeline(
                api, target, dispatch.pipeline_id, deadline
            )
            status = _native_status(native.get("status"))
            if status.terminal:
                if status is not PipelineStatus.SUCCESS:
                    raise DispatchError("The requested deployment did not succeed.")
                break
            pause = min(2.0, deadline - clock())
            if pause <= 0:
                raise DispatchError("The deployment observation deadline has elapsed.")
            wait(pause)
        execution = admission_execution(api, target, dispatch, deadline)
        if execution is not None:
            _admission, producer = execution
            if producer is None:
                return None
            dispatch = producer
        jobs = _objects(
            api.collection(
                f"/pipelines/{dispatch.pipeline_id}/jobs?include_retried=false",
                deadline=deadline,
                max_attempts=3,
            )
        )
        job = _selected_result_job(
            jobs,
            name=LIFECYCLE_JOB,
            target=target,
            dispatch=dispatch,
            pipeline_status=status,
        )
        if job is None:
            raise DispatchError("The deployment producer is unavailable.")
        job_id = _identifier(job.get("id"))
        result = _object(
            decode_json(
                api.raw_get(
                    f"/jobs/{job_id}/artifacts/{LIFECYCLE_RESULT}",
                    deadline=deadline,
                    max_attempts=3,
                )
            )
        )
        caller = _object(decode_json(preview.submitted_document))
        cluster = _object(caller.get("cluster"))
        fqdn = str(cluster.get("name")) + "." + str(cluster.get("baseDomain"))
        identity = {
            "status": "passed",
            "action": preview.action,
            "cluster": fqdn,
            "project_id": dispatch.project_id,
            "pipeline_id": dispatch.pipeline_id,
            "job_id": job_id,
            "source_sha": dispatch.source_sha,
            "submitted_sha256": preview.submitted_sha256,
        }
        if any(result.get(key) != value for key, value in identity.items()):
            raise DispatchError(
                "Deployment result differs from the original caller or producer."
            )
        recorded = _object(result.get("credentials"))
        state_id = _identifier(recorded.get("state_project_id"))
        state_ref = recorded.get("state_ref")
        if not isinstance(state_ref, str):
            raise DispatchError("The credential state ref is unavailable.")
        repository = StateRepository(
            GitLabProjectApi(origin, state_id, token),
            state_ref,
            schema=_object(
                decode_json(
                    (root / "schemas/installer-state-manifest.schema.json").read_bytes()
                )
            ),
            spec_schema=_object(decode_json((root / "spec.schema").read_bytes())),
            deadline=deadline,
        )
        with (
            recoverable_signals(),
            TemporaryDirectory(prefix="cluster-access-") as name,
        ):
            originals = verify_access_result(
                recorded,
                repository=repository,
                fqdn=fqdn,
                schema=_object(decode_json((root / ACCESS_SCHEMA_PATH).read_bytes())),
                key_tools=NativeKeyTools(Path(name)),
            )
        _require_budget(deadline, clock)
        delivery = {**identity, "credentials": document_from_receipt(originals)}
        if reference_pipeline_id is not None:
            from .cluster_journey import verify_pair_result

            delivery["pairValidation"] = verify_pair_result(
                api,
                result=result,
                reference_pipeline_id=reference_pipeline_id,
                pipeline_id=dispatch.pipeline_id,
                job_id=job_id,
                source_sha=dispatch.source_sha,
                submitted_sha256=preview.submitted_sha256,
                fqdn=fqdn,
                deadline=deadline,
            )
        elif result.get("pairValidation") is not None:
            raise DispatchError("The deployment returned unrequested paired evidence.")
        try:
            if directory is None and choose_directory is not None:
                directory = choose_directory(fqdn)
            if directory is not None:
                delivery["files"] = _write_original_credentials(
                    directory, originals.credentials
                )
        except (OSError, RuntimeError, ValueError, KeyboardInterrupt):
            if on_export_failure is None:
                raise
            on_export_failure()
        return delivery
    except DispatchError:
        raise
    except (
        GitLabApiError,
        PipelineObservationError,
        StateError,
        OSError,
        TypeError,
        ValueError,
    ):
        raise DispatchError(
            "Original deployment credentials could not be verified or delivered."
        ) from None


def submit_request(
    preview: Preview,
    *,
    api: DispatchApi,
    target: DispatchTarget,
    binding: RequestBinding,
    deadline: float,
    additional_variables: Sequence[PipelineVariable] = (),
    clock: Callable[[], float] | None = None,
    utc_now: Callable[[], datetime] | None = None,
    wait: Callable[[float], None] | None = None,
) -> DispatchReceipt:
    """Submit once and independently verify the selected native pipeline tuple.

    :param preview: Existing validated preview containing the original caller bytes.
    :param api: Existing project-bound client; shared HTTP owns retry and decoding.
    :param target: Explicit project route, selected branch/tag and resolved source SHA.
    :param binding: Accepted variable names supplied by their configuration owner.
    :param deadline: Original absolute monotonic deadline covering all calls and waits.
    :param additional_variables: Explicit operation metadata; duplicate transport keys fail.
    :param clock: Optional monotonic clock; native time.monotonic is the default.
    :param utc_now: Optional aware UTC clock for the fixed POST creation window.
    :param wait: Optional pause function; native time.sleep is the default.
    :returns: A submission receipt, never evidence of receiving-job or deployment success.
    :raises DispatchError: Preflight, POST, source, read-back or bounded recovery fails.
    """
    monotonic = time.monotonic if clock is None else clock
    current_utc = (lambda: datetime.now(UTC)) if utc_now is None else utc_now
    pause = time.sleep if wait is None else wait
    try:
        variables = (
            *cli_request_variables(
                preview, source_sha=target.source_sha, binding=binding
            ),
            *additional_variables,
        )
        request = _validated_document(
            preview.action,
            target.source_sha,
            preview.submitted_document,
            preview.submitted_sha256,
        )
        if len({variable.key for variable in variables}) != len(variables):
            raise DispatchError("Transport variable bindings must remain distinct.")
        _require_budget(deadline, monotonic)
        project = _object(
            api.request("GET", "", deadline=deadline, max_attempts=3).data
        )
        if (
            _identifier(project.get("id")) != api.project_id
            or project.get("path_with_namespace") != target.project_path
            or project.get("web_url") != target.project_url
            or not target.source_ref
        ):
            raise DispatchError(
                "The selected project route differs from native project identity."
            )
        if _source_revision(api, target.source_ref, deadline) != target.source_sha:
            raise DispatchError(
                "The selected source changed before pipeline submission."
            )
        _require_budget(deadline, monotonic)
        started = _utc(current_utc())
        try:
            created = api.request(
                "POST",
                "/pipeline",
                {
                    "ref": target.source_ref,
                    "variables": [
                        {
                            "key": variable.key,
                            "value": variable.value,
                            "variable_type": variable.variable_type,
                        }
                        for variable in variables
                    ],
                },
                deadline=deadline,
                max_attempts=1,
            ).data
        except GitLabApiError as error:
            status = error.status_code
            if status is not None and status != 408 and status < 500:
                raise
            return _rediscover_dispatch(
                api,
                target,
                request,
                variables,
                started=started,
                finished=_utc(current_utc()),
                deadline=deadline,
                clock=monotonic,
                wait=pause,
            )
        posted = _object(created)
        pipeline_id = _identifier(posted.get("id"))
        native_target = PipelineTarget(
            api.project_id, target.source_ref, target.source_sha
        )
        if not _identity_matches(posted, native_target) or posted.get(
            "web_url"
        ) != target.project_url.rstrip("/") + "/-/pipelines/" + str(pipeline_id):
            raise DispatchError(
                "The POST receipt differs from the selected project or source."
            )
        _require_budget(deadline, monotonic)
        receipt = _matching_dispatch(
            api, target, request, variables, pipeline_id, deadline
        )
        if receipt is None:
            raise DispatchError(
                "Independent pipeline variable read-back differs from the submitted tuple."
            )
        return receipt
    except DispatchError:
        raise
    except (GitLabApiError, PipelineObservationError, OSError, TypeError, ValueError):
        raise DispatchError(
            "CI dispatch or independent native read-back failed; inspect the selected pipeline."
        ) from None
