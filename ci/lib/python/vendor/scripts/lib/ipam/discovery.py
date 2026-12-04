"""Derive stable IPAM blocks from native reservations and configured network inputs.

NET-03 in docs/exec-plans/active/network-from-ci-variables.md owns the allocating
network and stable-slot behavior. Discovery performs no provider mutation.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import urllib.parse
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import replace
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from typing import TYPE_CHECKING, Final

from .configuration import dns_label, positive_integer, validate_pool_config
from .inventory import Snapshot, inspect_snapshot, read_snapshot, read_vlan_prefix
from .models import Block, Client, IpamError, PoolConfig
from .ownership import (
    PREFIXES,
    ROLES,
    address_slot,
    named_block_tag,
    range_tags,
    reference_id,
    slugs,
)
from .pool import REPAIRABLE

if TYPE_CHECKING:
    from ..network_presence import NetworkConfig

FIRST_SLOT: Final = 1
HOST_PREFIX_LENGTH: Final = 32


def _block_name(record: Mapping[str, object], manager: str) -> str | None:
    """Recognize existing managed block tags without imposing a new name format.

    :param record: Native range or address with complete ownership tags.
    :param manager: Existing pool owner.
    :returns: Original block name or None for a record outside managed blocks.
    :raises IpamError: Manager or block ownership is inconsistent.
    """
    tags = slugs(record)
    prefix = named_block_tag(manager, "")
    names = [tag[len(prefix) :] for tag in tags if tag.startswith(prefix)]
    if not names:
        return None
    if manager not in tags or len(names) != 1 or not dns_label(names[0]):
        raise IpamError("Discovered block ownership is incomplete or ambiguous")
    return names[0]


def _managed_ranges(
    snapshot: Snapshot, manager: str
) -> dict[str, Mapping[str, object]]:
    """Require exactly one reservation range for every observed managed block.

    :param snapshot: Complete native collections.
    :param manager: Existing pool owner.
    :returns: Original block names and their native range records.
    :raises IpamError: A block range is duplicated or an address has no range.
    """
    ranges = {}
    for record in snapshot.ranges:
        name = _block_name(record, manager)
        if name is None:
            continue
        if name in ranges:
            raise IpamError("Managed block has duplicate native ranges")
        ranges[name] = record
    for record in snapshot.addresses:
        name = _block_name(record, manager)
        if name is not None and name not in ranges:
            raise IpamError("Managed address has no original reservation range")
    return ranges


def _bounds(record: Mapping[str, object]) -> tuple[IPv4Address, IPv4Address]:
    """Validate the existing native reservation interval.

    :param record: Native managed range.
    :returns: Inclusive first and final IPv4 addresses.
    :raises IpamError: Native boundaries or reservation identity are malformed.
    """
    try:
        first = IPv4Interface(record["start_address"])
        last = IPv4Interface(record["end_address"])
        count = int(last.ip) - int(first.ip) + 1
        if (
            not positive_integer(record.get("id"))
            or first.network.prefixlen != HOST_PREFIX_LENGTH
            or last.network.prefixlen != HOST_PREFIX_LENGTH
            or count <= 0
            or count % len(ROLES)
        ):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise IpamError("Managed range bounds or identity are invalid") from None
    return first.ip, last.ip


def _enclosing_prefix(
    record: Mapping[str, object], prefixes: Mapping[int, Mapping[str, object]]
) -> Mapping[str, object]:
    """Require an unambiguous observed network for an original managed interval.

    :param record: Native managed range with its original VRF.
    :param prefixes: Complete candidate prefix records keyed by their native IDs.
    :returns: The original compatible prefix.
    :raises IpamError: Routing identity is absent or ambiguous.
    """
    first, last = _bounds(record)
    vrf = reference_id(record.get("vrf"))
    candidates = []
    for prefix in prefixes.values():
        try:
            if not positive_integer(prefix.get("id")):
                raise ValueError
            network = IPv4Network(prefix["prefix"], strict=True)
        except (ValueError, TypeError, KeyError):
            raise IpamError("Observed block prefix identity is invalid") from None
        if (
            reference_id(prefix.get("vrf")) == vrf
            and first in network
            and last in network
        ):
            candidates.append((network.prefixlen, prefix))
    longest = max((length for length, _ in candidates), default=None)
    matches = [prefix for length, prefix in candidates if length == longest]
    if len(matches) != 1:
        raise IpamError("Managed range does not identify one observed prefix")
    return matches[0]


def discovered_snapshot(
    config: NetworkConfig, client: Client, manager: str
) -> Snapshot:
    """Read native collections once and resolve each original block's prefix.

    :param config: Network values already parsed by the job entrypoint.
    :param client: Existing read-only NetBox provider boundary.
    :param manager: Existing pool owner.
    :returns: Complete snapshot without writing reservations or slot assignments.
    :raises IpamError: A native prefix read or ownership association is incomplete.
    """
    selected = read_vlan_prefix(client, config.vlan)
    prefixes = {selected["id"]: selected}
    snapshot = read_snapshot(PoolConfig(manager, ()), client)
    for name, record in _managed_ranges(snapshot, manager).items():
        if name == config.block_name:
            _enclosing_prefix(record, {selected["id"]: selected})
            continue
        first, _last = _bounds(record)
        vrf = reference_id(record.get("vrf"))
        query = urllib.parse.urlencode(
            {"contains": str(first), "vrf_id": str(vrf) if vrf is not None else "null"}
        )
        native = client.collection(PREFIXES + "?" + query)
        candidates = {prefix["id"]: prefix for prefix in native}
        if len(candidates) != len(native):
            raise IpamError("Native prefix query returned duplicate identities")
        prefix = _enclosing_prefix(record, candidates)
        prefixes[prefix["id"]] = prefix
    return replace(snapshot, prefixes=prefixes)


def _native_blocks(
    snapshot: Snapshot, manager: str, selected_name: str
) -> tuple[Block, ...]:
    """Reconstruct first slots from every original address before resizing anything.

    :param snapshot: Complete native collection and prefix observations.
    :param manager: Existing pool owner.
    :param selected_name: Only this block may resume its own interrupted preparation.
    :returns: Original blocks with allocation disabled and all slots preserved.
    :raises IpamError: Original identities or slot numbering cannot be verified.
    """
    addresses = defaultdict(list)
    for record in snapshot.addresses:
        name = _block_name(record, manager)
        if name is not None:
            addresses[name].append(record)
    blocks = []
    preparing = None
    ranges = _managed_ranges(snapshot, manager)
    # An interrupted first create can have a range before it has any slot tags.
    # Read the other blocks first so DEC-04 still gives that range its first slot.
    for name in sorted(ranges, key=lambda name: name == selected_name):
        record = ranges[name]
        first, last = _bounds(record)
        count = int(last) - int(first) + 1
        rows = addresses[name]
        slots = set()
        observed = set()
        for address in rows:
            parsed = IPv4Interface(address["address"])
            if (
                parsed.network.prefixlen != HOST_PREFIX_LENGTH
                or not first <= parsed.ip <= last
            ):
                raise IpamError("Managed address lies outside its original range")
            if parsed.ip in observed:
                raise IpamError("Managed block contains duplicate native addresses")
            observed.add(parsed.ip)
            offset = int(parsed.ip) - int(first)
            slots.add(address_slot(manager, address) - offset // len(ROLES))
        first_slot = (
            min(slots)
            if slots
            else max((block.last_slot for block in blocks), default=0) + FIRST_SLOT
        )
        if len(slots) > 1 or first_slot < FIRST_SLOT:
            raise IpamError("Managed block stable-slot numbering is inconsistent")
        prefix = _enclosing_prefix(record, snapshot.prefixes)
        block = Block(name, prefix["id"], first, count, first_slot, False)
        if name == selected_name and slugs(record) == range_tags(
            manager, block, ready=False
        ):
            preparing = name
        if len(rows) != count and name != preparing:
            raise IpamError("Managed block has an incomplete native address set")
        blocks.append(block)
    ordered = tuple(sorted(blocks, key=lambda block: block.first_slot))
    original = (
        validate_pool_config(manager, ordered) if ordered else PoolConfig(manager, ())
    )
    report = inspect_snapshot(original, snapshot).to_dict()
    if any(
        item.get("block") != preparing or item["code"] not in REPAIRABLE
        for item in report["issues"]
    ) or any(
        not block["ready"] and block["name"] != preparing for block in report["blocks"]
    ):
        raise IpamError("Discovered native pool integrity is incomplete")
    return ordered


def discovered_pool_config(
    config: NetworkConfig, snapshot: Snapshot, manager: str
) -> PoolConfig:
    """Use the configured allocating interval and preserve every original retired block.

    :param config: Selected CI network and requested VIP address count.
    :param snapshot: Complete original native observations.
    :param manager: Existing pool owner.
    :returns: Typed PoolConfig with only the selected block enabled.
    :raises IpamError: Configuration would move, overlap or truncate assigned identity.
    """
    selected = [
        prefix
        for prefix in snapshot.prefixes.values()
        if isinstance(prefix.get("vlan"), Mapping)
        and prefix["vlan"].get("vid") == config.vlan
    ]
    if len(selected) != 1:
        raise IpamError("Configured VLAN must identify exactly one observed prefix")
    prefix = selected[0]
    if not positive_integer(prefix.get("id")):
        raise IpamError("Configured prefix has no valid native identity")
    network = IPv4Network(prefix["prefix"], strict=True)
    if config.vip_first not in network or config.vip_last not in network:
        raise IpamError("Configured VIP interval lies outside the selected prefix")
    native = _native_blocks(snapshot, manager, config.block_name)
    current = next((block for block in native if block.name == config.block_name), None)
    first_slot = max((block.last_slot for block in native), default=0) + FIRST_SLOT
    if current is not None:
        if (
            current.start_address != config.vip_first
            or current.prefix_id != prefix["id"]
        ):
            raise IpamError(
                "Configured range differs from its original network identity"
            )
        first_slot = current.first_slot
        for row in snapshot.addresses:
            if _block_name(row, manager) == current.name:
                address = IPv4Interface(row["address"]).ip
                if address > config.vip_last and row.get("dns_name"):
                    raise IpamError(
                        "Configured range would drop an assigned original slot"
                    )
    target = Block(
        config.block_name,
        prefix["id"],
        config.vip_first,
        config.vip_count,
        first_slot,
        True,
    )
    retired = tuple(block for block in native if block.name != target.name)
    ordered = tuple(sorted((*retired, target), key=lambda block: block.first_slot))
    return validate_pool_config(manager, ordered)
