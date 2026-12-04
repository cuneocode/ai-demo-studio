"""Bind configured Prism credentials and policy to the standalone client."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from scripts.lib.project_config import (
    ci_key,
    required_env,
    required_positive_integer,
)

from .prism_options import PrismCentralInput, central_options

if TYPE_CHECKING:
    from nutanix_prism_common import ConnectionOptions


class PrismEnvironment(StrEnum):
    """Name the existing CI bindings for the shared Prism connection."""

    ADDRESS = PrismCentralInput.ADDRESS
    PORT = PrismCentralInput.PORT
    USERNAME = PrismCentralInput.USERNAME
    PASSWORD_FILE = PrismCentralInput.PASSWORD_FILE
    CA_FILE = PrismCentralInput.CA_FILE
    TIMEOUT = "PRISM_REQUEST_TIMEOUT_SECONDS"
    ATTEMPTS = "PRISM_REQUEST_ATTEMPTS"


ONE_ATTEMPT: Final = 1
PROTECTED_REQUEST_TIMEOUT_LIMIT: Final = 30


def connection_options(
    environment: Mapping[str, str],
    project: str,
    *,
    required_ca: bool,
    attempts: int | None = None,
    timeout_cap: int | None = None,
) -> ConnectionOptions:
    """Use one binding owner while retaining each caller's explicit policy.

    SDK imports remain lazy so lifecycle input validation cannot preload a source
    package before its independently qualified wheel is installed.

    :param environment: Existing protected CI credential and trust bindings.
    :param project: Project name resolved through the tracked configuration.
    :param required_ca: Require the configured CA File for a protected operation.
    :param attempts: Explicit attempt count, or the configured read-only default.
    :param timeout_cap: Optional caller ceiling on the configured request timeout.
    :returns: Immutable standalone-client connection options.
    :raises ValueError: A required binding is absent or malformed.
    :raises OSError: A configured credential File cannot be read.
    """
    timeout = required_positive_integer(
        environment, ci_key(project, PrismEnvironment.TIMEOUT)
    )
    if timeout_cap is not None:
        if type(timeout_cap) is not int or timeout_cap <= 0:
            raise ValueError("Prism request timeout ceiling is invalid")
        timeout = min(timeout, timeout_cap)
    selected_attempts = (
        required_positive_integer(
            environment, ci_key(project, PrismEnvironment.ATTEMPTS)
        )
        if attempts is None
        else attempts
    )
    if required_ca:
        required_env(environment, PrismCentralInput.CA_FILE)
    return central_options(
        environment,
        timeout_seconds=timeout,
        max_attempts=selected_attempts,
    )
