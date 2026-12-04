"""Inspect complete native snapshots without treating missing IPs as capacity.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Interface, IPv4Network, ip_interface
from typing import Final, TypedDict

from ..provider_timing import ACTIVE_PHASE
from .configuration import positive_integer
from .models import (
    NETBOX_RESERVED_STATUS,
    Block,
    Client,
    InventoryReport,
    IpamError,
    PairState,
    PoolConfig,
)
from .ownership import (
    ADDRESSES,
    PREFIXES,
    RANGES,
    ROLES,
    TAGS,
    address_tags,
    block_tag,
    description,
    range_tags,
    record_cluster,
    reference_id,
    slugs,
)

ACTIVE_STATUS: Final = "active"
MISSING_RANGE: Final = "missing_range"
RANGE_GROWTH: Final = "range_growth"
FOREIGN_CLAIM: Final = "foreign_claim"
UNCONFIGURED_CLAIM: Final = "unconfigured_claim"
PREFIX_SELECTION_LIMIT: Final = 2
SNAPSHOT_COLLECTIONS: Final = (RANGES, ADDRESSES, TAGS)


class PrefixSelectionError(IpamError):
    """Preserve a safe observed prefix count when a VLAN selection is ambiguous."""

    def __init__(self, observed_count: int | None = None) -> None:
        """Describe an incomplete or ambiguous selection without provider text.

        :param observed_count: Native valid count, or None when the read is malformed.
        """
        super().__init__("NetBox VLAN must identify exactly one complete IPv4 prefix")
        self.observed_count = observed_count


def read_vlan_prefix(client: Client, vlan: int) -> Mapping[str, object]:
    """Select one complete live IPv4 prefix using the configured VLAN.

    :param client: Existing NetBox client, used only for a bounded GET.
    :param vlan: Configured VLAN id.
    :returns: The unique native prefix with its validated IPv4 network.
    :raises PrefixSelectionError: The result is missing, ambiguous or incomplete.
    """
    response = client.request(
        "GET", f"{PREFIXES}?vlan_vid={vlan}&limit={PREFIX_SELECTION_LIMIT}"
    ).data
    if not isinstance(response, Mapping):
        raise PrefixSelectionError
    count, rows = response.get("count"), response.get("results")
    observed_count = count if type(count) is int and count >= 0 else None
    if observed_count != 1 or not isinstance(rows, list) or len(rows) != 1:
        raise PrefixSelectionError(observed_count)
    prefix = rows[0]
    try:
        if (
            not isinstance(prefix, Mapping)
            or not positive_integer(prefix.get("id"))
            or not isinstance(prefix.get("vlan"), Mapping)
            or type(prefix["vlan"].get("vid")) is not int
            or prefix["vlan"]["vid"] != vlan
        ):
            raise ValueError
        IPv4Network(prefix["prefix"], strict=True)
    except (ValueError, TypeError, KeyError):
        raise PrefixSelectionError(observed_count) from None
    return prefix


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Keep one complete observation detached from provider mutation responses."""

    prefixes: Mapping[int, Mapping[str, object]]
    ranges: tuple[Mapping[str, object], ...]
    addresses: tuple[Mapping[str, object], ...]
    tags: tuple[Mapping[str, object], ...]


@dataclass(frozen=True, slots=True)
class NetworkIdentity:
    """Identify one configured native network independently of its free capacity."""

    prefix_id: int
    network: IPv4Network
    vlan_id: int | None
    vrf_id: int | None
    scope_type: str | None
    scope_id: int | None


def read_snapshot(config: PoolConfig, client: Client) -> Snapshot:
    """Read existing scope and complete collections, failing on partial access."""
    prefixes = {}
    for block in config.blocks:
        if block.prefix_id not in prefixes:
            value = client.request("GET", f"{PREFIXES}{block.prefix_id}/").data
            if not isinstance(value, Mapping) or value.get("id") != block.prefix_id:
                raise IpamError("NetBox prefix identity does not match configuration")
            prefixes[block.prefix_id] = value
    if ACTIVE_PHASE.get() is None:
        return Snapshot(
            prefixes, *(client.collection(path) for path in SNAPSHOT_COLLECTIONS)
        )
    # These collections are independent. Every request still gets the same phase deadline.
    with ThreadPoolExecutor(max_workers=len(SNAPSHOT_COLLECTIONS)) as readers:
        pending = [
            readers.submit(copy_context().run, client.collection, path)
            for path in SNAPSHOT_COLLECTIONS
        ]
        return Snapshot(prefixes, *(read.result() for read in pending))


class InventoryIssue(TypedDict):
    """Describe one inventory finding, optionally scoped to a block and slot."""

    code: str
    message: str
    block: str
    slot: int | None


def issue(
    code: str, message: str, block: str = "", slot: int | None = None
) -> InventoryIssue:
    """Create sanitized machine-readable findings without provider error bodies."""
    return {"code": code, "message": message, "block": block, "slot": slot}


def prefix_identity(block: Block, snapshot: Snapshot) -> NetworkIdentity:
    """Validate a block's interval and preserve its existing native network identity."""
    prefix = snapshot.prefixes[block.prefix_id]
    try:
        network = IPv4Network(prefix.get("prefix"), strict=True)
        if (
            block.start_address not in network
            or block.end_address not in network
            or block.start_address == network.network_address
            or block.end_address == network.broadcast_address
        ):
            raise ValueError
        vrf = reference_id(prefix.get("vrf"))
        vlan = reference_id(prefix.get("vlan"))
        scope_type, scope_id = prefix.get("scope_type"), prefix.get("scope_id")
        scope: tuple[str | None, int | None]
        if scope_type is None and scope_id is None:
            scope = (None, None)
        elif (
            isinstance(scope_type, str)
            and isinstance(scope_id, int)
            and positive_integer(scope_id)
        ):
            scope = (scope_type, scope_id)
        else:
            raise ValueError
    except (ValueError, TypeError, IpamError):
        raise IpamError(
            "Block interval or existing prefix scope is incompatible"
        ) from None
    return NetworkIdentity(block.prefix_id, network, vlan, vrf, *scope)


def prefix_scope(block: Block, snapshot: Snapshot) -> tuple[IPv4Network, int | None]:
    """Preserve the existing network/routing interface through shared validation."""
    identity = prefix_identity(block, snapshot)
    return identity.network, identity.vrf_id


def _status(record: Mapping[str, object]) -> object:
    """Read native choice data without accepting a malformed status object."""
    status = record.get("status")
    return status.get("value") if isinstance(status, Mapping) else None


def specific_range_claim(
    manager: str,
    first: IPv4Address,
    last: IPv4Address,
    record: Mapping[str, object],
) -> bool:
    """Identify a conflicting range while preserving broad active containers.

    :param manager: Canonical pool owner.
    :param first: First address of the desired interval.
    :param last: Last address of the desired interval.
    :param record: Valid native IPv4 range outside the selected managed range.
    :returns: Whether another specific range claims the desired interval.
    """
    start = IPv4Interface(record.get("start_address")).ip
    end = IPv4Interface(record.get("end_address")).ip
    return max(start, first) <= min(end, last) and (
        manager in slugs(record)
        or _status(record) != ACTIVE_STATUS
        or not (start < first and end > last)
    )


def _range(
    config: PoolConfig,
    block: Block,
    snapshot: Snapshot,
    vrf: int | None,
) -> tuple[Mapping[str, object] | None, list[InventoryIssue], bool]:
    """Reject changed managed boundaries and overlapping specific range claims."""
    found = []
    issues = []
    expected_description = config.manager + "-reserved-" + block.name
    for record in snapshot.ranges:
        try:
            if ip_interface(record.get("start_address")).version == 6:
                continue
            tags = slugs(record)
            claimed = specific_range_claim(
                config.manager, block.start_address, block.end_address, record
            )
        except (ValueError, TypeError, IpamError):
            issues.append(
                issue(
                    "range_drift",
                    "Range inventory contains invalid metadata",
                    block.name,
                )
            )
            continue
        selected = (
            block_tag(config.manager, block) in tags
            or record.get("description") == expected_description
        )
        if selected:
            found.append(record)
        elif claimed:
            issues.append(
                issue(
                    "range_conflict",
                    "Another range claims this block interval",
                    block.name,
                )
            )
    if not found:
        issues.append(
            issue(MISSING_RANGE, "Managed reservation range is absent", block.name)
        )
        return None, issues, False
    if len(found) != 1:
        issues.append(
            issue("range_drift", "Managed range identity is duplicated", block.name)
        )
        return None, issues, False
    record = found[0]
    try:
        tags = slugs(record)
        ready = tags == range_tags(config.manager, block, ready=True)
        end = IPv4Interface(record["end_address"])
        native_count = int(end.ip) - int(block.start_address) + 1
        growth = (
            block.enabled
            and 0 < native_count < block.address_count
            and native_count % 2 == 0
        )
        valid = (
            positive_integer(record.get("id"))
            and record.get("start_address") == str(block.start_address) + "/32"
            and end.network.prefixlen == 32
            and (end.ip == block.end_address or growth)
            and reference_id(record.get("vrf")) == vrf
            and record.get("description") == expected_description
            and _status(record) == NETBOX_RESERVED_STATUS
            and (ready or tags == range_tags(config.manager, block, ready=False))
        )
    except (IpamError, KeyError, TypeError, ValueError):
        valid, ready = False, False
    if not valid:
        issues.append(
            issue(
                "range_drift",
                "Managed range metadata or immutable boundaries changed",
                block.name,
            )
        )
    elif growth:
        issues.append(issue(RANGE_GROWTH, "Managed range needs extension", block.name))
        ready = False
    elif not ready:
        issues.append(
            issue(
                "pool_preparing",
                "Block read-back has not published readiness",
                block.name,
            )
        )
    return record, issues, ready and valid


def _pair(
    config: PoolConfig,
    block: Block,
    offset: int,
    records: Mapping[str, list[Mapping[str, object]]],
    vrf: int | None,
) -> dict[str, object]:
    """Validate both roles, full ownership, physical uniqueness, and reservation state."""
    slot = block.first_slot + offset // 2
    result: dict[str, object] = {
        "slot": slot,
        "state": PairState.INCONSISTENT.value,
        "clusterFqdn": "",
    }
    issues = []
    owners = []
    for role_offset, role in enumerate(ROLES):
        address = str(block.start_address + offset + role_offset)
        matches = records.get(address, [])
        endpoint = {
            "objectId": None,
            "address": address + "/32",
            "description": description(config.manager, slot, role),
        }
        result[role] = endpoint
        if len(matches) != 1:
            code = "missing_address" if not matches else FOREIGN_CLAIM
            issues.append(
                issue(
                    code,
                    "VIP record is absent or physically duplicated",
                    block.name,
                    slot,
                )
            )
            continue
        record = matches[0]
        endpoint.update(
            objectId=record.get("id"),
            address=record.get("address"),
            description=record.get("description"),
        )
        try:
            cluster = record_cluster(record, role)
            owners.append(cluster)
            valid = (
                positive_integer(record.get("id"))
                and record.get("address") == address + "/32"
                and _status(record) == NETBOX_RESERVED_STATUS
                and record.get("role") is None
                and record.get("assigned_object_type") is None
                and record.get("assigned_object_id") is None
                and reference_id(record.get("vrf")) == vrf
                and record.get("description")
                == description(config.manager, slot, role, cluster)
                and slugs(record)
                == address_tags(config.manager, block, slot, role, cluster)
            )
        except IpamError:
            valid = False
        if not valid:
            issues.append(
                issue(
                    "metadata_drift",
                    "VIP owner, role, scope, or reservation metadata differs",
                    block.name,
                    slot,
                )
            )
    if len(set(owners)) > 1 or (any(owners) and len(owners) != 2):
        issues.append(
            issue(
                "partial_mapping",
                "Pair does not have one complete cluster owner",
                block.name,
                slot,
            )
        )
    if not issues:
        result["clusterFqdn"] = owners[0]
        result["state"] = (
            PairState.ASSIGNED.value if owners[0] else PairState.UNASSIGNED.value
        )
    result["issues"] = issues
    return result


def inspect_snapshot(config: PoolConfig, snapshot: Snapshot) -> InventoryReport:
    """Interpret a complete read without changing any provider record."""
    records: dict[str, list[Mapping[str, object]]] = {}
    global_issues = []
    for record in snapshot.addresses:
        try:
            interface = ip_interface(record.get("address"))
            if interface.version == 6:
                continue
        except (ValueError, TypeError):
            raise IpamError(
                "NetBox address inventory contains an invalid address"
            ) from None
        address = interface.ip
        records.setdefault(str(address), []).append(record)
        try:
            tags = slugs(record)
        except IpamError:
            tags = frozenset()
        if config.manager in tags and not any(
            block.start_address <= address <= block.end_address
            for block in config.blocks
        ):
            if (
                tags == {config.manager}
                and interface.network.prefixlen < interface.max_prefixlen
                and _status(record) == ACTIVE_STATUS
                and record.get("dns_name") == ""
            ):
                continue
            global_issues.append(
                issue(
                    UNCONFIGURED_CLAIM,
                    "Managed VIP exists outside configured immutable blocks",
                )
            )
    tags_by_slug = {}
    for tag in snapshot.tags:
        slug = tag.get("slug")
        if not isinstance(slug, str) or not positive_integer(tag.get("id")):
            raise IpamError("NetBox tag inventory contains an invalid identity")
        if slug in tags_by_slug:
            raise IpamError("NetBox tag inventory contains duplicate slugs")
        tags_by_slug[slug] = tag
    blocks = []
    cluster_pairs: dict[str, list[dict[str, object]]] = {}
    for block in config.blocks:
        prefix = snapshot.prefixes[block.prefix_id]
        issues = []
        try:
            network, vrf = prefix_scope(block, snapshot)
        except IpamError:
            network, vrf = None, None
            issues.append(
                issue(
                    "prefix_drift",
                    "Block interval or prefix scope is incompatible",
                    block.name,
                )
            )
        selected, range_issues, range_ready = _range(config, block, snapshot, vrf)
        issues.extend(range_issues)
        pairs = [
            _pair(config, block, offset, records, vrf)
            for offset in range(0, block.address_count, 2)
        ]
        for pair in pairs:
            issues.extend(pair["issues"])
            if pair["clusterFqdn"]:
                cluster_pairs.setdefault(pair["clusterFqdn"], []).append(pair)
        required_slugs = set()
        for record in (*snapshot.addresses, *((selected,) if selected else ())):
            try:
                selected_tags = slugs(record)
                if block_tag(config.manager, block) in selected_tags:
                    required_slugs.update(selected_tags)
            except IpamError:
                continue
        if any(
            slug not in tags_by_slug or tags_by_slug[slug].get("name") != slug
            for slug in required_slugs
        ):
            issues.append(
                issue(
                    "tag_drift",
                    "Managed tag definitions are missing or changed",
                    block.name,
                )
            )
        vlan = prefix.get("vlan")
        blocks.append(
            {
                "name": block.name,
                "rangeId": selected.get("id") if selected else None,
                "prefix": {
                    "id": block.prefix_id,
                    "prefix": str(network) if network else None,
                    "vrfId": vrf,
                },
                "vlan": {key: vlan.get(key) for key in ("id", "vid", "name")}
                if isinstance(vlan, Mapping)
                else None,
                "startAddress": str(block.start_address),
                "endAddress": str(block.end_address),
                "enabled": block.enabled,
                "ready": range_ready and not issues,
                "totalReservedAddresses": sum(
                    len(records.get(str(block.start_address + index), ())) == 1
                    and _status(records[str(block.start_address + index)][0])
                    == NETBOX_RESERVED_STATUS
                    for index in range(block.address_count)
                ),
                "pairs": pairs,
                "issues": issues,
            }
        )
    for pairs in cluster_pairs.values():
        if len(pairs) > 1:
            for pair in pairs:
                pair["state"] = PairState.INCONSISTENT.value
                finding = issue(
                    "duplicate_ownership",
                    "Full cluster owner appears in multiple pairs",
                    slot=pair["slot"],
                )
                pair["issues"].append(finding)
                for block in blocks:
                    if pair in block["pairs"]:
                        block["issues"].append(finding)
                        block["ready"] = False
    for block in blocks:
        block["assignedPairs"] = sum(
            pair["state"] == PairState.ASSIGNED.value for pair in block["pairs"]
        )
        block["unassignedPairs"] = sum(
            pair["state"] == PairState.UNASSIGNED.value for pair in block["pairs"]
        )
        block["inconsistentPairs"] = sum(
            pair["state"] == PairState.INCONSISTENT.value for pair in block["pairs"]
        )
        if global_issues:
            block["ready"] = False
    return InventoryReport(
        {
            "version": 1,
            "manager": config.manager,
            "blocks": blocks,
            "issues": [
                *global_issues,
                *(finding for block in blocks for finding in block["issues"]),
            ],
        }
    )


def inventory(config: PoolConfig, client: Client) -> InventoryReport:
    """Read live block capacity and mappings through GET operations only."""
    return inspect_snapshot(config, read_snapshot(config, client))
