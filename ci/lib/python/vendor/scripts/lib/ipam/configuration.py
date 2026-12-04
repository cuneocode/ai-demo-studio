"""Load validated pool intervals from reviewed files or complete native observations.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import re
from collections.abc import Mapping
from ipaddress import IPv4Address
from pathlib import Path
from typing import TYPE_CHECKING, TypeGuard

from ..project_config import read_yaml, required_env
from .client import NetBoxClient
from .models import Block, Client, IpamError, PoolConfig
from .netbox_auth import NetBoxAuth

if TYPE_CHECKING:
    from ..network_presence import NetworkConfig
    from .inventory import Snapshot

BLOCK_FIELDS = frozenset(
    ("name", "prefixId", "startAddress", "addressCount", "firstSlot", "enabled")
)
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def dns_label(value: object) -> bool:
    """Return whether an input is one lowercase DNS-safe label."""
    return isinstance(value, str) and DNS_LABEL.fullmatch(value) is not None


def positive_integer(value: object) -> TypeGuard[int]:
    """Reject booleans and coercion while accepting positive integer fields."""
    return type(value) is int and value > 0


def _block(value: object) -> Block:
    """Validate one exact block document without consulting the provider."""
    if not isinstance(value, dict) or value.keys() != BLOCK_FIELDS:
        raise IpamError("Block fields must match the reviewed configuration")
    if (
        not dns_label(value["name"])
        or not all(
            positive_integer(value[key])
            for key in ("prefixId", "addressCount", "firstSlot")
        )
        or value["addressCount"] % 2
        or type(value["enabled"]) is not bool
        or not isinstance(value["startAddress"], str)
    ):
        raise IpamError("Block identity, capacity, or enabled state is invalid")
    try:
        start = IPv4Address(value["startAddress"])
        IPv4Address(int(start) + value["addressCount"] - 1)
    except ValueError:
        raise IpamError("Block requires a valid IPv4 interval") from None
    return Block(
        value["name"],
        value["prefixId"],
        start,
        value["addressCount"],
        value["firstSlot"],
        value["enabled"],
    )


def load_config(path: Path) -> PoolConfig:
    """Load exact typed fields and reject address or slot overlap.

    :param path: Reviewed block inventory, read through the shared YAML boundary.
    :returns: Immutable configuration preserving inventory order.
    :raises IpamError: Configuration cannot be read or violates its invariants.
    """
    try:
        value = read_yaml(path)
    except (OSError, ValueError, ImportError):
        raise IpamError("IPAM inventory cannot be read") from None
    if (
        not isinstance(value, dict)
        or value.keys() != {"version", "manager", "blocks"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or not dns_label(value["manager"])
        or not isinstance(value["blocks"], list)
        or not value["blocks"]
    ):
        raise IpamError("IPAM inventory requires version, manager, and ordered blocks")
    blocks = tuple(_block(item) for item in value["blocks"])
    return validate_pool_config(value["manager"], blocks)


def validate_pool_config(manager: str, blocks: tuple[Block, ...]) -> PoolConfig:
    """Reuse the original inventory invariants for every configuration source.

    :param manager: Validated project pool owner.
    :param blocks: Typed blocks derived from a file or complete native state.
    :returns: Immutable configuration with unique names, addresses and slots.
    :raises IpamError: The existing configuration invariants do not hold.
    """
    from .ownership import named_block_tag

    if not dns_label(manager) or not blocks:
        raise IpamError("IPAM configuration requires a manager and ordered blocks")
    for index, block in enumerate(blocks):
        # NetBox tag slugs permit at most one hundred characters.
        if len(named_block_tag(manager, block.name)) > 100:
            raise IpamError("Manager and block names exceed the NetBox tag boundary")
        for previous in blocks[:index]:
            if (
                previous.name == block.name
                or max(previous.start_address, block.start_address)
                <= min(previous.end_address, block.end_address)
                or max(previous.first_slot, block.first_slot)
                <= min(previous.last_slot, block.last_slot)
            ):
                raise IpamError(
                    "Block names, address intervals, and slots must be unique"
                )
    return PoolConfig(manager, blocks)


def pool_config_from_environment(
    config: "NetworkConfig", snapshot: "Snapshot", manager: str
) -> PoolConfig:
    """Derive the allocating block and every retired block from native identity.

    :param config: Network values already read once from CI by the job entrypoint.
    :param snapshot: Complete observed prefix, range, address and tag collections.
    :param manager: Existing project pool owner.
    :returns: Stable configuration with only the selected VLAN block enabled.
    :raises IpamError: Identity, stable slots or ownership cannot be reconstructed.
    """
    from .discovery import discovered_pool_config

    return discovered_pool_config(config, snapshot, manager)


def read_discovered_snapshot(
    config: "NetworkConfig", client: Client, manager: str
) -> "Snapshot":
    """Read the complete native inputs needed by the environment loader.

    :param config: Network values already read once from CI.
    :param client: Existing NetBox provider boundary, used only for reads.
    :param manager: Existing project pool owner.
    :returns: One immutable complete snapshot with current and retired prefixes.
    :raises IpamError: A query is incomplete or a prefix identity is ambiguous.
    """
    from .discovery import discovered_snapshot

    return discovered_snapshot(config, client, manager)


def client_from_environment(environment: Mapping[str, str]) -> NetBoxClient:
    """Bind the deployment's existing NetBox URL and token-file configuration."""
    return NetBoxClient(
        required_env(environment, "NETBOX_API_URL"),
        NetBoxAuth.from_file(Path(required_env(environment, "NETBOX_API_TOKEN_FILE"))),
    )
