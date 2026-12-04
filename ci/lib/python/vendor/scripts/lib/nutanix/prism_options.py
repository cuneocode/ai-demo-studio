"""Build Prism Central connection options for the installer.

The five inputs are the Prism Central variables defined in
docs/phase1_contract.md and published to CI by bootstrap_civars.sh:
PRISM_CENTRAL_ADDRESS, PRISM_CENTRAL_PORT, PRISM_CENTRAL_USERNAME,
PRISM_CENTRAL_PASSWORD_FILE and PRISM_CA_BUNDLE_FILE. The password and CA
inputs name files. An empty PRISM_CA_BUNDLE_FILE selects system trust, as
docs/exec-plans/active/standalone-prism-library.md (M5) requires; it never
disables certificate verification.

The installer reads its Prism connection settings through this module.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import TYPE_CHECKING

from scripts.lib.project_config import (
    required_env,
    required_file,
    required_positive_integer,
)

if TYPE_CHECKING:
    from nutanix_prism_common import ConnectionOptions


class PrismCentralInput(StrEnum):
    """Name the Prism Central inputs that the installer reads."""

    ADDRESS = "PRISM_CENTRAL_ADDRESS"
    PORT = "PRISM_CENTRAL_PORT"
    USERNAME = "PRISM_CENTRAL_USERNAME"
    PASSWORD_FILE = "PRISM_CENTRAL_PASSWORD_FILE"
    CA_FILE = "PRISM_CA_BUNDLE_FILE"


def central_options(
    environment: Mapping[str, str],
    *,
    timeout_seconds: float | None = None,
    max_attempts: int | None = None,
) -> ConnectionOptions:
    """Read the five Prism Central inputs and return validated options.

    Example: ADDRESS=pc.example.test and PORT=9440 give the endpoint
    https://pc.example.test:9440. The password is the password file's text
    without its trailing line ending.

    :param environment: Caller-supplied variable mapping, usually os.environ.
    :param timeout_seconds: Per-request timeout; None keeps the package default.
    :param max_attempts: Read attempts per request; None keeps the package default.
    :returns: Connection options; timeout and attempts use the package defaults
        unless given.
    :raises ValueError: An input is missing, the port is not a positive
        integer, or a named file is missing or empty.
    :raises PrismError: The package rejects the assembled settings.
    """
    from nutanix_prism_common import options_from_values

    address = required_env(environment, PrismCentralInput.ADDRESS)
    port = required_positive_integer(environment, PrismCentralInput.PORT)
    password = (
        required_file(environment, PrismCentralInput.PASSWORD_FILE)
        .read_text(encoding="utf-8")
        .rstrip("\r\n")
    )
    ca_bundle = (
        required_file(environment, PrismCentralInput.CA_FILE)
        if environment.get(PrismCentralInput.CA_FILE)
        else None
    )
    return options_from_values(
        address,
        port,
        username=required_env(environment, PrismCentralInput.USERNAME),
        password=password,
        ca_bundle=ca_bundle,
        timeout_seconds=timeout_seconds,
        max_attempts=max_attempts,
    )
