"""Resolve caller previews and explicitly confirmed configured-project dispatch.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import argparse
import hashlib
import json
import logging
import os
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final, NoReturn, TypedDict

from scripts.lib.diagnostics import JSON_STYLE
from scripts.lib.smoke.smoke_contract import AGGREGATE_JOB, Action

LOGGER: Final = logging.getLogger(__name__)
# Error classes whose messages failure_cause() prints; every other class is
# reported by name only. On the cluster_request.py paths (render_received_request,
# verify_received_request, publish_request_verification) these classes carry
# only literal text or CI variable key names. DispatchError elsewhere can carry
# a pipeline URL (dispatch_from_checkout) or StateError text; review a new
# caller of failure_cause() against its paths.
CONTROLLED_FAILURE_CLASSES: Final = (
    ("scripts.lib.k8s.cluster_dispatch", "DispatchError"),
    ("scripts.lib.ci_variables", "CiVariableError"),
)
PREVIEW_LOG_FORMAT: Final = "text"
PREVIEW_LOG_LEVEL: Final = "info"
PREVIEW_RUN_ID: Final = ""
ACCESS_SAVE_REPLY_MARKER: Final = "Enter a directory, or press Enter to skip: "
PUBLIC_FIELDS: Final = (
    "specVersion",
    "cluster",
    "MACHINE_NETWORK_CIDR",
    "API_VIP",
    "INGRESS_VIP",
    "controlPlane",
    "workers",
    "networking",
    "publish",
    "fips",
    "featureSet",
    "nutanix",
    "loadBalancer",
)

# Invoke the owning functions without entering the full, secret-bearing renderer.
MATERIALIZE: Final = """
set -Eeuo pipefail
source "${1%/*}/lib/bash/core/bash_runtime.bash"
exec "$(ci_bash5_resolve)" -c '
  set -Eeuo pipefail
  source "$1"
  caller=$(k8s_deployer_materialize_spec_defaults /dev/stdin "$2")
  k8s_deployer_materialize_runtime_defaults "$caller" "$2"
' caller-defaults "$1" "$2"
"""


class PreviewError(ValueError):
    """Carry a controlled diagnostic and an existing sysexits status."""

    def __init__(self, message: str, code: int) -> None:
        """Bind a sanitized failure to its command exit class.

        :param message: Controlled explanation without raw input or native output.
        :param code: Usage, data, missing-input, or unavailable exit status.
        """
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class Preview:
    """Keep submitted bytes distinct from the resolved, caller-only snapshot.

    ``resolved_json`` remains private because it may contain proxy settings.
    ``public_json`` contains only the explicitly selected caller-safe fields.
    Digests cover the exact submitted bytes and canonical resolved UTF-8 JSON,
    respectively; neither identifies an applied plan or a dispatch receipt.
    """

    action: Action
    submitted_document: bytes
    submitted_sha256: str
    resolved_sha256: str
    resolved_json: str
    public_json: str
    allocation_pending: bool = False


def preview(
    action: str,
    submitted_document: bytes,
    *,
    schema_path: Path,
    renderer_path: Path,
    timeout: int,
) -> Preview:
    """Validate and default one in-memory caller document without external writes.

    :param action: Explicit create or delete operation; no identity is inferred.
    :param submitted_document: Original UTF-8 caller bytes, retained unchanged.
    :param schema_path: Existing versioned caller schema and default authority.
    :param renderer_path: Existing renderer whose caller-default functions run.
    :param timeout: Positive bound in seconds for native default materialization.
    :returns: Immutable preview with separate submitted and resolved identities.
    :raises PreviewError: Arguments, caller data, dependencies, or defaults fail.
    """
    try:
        selected = Action(action)
    except ValueError:
        raise PreviewError("Select create or delete.", os.EX_USAGE) from None
    if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
        raise PreviewError("--timeout requires positive seconds.", os.EX_USAGE)

    # Help imports none of the optional runtime dependencies.
    try:
        from jsonschema.exceptions import SchemaError
        from referencing.exceptions import Unresolvable

        from scripts.lib.deployment_spec import (
            InputMode,
            InputValidationError,
            load_schema,
            validate_input,
        )
        from scripts.lib.http_api import reject_constant, unique_object
        from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command
        from scripts.lib.toolbox.toolbox_signals import recoverable_signals
    except ImportError:
        raise PreviewError(
            "Preview requires the environment declared in environment.yml.",
            os.EX_UNAVAILABLE,
        ) from None

    try:
        document = json.loads(
            submitted_document.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
    except (ValueError, UnicodeError, RecursionError):
        raise PreviewError(
            "Caller input must be strict UTF-8 JSON.", os.EX_DATAERR
        ) from None

    if not renderer_path.is_file():
        raise PreviewError("Restore the caller renderer.", os.EX_NOINPUT)
    try:
        schema = load_schema(schema_path)
        # Check explicit values before jq can default, coerce, or reshape them.
        validate_input(document, schema, mode=InputMode.CALLER)
        with recoverable_signals():
            materialized = run_command(
                (
                    "bash",
                    "-c",
                    MATERIALIZE,
                    "caller-preview",
                    str(renderer_path),
                    str(schema_path),
                ),
                input_text=json.dumps(document, allow_nan=False),
                timeout=timeout,
            )
        resolved = json.loads(
            materialized.stdout,
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
        validate_input(resolved, schema, mode=InputMode.CALLER)
        resolved_json = json.dumps(
            resolved, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        public_json = json.dumps(
            {name: resolved[name] for name in PUBLIC_FIELDS if name in resolved},
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except InputValidationError as error:
        fields = "; ".join(f"{issue.field()}: {issue.rule}" for issue in error.issues)
        raise PreviewError(
            "Repair caller fields using spec.schema: " + fields, os.EX_DATAERR
        ) from None
    except NativeCommandError:
        raise PreviewError(
            "Caller default materialization failed; check Bash 5, jq and --timeout.",
            os.EX_UNAVAILABLE,
        ) from None
    except FileNotFoundError:
        raise PreviewError(
            "Restore the schema and Bash/jq toolchain.", os.EX_NOINPUT
        ) from None
    except OSError:
        raise PreviewError(
            "Preview input or toolchain is unreadable.", os.EX_NOINPUT
        ) from None
    except (ValueError, UnicodeError, SchemaError, Unresolvable, RecursionError):
        raise PreviewError(
            "Caller defaults or selected schema are invalid.", os.EX_DATAERR
        ) from None

    return Preview(
        selected,
        submitted_document,
        hashlib.sha256(submitted_document).hexdigest(),
        hashlib.sha256(resolved_json.encode("utf-8")).hexdigest(),
        resolved_json,
        public_json,
        allocation_pending=any(
            name not in resolved
            for name in ("MACHINE_NETWORK_CIDR", "API_VIP", "INGRESS_VIP")
        ),
    )


class Help(TypedDict):
    """Expose the existing documentation contract's machine-help fields."""

    summary: str
    description: str
    examples: list[str]
    options: list[str]
    output_modes: list[str]
    operations: list[str]
    usage: str


def help_document() -> Help:
    """Describe all preview arguments for human and machine consumers.

    :returns: The documentation contract's shared help representation.
    """
    return {
        "summary": "k8s-deployer: preview a cluster request or explicitly dispatch it",
        "description": "Audience: HOTT team and automation. Preview needs no credentials or external calls. Confirmed apply uses the configured GitLab remote and existing GITLAB_TOKEN input.",
        "examples": [
            "Preview creation: ./k8s-deployer create --spec spec.json",
            "Preview deletion: ./k8s-deployer delete --spec spec.json --dry-run",
            "Dispatch original caller input: ./k8s-deployer create --spec caller.json --apply --confirm-create",
            'Receive verified originals: ./k8s-deployer create --spec caller.json --apply --confirm-create --credentials-dir cluster-access --timeout "$K8S_DEPLOYER_OPERATION_TIMEOUT_SECONDS"',
            "Inspect machine help: ./k8s-deployer --help json",
        ],
        "options": [
            "create|delete: required operation; preview is the default",
            "--spec PATH: required caller JSON; preserves the original bytes",
            "--dry-run: explicit preview (the default)",
            "--apply: dispatch the original caller bytes through the configured GitLab project",
            "--ref REF: apply uses this native branch or tag; omission uses the project's live default branch",
            "--confirm-create, --confirm-delete: apply requires exactly the flag matching the selected action",
            "--credentials-dir PATH: export the three verified originals without prompting; interactive text mode asks when no directory is supplied",
            "--timeout SECONDS: explicit preview cap, or injected PREVIEW_TIMEOUT_SECONDS; confirmed create requires injected OPERATION_TIMEOUT_SECONDS and cannot extend it",
            "--log-format text|json: diagnostic format (default: text)",
            "--log-level debug|info|warning|error: diagnostic threshold (default: info)",
            "--log-file PATH: append controlled diagnostics to a local file",
            "--run-id ID: diagnostic correlation label (default: empty)",
            "-h, --help [text|json]: help without runtime dependencies (default: text)",
        ],
        "output_modes": [
            "preview stdout: caller-safe JSON using spec.schema; unresolved network/VIP fields remain absent and proxy settings are omitted",
            "preview stderr: IPAM resolution pending when network or VIP values are absent; no addresses are claimed",
            "create apply stdout: verified dispatch, deployment_status=passed and original-file locations after native lifecycle acceptance; an explicit or interactively selected directory additionally receives the originals",
            "delete apply stdout: verified dispatch with deployment_status=unverified; dispatch alone does not prove deletion",
            "stderr: controlled preview/dispatch diagnostics and submitted-input identity at info level",
        ],
        "operations": [
            "ipam --help: inspect VIP inventory",
            "ipam --ci --help: run an IPAM job with explicit CI inputs",
        ],
        "usage": "./k8s-deployer {create,delete,ipam} [options]",
    }


class _Parser(argparse.ArgumentParser):
    """Prevent argparse from reflecting rejected values into diagnostics."""

    def error(self, message: str) -> NoReturn:
        """Reject usage without printing raw arguments or file paths.

        :param message: Native argparse diagnostic; intentionally withheld.
        :raises PreviewError: Any argument is missing or unsupported.
        """
        raise PreviewError(
            "Invalid command line; use --help for supported options.", os.EX_USAGE
        )


def _report_failure(message: str, next_step: str, *, logging_configured: bool) -> None:
    """Send controlled failures through configured sinks or safe stderr fallback.

    :param message: Sanitized explanation without raw caller or native output.
    :param next_step: Controlled recovery instruction.
    :param logging_configured: Whether this invocation initialized logging.
    """
    for line in ("BLOCKER: " + message, "SAFE_NEXT_STEP: " + next_step):
        if logging_configured:
            LOGGER.error(line)
        else:
            print(line, file=sys.stderr)


def failure_cause(error: BaseException) -> str:
    """Name a caught failure without caller values or native output.

    Only modules already imported are consulted, so reporting a failure never
    imports code.

    :param error: The caught failure.
    :returns: The error class name, followed by its message when the class is
        listed in CONTROLLED_FAILURE_CLASSES.
    """
    name = type(error).__name__
    for module_name, class_name in CONTROLLED_FAILURE_CLASSES:
        controlled = getattr(sys.modules.get(module_name), class_name, None)
        if isinstance(controlled, type) and isinstance(error, controlled):
            return f"{name}: {error}"
    return name


def failure_site(error: BaseException) -> str:
    """Identify the raising source line without exposing exception text or inputs.

    :param error: Caught failure with an optional traceback.
    :returns: Source basename and line, or an unknown marker without a traceback.
    """
    frame = error.__traceback__
    if frame is None:
        return "unknown"
    while frame.tb_next is not None:
        frame = frame.tb_next
    return f"{Path(frame.tb_frame.f_code.co_filename).name}:{frame.tb_lineno}"


def report_preview_failure(error: PreviewError, *, logging_configured: bool) -> None:
    """Report a controlled preview failure through the caller's diagnostic sink."""
    _report_failure(
        str(error),
        "Use --help and repair the request privately.",
        logging_configured=logging_configured,
    )


def configured_cli_timeout(root, environment, *, action, apply, timeout):
    """Resolve an offline cap from explicit input or injected operational settings.

    :param root: Checkout providing the canonical project identity.
    :param environment: Explicit caller inputs, never fetched from a service here.
    :param action: Selected public create/delete action.
    :param apply: Whether confirmed dispatch is requested.
    :param timeout: Optional explicit positive caller cap.
    :returns: Configured budget, shortened by an explicit create cap if supplied.
    :raises PreviewError: Required configuration or the explicit cap is invalid.
    """
    if timeout is not None and (type(timeout) is not int or timeout <= 0):
        raise PreviewError("--timeout requires positive seconds.", os.EX_USAGE)
    if timeout is not None and not (apply and action == Action.CREATE):
        return timeout
    from scripts.lib.project_config import (
        ci_key,
        project_name,
        required_positive_integer,
    )

    suffix = (
        "OPERATION_TIMEOUT_SECONDS"
        if apply and action == Action.CREATE
        else "PREVIEW_TIMEOUT_SECONDS"
    )
    try:
        configured = required_positive_integer(
            environment, ci_key(project_name(root), suffix)
        )
    except (TypeError, ValueError) as error:
        raise PreviewError(str(error), os.EX_CONFIG) from None
    return configured if timeout is None else min(configured, timeout)


def preview_checkout(
    action: Action, submitted: bytes, *, root: Path, timeout: int
) -> Preview:
    """Resolve a caller using the checked-out schema and native renderer."""
    return preview(
        action,
        submitted,
        schema_path=root / "spec.schema",
        renderer_path=root / "scripts/render_input_spec.sh",
        timeout=timeout,
    )


def emit_preview(result: Preview) -> None:
    """Write only the caller-safe result and its diagnostic input identities."""
    LOGGER.info(
        "PREVIEW %s only; no dispatch or external writes; submitted-sha256=%s resolved-preview-sha256=%s",
        result.action,
        result.submitted_sha256,
        result.resolved_sha256,
    )
    if result.allocation_pending:
        LOGGER.info(
            "IPAM resolution pending; the protected pipeline must resolve the configured network and reserved VIP pair."
        )
    print(result.public_json)


def configure_preview_logging(
    log_format: str = PREVIEW_LOG_FORMAT,
    log_level: str = PREVIEW_LOG_LEVEL,
    run_id: str = PREVIEW_RUN_ID,
    log_file: Path | None = None,
) -> None:
    """Configure the diagnostic sinks shared by caller previews."""
    from scripts.lib.toolbox.toolbox_output import configure_logging

    configure_logging(log_format, log_level, run_id, log_file)


def _choose_access_directory(fqdn: str) -> Path | None:
    """Choose one destination after verified deployment, or keep only references.

    :param fqdn: The independently verified cluster identity.
    :returns: A user-chosen directory, or None after a blank reply or EOF.
    """
    sys.stderr.write(
        f"Where should I save the access files? Suggested: {fqdn}. "
        + ACCESS_SAVE_REPLY_MARKER
    )
    sys.stderr.flush()
    value = sys.stdin.readline().strip()
    sys.stderr.write("\n")
    sys.stderr.flush()
    return Path(value).expanduser() if value else None


def main(
    arguments: Sequence[str] | None = None,
    *,
    root: Path,
    environment: Mapping[str, str] | None = None,
) -> int:
    """Adapt caller inputs to preview or explicitly confirmed shared dispatch.

    :param arguments: Explicit argument sequence, or the process command line.
    :param root: Checkout containing the existing schema and caller renderer.
    :param environment: Explicit apply inputs, defaulting to this process environment.
    :returns: Zero for help, preview or verified dispatch; otherwise a sysexits status.
    """
    parser = _Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("action", nargs="?", choices=tuple(Action))
    parser.add_argument("--spec", type=Path)
    parser.add_argument(
        "-h", "--help", nargs="?", const="text", choices=("text", "json")
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--ref")
    parser.add_argument("--confirm-create", action="store_true")
    parser.add_argument("--confirm-delete", action="store_true")
    parser.add_argument("--credentials-dir", type=Path)
    parser.add_argument("--timeout", type=int)
    parser.add_argument(
        "--log-format",
        choices=(PREVIEW_LOG_FORMAT, JSON_STYLE),
        default=PREVIEW_LOG_FORMAT,
    )
    parser.add_argument(
        "--log-level",
        choices=("debug", "info", "warning", "error"),
        default=PREVIEW_LOG_LEVEL,
    )
    parser.add_argument("--log-file", type=Path)
    parser.add_argument("--run-id", default=PREVIEW_RUN_ID)
    logging_configured = False
    try:
        args = parser.parse_args(arguments)
        if args.help:
            document = help_document()
            if args.help == "json":
                print(json.dumps(document))
            else:
                for heading, contents in document.items():
                    print(heading.replace("_", " ").capitalize() + ":")
                    for line in contents if isinstance(contents, list) else [contents]:
                        print("  " + line)
                    print()
            return os.EX_OK
        if args.action is None or args.spec is None:
            raise PreviewError(
                "Provide create/delete, --spec and positive --timeout seconds.",
                os.EX_USAGE,
            )
        confirmations = (args.confirm_create, args.confirm_delete)
        if (
            args.apply
            and (
                args.dry_run
                or confirmations
                != (args.action == Action.CREATE, args.action == Action.DELETE)
            )
        ) or (not args.apply and any(confirmations)):
            raise PreviewError(
                "Apply requires exactly its matching action confirmation and no dry-run.",
                os.EX_USAGE,
            )
        if args.credentials_dir is not None and (
            not args.apply or args.action != Action.CREATE
        ):
            raise PreviewError(
                "--credentials-dir requires confirmed create apply.", os.EX_USAGE
            )
        native = os.environ if environment is None else environment
        args.timeout = configured_cli_timeout(
            root, native, action=args.action, apply=args.apply, timeout=args.timeout
        )
        if args.log_file is not None and (
            args.log_file.resolve() == args.spec.resolve()
            or (args.log_file.exists() and args.log_file.samefile(args.spec))
        ):
            raise PreviewError(
                "The log file must not overwrite caller input.", os.EX_USAGE
            )
        submitted = args.spec.read_bytes()
        configure_preview_logging(
            args.log_format, args.log_level, args.run_id, args.log_file
        )
        logging_configured = True
        deadline = time.monotonic() + args.timeout
        result = preview_checkout(
            args.action, submitted, root=root, timeout=args.timeout
        )
        if args.apply:
            from scripts.lib.k8s import cluster_dispatch as core
            from scripts.lib.smoke.smoke_contract import REQUEST_ENV_KEYS, REQUEST_JOB

            try:
                dispatch_options = {}
                if args.ref is not None:
                    dispatch_options["source_ref"] = args.ref
                if args.credentials_dir is not None:
                    dispatch_options["credentials_directory"] = args.credentials_dir
                elif (
                    args.action == Action.CREATE
                    and args.log_format != JSON_STYLE
                    and sys.stdin.isatty()
                    and sys.stderr.isatty()
                ):
                    dispatch_options["choose_credentials_directory"] = (
                        _choose_access_directory
                    )
                applied = core.dispatch_from_checkout(
                    result,
                    root=root,
                    environment=os.environ if environment is None else environment,
                    binding=core.RequestBinding("CLUSTER_ACTION", *REQUEST_ENV_KEYS),
                    deadline=deadline,
                    source=core.ReadbackSource(
                        "standards-binding.yaml",
                        "inventory/ci/smoke-tests.yaml",
                        "inventory/ci/cluster-request.schema.json",
                        "toolbox.present",
                        REQUEST_JOB,
                        AGGREGATE_JOB,
                        "reports/cluster-request/receipt.json",
                    ),
                    **dispatch_options,
                )
            except core.DispatchError as error:
                raise PreviewError(str(error), os.EX_UNAVAILABLE) from None
            LOGGER.info(
                "DISPATCH verified; submitted-sha256=%s", result.submitted_sha256
            )
            print(
                json.dumps(
                    {
                        "dispatch": asdict(applied.dispatch),
                        "ci_readback": None
                        if applied.readback is None
                        else asdict(applied.readback),
                        "deployment_status": (
                            "passed" if applied.deployment is not None else "unverified"
                        ),
                        "deployment": applied.deployment,
                    },
                    sort_keys=True,
                )
            )
            if applied.credential_export_failed:
                LOGGER.error(
                    "Local access-file export failed. The cluster is deployed; "
                    "use the verified GitLab file references in the result."
                )
                return os.EX_CANTCREAT
            return os.EX_OK
        emit_preview(result)
    except PreviewError as error:
        report_preview_failure(error, logging_configured=logging_configured)
        return error.code
    except OSError:
        _report_failure(
            "caller input or log destination is unavailable.",
            "Supply readable --spec and a writable --log-file if selected.",
            logging_configured=logging_configured,
        )
        return os.EX_NOINPUT
    return os.EX_OK
