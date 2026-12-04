"""Resolve canonical cluster identity and stable configured VIP pairs.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from collections.abc import Mapping
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network

from .configuration import dns_label
from .inventory import Snapshot, prefix_scope
from .models import IpamError, PoolConfig
from .ownership import valid_fqdn


@dataclass(frozen=True, slots=True)
class PairRequest:
    """Retain validated allocation identity without secret-bearing caller input."""

    cluster: str
    network: IPv4Network | None
    api: IPv4Address | None
    ingress: IPv4Address | None


@dataclass(frozen=True, slots=True)
class Seed:
    """Identify one configured stable slot and its complete cluster owner."""

    block: str
    slot: int
    cluster: str


def parse_request(
    document: Mapping[str, object], *, explicit: bool = False
) -> PairRequest:
    """Validate supplied values while requiring complete explicit pool seeds."""
    if not isinstance(document, Mapping):
        raise IpamError("VIP allocation requires a caller input document")
    cluster = document.get("cluster")
    if not isinstance(cluster, Mapping) or not dns_label(cluster.get("name")):
        raise IpamError("VIP mapping requires an explicit valid cluster name")
    domain = cluster.get("baseDomain")
    fqdn = cluster["name"] + "." + domain if isinstance(domain, str) else ""
    if not valid_fqdn(fqdn):
        raise IpamError("VIP mapping requires a canonical full cluster name")
    present = tuple(key in document for key in ("API_VIP", "INGRESS_VIP"))
    if any(present) != all(present) or (explicit and not all(present)):
        raise IpamError("VIP mapping requires both supplied endpoints or neither")
    try:
        network = None
        if "MACHINE_NETWORK_CIDR" in document or explicit:
            network_value = document.get("MACHINE_NETWORK_CIDR")
            if not isinstance(network_value, str):
                raise TypeError
            network = IPv4Network(network_value, strict=True)
            if str(network) != network_value:
                raise ValueError
        endpoints = []
        for key in ("API_VIP", "INGRESS_VIP"):
            if not all(present):
                endpoints.append(None)
                continue
            value = document[key]
            if not isinstance(value, str):
                raise TypeError
            endpoints.append(IPv4Address(value))
    except (TypeError, ValueError):
        raise IpamError(
            "VIP mapping requires a canonical IPv4 network and endpoints"
        ) from None
    return PairRequest(fqdn, network, endpoints[0], endpoints[1])


def explicit_pair(config: PoolConfig, request: PairRequest, snapshot: Snapshot) -> Seed:
    """Require supplied endpoints to identify one configured API/ingress pair."""
    if request.api is None or request.ingress is None:
        raise IpamError("Explicit mapping requires both VIP addresses")
    for block in config.blocks:
        if block.start_address <= request.api <= block.end_address:
            offset = int(request.api) - int(block.start_address)
            network = prefix_scope(block, snapshot)[0]
            if (
                offset % 2
                or request.ingress != request.api + 1
                or request.ingress > block.end_address
                or (request.network is not None and request.network != network)
            ):
                raise IpamError(
                    "VIPs must match one configured pair and machine network"
                )
            return Seed(block.name, block.first_slot + offset // 2, request.cluster)
    raise IpamError("VIPs are outside the configured pool")


def pair_from_report(
    report: Mapping[str, object], block_name: str, slot: int
) -> Mapping[str, object]:
    """Find a known stable pair without adopting missing or invented inventory."""
    for block in report["blocks"]:
        if block["name"] == block_name:
            for pair in block["pairs"]:
                if pair["slot"] == slot:
                    return pair
    raise IpamError("Stable pair is absent from the configured inventory")


def tag_ids(snapshot: Snapshot) -> dict[str, int]:
    """Use independently observed native tag identities in mutation payloads."""
    return {tag["slug"]: tag["id"] for tag in snapshot.tags}
