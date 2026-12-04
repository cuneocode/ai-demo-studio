"""Read private installer input and dispatch the selected Prism operation."""

import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from nutanix_prism_common import (
    AdminRoleError,
    IncompleteCollectionError,
    PrismError,
    decode_object,
    error_detail,
)

from scripts.lib.k8s import cluster_cli
from scripts.lib.project_config import ci_key, project_name, required_positive_integer

from . import prism_adapter
from .prism_adapter import InstallerReadMode
from .prism_stuck_upload import ReleaseScope

DEFAULT_REJECTION_LABEL: Final = "Prism read failed"
RELEASE_REJECTION_LABEL: Final = "Prism upload release failed"


class InstallerOperationError(RuntimeError):
    """Carry a sanitized failure to the command dispatcher."""


def execute(
    options: Sequence[str],
    *,
    release: bool,
    root: Path,
    environment: Mapping[str, str] | None,
) -> None:
    """Run the selected installer operation and print its native evidence.

    :param options: Arguments for the selected operation.
    :param release: Select upload release when true, installer read otherwise.
    :param root: Checkout supplying the CI setting names.
    :param environment: Explicit CI values or the process environment.
    :raises InstallerOperationError: Prism rejected the operation or returned incomplete evidence.
    """
    label = RELEASE_REJECTION_LABEL if release else DEFAULT_REJECTION_LABEL
    try:
        if release:
            _release_installer_uploads(options, root=root, environment=environment)
        else:
            _read_installer_input(options, root=root, environment=environment)
    except IncompleteCollectionError:
        raise InstallerOperationError("Prism list evidence is incomplete.") from None
    except AdminRoleError as error:
        # The shell maps the failed step to its existing installer diagnostic.
        print(
            json.dumps({"reason": error.reason.value, "reasonName": error.reason.name})
        )
        raise InstallerOperationError(DEFAULT_REJECTION_LABEL) from None
    except PrismError as error:
        raise InstallerOperationError(f"{label} ({error_detail(error)}).") from None


def _read_installer_input(
    arguments: Sequence[str],
    *,
    root: Path,
    environment: Mapping[str, str] | None,
) -> None:
    """
    Read the installer's private stdin and write the complete JSON response.
    :param arguments: Single installer read selector.
    :param root: Project checkout used to resolve the request limits.
    :param environment: Explicit CI settings or the process environment.
    """

    try:
        (selector,) = arguments
        mode = InstallerReadMode.__members__.get(selector) or InstallerReadMode(
            selector
        )
    except ValueError:
        raise ValueError("Unsupported installer read mode") from None
    document, target, method, path, payload = _private_fields(5)
    timeout_seconds, max_attempts = _request_limits(root, environment)
    result = prism_adapter.read_resolved(
        decode_object(document.encode()),
        target,
        method,
        path,
        payload,
        timeout_seconds=timeout_seconds,
        max_attempts=max_attempts,
        mode=mode,
    )
    print(json.dumps(result, separators=(",", ":"), allow_nan=False))


def _release_installer_uploads(
    arguments: Sequence[str],
    *,
    root: Path,
    environment: Mapping[str, str] | None,
) -> None:
    """Cancel the installer's stuck image uploads and write their records as JSON.

    Stdin holds the resolved deployment and the infrastructure ID, each
    NUL-terminated; the one argument names the release scope. Each upload's
    outcome is logged to stderr as it happens, so a cancel stays on record when
    a later upload fails and no records reach stdout.
    """

    try:
        (selector,) = arguments
        scope = ReleaseScope(selector)
    except ValueError:
        raise ValueError("Unsupported upload release scope") from None
    document, infrastructure_id = _private_fields(2)
    timeout_seconds, max_attempts = _request_limits(root, environment)
    cluster_cli.configure_preview_logging()
    released = prism_adapter.release_resolved(
        decode_object(document.encode()),
        infrastructure_id,
        scope,
        timeout_seconds=timeout_seconds,
        max_attempts=max_attempts,
    )
    print(json.dumps(released, separators=(",", ":"), allow_nan=False))


def _private_fields(count: int) -> list[str]:
    """Read the installer's private stdin as exactly count NUL-terminated fields.

    :param count: Number of fields the command expects.
    :returns: The fields in order.
    :raises ValueError: The framing differs.
    """
    fields = sys.stdin.buffer.read().decode("utf-8").split("\0")
    if len(fields) != count + 1 or fields[-1]:
        raise ValueError("Invalid installer input framing")
    return fields[:-1]


def _request_limits(
    root: Path, environment: Mapping[str, str] | None
) -> tuple[int, int]:
    """Read the configured Prism request timeout and attempts at the entrypoint.

    :param root: Current project checkout, which names the CI keys.
    :param environment: Caller-supplied CI mapping, or None for the process.
    :returns: The request timeout in seconds and the maximum attempts.
    :raises ValueError: A setting is absent or malformed.
    """

    native = os.environ if environment is None else environment
    project = project_name(root)
    return (
        required_positive_integer(
            native, ci_key(project, "PRISM_REQUEST_TIMEOUT_SECONDS")
        ),
        required_positive_integer(native, ci_key(project, "PRISM_REQUEST_ATTEMPTS")),
    )
