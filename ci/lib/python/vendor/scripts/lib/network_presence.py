"""Read configured Prism, NetBox and DHCP network facts before deployment.

The accepted NET-02 plan in docs/exec-plans/active/network-from-ci-variables.md
owns the facts and the capacity reporting behavior. All provider calls are reads.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from ipaddress import IPv4Address, IPv4Interface, IPv4Network, ip_interface
from pathlib import Path
from typing import TYPE_CHECKING, Final
from uuid import UUID

from scripts.lib.dhcp.dhcp_access import (
    DHCP_CONFIG_FILE,
    DhcpAccess,
    _interface_addresses,
    access_from_environment,
    path_from_environment,
    run_ssh,
    vlan_from_environment,
)
from scripts.lib.dhcp.dhcp_config import DhcpPool, DhcpPoolSet, reader_for, select_pool
from scripts.lib.dhcp.dhcp_remote import CleanupStatus, DhcpRemoteError, with_identity
from scripts.lib.smoke.smoke_contract import COMMIT_REF_PROTECTED, NETWORK_PRESENT_JOB
from scripts.lib.toolbox.toolbox_process import run_command

from .diagnostics import warning_count
from .ipam.inventory import (
    PrefixSelectionError,
    Snapshot,
    read_snapshot,
    read_vlan_prefix,
    specific_range_claim,
)
from .ipam.models import Client, PairState, PoolConfig
from .ipam.ownership import named_block_tag, slugs, state_tag
from .project_config import (
    PRISM_SUBNET_VARIABLE,
    ci_key,
    project_name,
    required_env,
    required_positive_integer,
)

if TYPE_CHECKING:
    from nutanix_prism_common import PrismClient

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA_FILE: Final = "spec.schema"
PRISM_ELEMENT_VARIABLE: Final = "PRISM_ELEMENT_UUID"
HOST_PAGE_LIMIT: Final = 100
DHCP_OUTPUT_SEPARATOR: Final = "__K8S_DEPLOYER_NETWORK_ADDRESSES__"
DHCP_KEY_PREFIX: Final = "network-present-"
DHCP_TEMPORARY_RESOURCE: Final = "temporary-dhcp-key-copy"
READ_FAILURES: Final = (
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    subprocess.SubprocessError,
)


class NetworkVariable(StrEnum):
    """Name the NET-02 project variable suffixes owned by the network loader."""

    VIP_FIRST_ADDRESS = "VIP_FIRST_ADDRESS"
    VIP_ADDRESS_COUNT = "VIP_ADDRESS_COUNT"
    INSTALL_LEASE_HEADROOM = "INSTALL_LEASE_HEADROOM"


class Fact(StrEnum):
    """Identify each independently reported NET-02 network requirement."""

    PRISM_SUBNET_VLAN = "PRISM_SUBNET_VLAN"
    PRISM_SUBNET_CLUSTER = "PRISM_SUBNET_CLUSTER"
    PRISM_SWITCH_HOSTS = "PRISM_SWITCH_HOSTS"
    NETBOX_PREFIX = "NETBOX_PREFIX"
    VIP_RANGE = "VIP_RANGE"
    DHCP_POOL = "DHCP_POOL"
    DHCP_INTERFACE = "DHCP_INTERFACE"
    RETIRED_BLOCKS_EMPTY = "RETIRED_BLOCKS_EMPTY"
    CAPACITY = "CAPACITY"


class NetworkCleanupError(DhcpRemoteError):
    """Report an unverified temporary-key cleanup separately from a failed read."""


@dataclass(frozen=True, slots=True)
class NetworkConfig:
    """Hold the configured network without retaining credential material."""

    vlan: int
    subnet_uuid: str
    element_uuid: str
    dhcp_config_file: str
    vip_first: IPv4Address
    vip_count: int
    install_headroom: int

    @property
    def vip_last(self) -> IPv4Address:
        """Return the inclusive end of the configured VIP interval."""
        return self.vip_first + self.vip_count - 1

    @property
    def block_name(self) -> str:
        """Use the block name format selected by NET-02 decision DEC-04."""
        return f"vlan{self.vlan}-vips-01"


@dataclass(frozen=True, slots=True)
class FactResult:
    """Keep one expected and observed fact with its accepted blocking behavior."""

    fact: Fact
    expected: str
    observed: str
    holds: bool
    blocking: bool


def network_config_from_environment(
    environment: Mapping[str, str], project: str
) -> NetworkConfig:
    """Read each declared network variable once and validate its representation.

    :param environment: Actual native job inputs.
    :param project: Canonical project identity from the tracked binding.
    :returns: Immutable NET-02 network configuration.
    :raises ValueError: A required value is absent, malformed or out of bounds.
    """
    first = IPv4Address(
        required_env(environment, ci_key(project, NetworkVariable.VIP_FIRST_ADDRESS))
    )
    count = required_positive_integer(
        environment, ci_key(project, NetworkVariable.VIP_ADDRESS_COUNT)
    )
    if count % 2:
        raise ValueError("configured VIP address count must be even")
    config = NetworkConfig(
        vlan=vlan_from_environment(environment, project),
        subnet_uuid=str(UUID(required_env(environment, PRISM_SUBNET_VARIABLE))),
        element_uuid=str(UUID(required_env(environment, PRISM_ELEMENT_VARIABLE))),
        dhcp_config_file=path_from_environment(environment, project, DHCP_CONFIG_FILE),
        vip_first=first,
        vip_count=count,
        install_headroom=required_positive_integer(
            environment, ci_key(project, NetworkVariable.INSTALL_LEASE_HEADROOM)
        ),
    )
    if config.vip_last < config.vip_first:
        raise ValueError("configured VIP interval is invalid")
    return config


def capacity_holds(pairs: int, default_nodes: int, headroom: int, leases: int) -> bool:
    """Evaluate DEC-05 without creating or changing address capacity.

    :param pairs: Number of VIP pairs in the configured range.
    :param default_nodes: Default control-plane and compute node total.
    :param headroom: Operator-selected lease allowance for bootstrap nodes.
    :param leases: Number of addresses in the DHCP lease interval.
    :returns: Whether default_nodes * pairs + headroom fits the DHCP interval.
    """
    values = (pairs, default_nodes, headroom, leases)
    if any(type(value) is not int or value < 0 for value in values):
        raise ValueError("capacity inputs must be nonnegative integers")
    return default_nodes * pairs + headroom <= leases


def _fact(fact: Fact, expected: object, observed: object, holds: bool) -> FactResult:
    """Encode bounded provider facts without serializing provider exceptions.

    :param fact: Accepted fact identity.
    :param expected: Credential-free desired value.
    :param observed: Credential-free native value or failure classification.
    :param holds: Whether the complete observed value satisfies the requirement.
    :returns: Immutable fact, with capacity as the only nonblocking entry.
    """
    return FactResult(
        fact,
        json.dumps(expected, sort_keys=True),
        json.dumps(observed, sort_keys=True),
        holds,
        fact is not Fact.CAPACITY,
    )


def _prism_facts(config: NetworkConfig, prism: PrismClient) -> tuple[FactResult, ...]:
    """Collect one subnet, one switch and one bounded Element-host page.

    :param config: Validated network identity.
    :param prism: Existing authenticated shared Prism client.
    :returns: Three independently reported topology facts.
    """
    subnet = None
    subnet_error = ""
    try:
        subnet = prism.get_subnet(config.subnet_uuid)
    except READ_FAILURES as error:
        subnet_error = type(error).__name__
    vlan = subnet.vlan_id if subnet else subnet_error
    cluster = subnet.cluster_uuid if subnet else subnet_error
    hosts: tuple[str, ...] = ()
    switch_hosts: tuple[str, ...] = ()
    switch_error = ""
    deployment_error = None
    complete = False
    try:
        page = prism.list_hosts_page(config.element_uuid, page=0, limit=HOST_PAGE_LIMIT)
        hosts = tuple(sorted(host.ext_id for host in page.items))
        complete = (
            bool(hosts)
            and len(hosts) == page.total_available_results
            and len(hosts) == len(set(hosts))
        )
    except READ_FAILURES as error:
        switch_error = type(error).__name__
    try:
        if subnet is None or subnet.virtual_switch_uuid is None:
            raise ValueError("subnet did not identify a virtual switch")
        switch = prism.get_virtual_switch(subnet.virtual_switch_uuid)
        deployment_error = switch.has_deployment_error
        clusters = [
            item
            for item in switch.clusters
            if item.cluster_ext_id == config.element_uuid
        ]
        if len(clusters) == 1:
            switch_hosts = tuple(sorted(host.host_ext_id for host in clusters[0].hosts))
    except READ_FAILURES as error:
        switch_error = type(error).__name__
    return (
        _fact(Fact.PRISM_SUBNET_VLAN, config.vlan, vlan, vlan == config.vlan),
        _fact(
            Fact.PRISM_SUBNET_CLUSTER,
            config.element_uuid,
            cluster,
            cluster == config.element_uuid,
        ),
        _fact(
            Fact.PRISM_SWITCH_HOSTS,
            hosts,
            {
                "hosts": switch_hosts,
                "completeElementPage": complete,
                "deploymentError": deployment_error,
                "readError": switch_error,
            },
            complete and not switch_error and hosts == switch_hosts,
        ),
    )


def _vip_range_holds(
    config: NetworkConfig, network: IPv4Network | None, snapshot: Snapshot, manager: str
) -> tuple[bool, dict[str, object]]:
    """Check managed range identity and foreign claims through shared ownership tags.

    :param config: Configured allocating range.
    :param network: Independently selected VLAN prefix, or None when unresolved.
    :param snapshot: Complete existing IPAM snapshot.
    :param manager: Canonical project pool owner.
    :returns: Whether the configured interval is compatible, and safe counts.
    """
    tag = named_block_tag(manager, config.block_name)
    existing = [row for row in snapshot.ranges if tag in slugs(row)]
    starts = [str(ip_interface(row["start_address"]).ip) for row in existing]
    foreign = 0
    assigned_outside = 0
    for row in snapshot.addresses:
        address = ip_interface(row["address"])
        if address.version != 4:
            continue
        tags = slugs(row)
        inside = config.vip_first <= address.ip <= config.vip_last
        if inside and (manager not in tags or tag not in tags):
            foreign += 1
        if (
            tag in tags
            and not inside
            and state_tag(manager, PairState.ASSIGNED) in tags
        ):
            assigned_outside += 1
    for row in snapshot.ranges:
        first = ip_interface(row["start_address"])
        last = ip_interface(row["end_address"])
        if (
            first.version == 4
            and last.version == 4
            and tag not in slugs(row)
            and specific_range_claim(manager, config.vip_first, config.vip_last, row)
        ):
            foreign += 1
    in_prefix = (
        network is not None
        and config.vip_first in network
        and config.vip_last in network
        and config.vip_first != network.network_address
        and config.vip_last != network.broadcast_address
    )
    compatible = len(existing) <= 1 and all(
        start == str(config.vip_first) for start in starts
    )
    return bool(in_prefix and compatible and not foreign and not assigned_outside), {
        "managedRangeStarts": starts,
        "foreignClaims": foreign,
        "assignedOutsideConfiguredRange": assigned_outside,
        "insidePrefix": in_prefix,
    }


def _netbox_facts(
    config: NetworkConfig, netbox: Client, manager: str
) -> tuple[tuple[FactResult, ...], IPv4Network | None]:
    """Read the unique VLAN prefix and the existing complete IPAM snapshot.

    :param config: Validated VLAN and VIP interval.
    :param netbox: Existing shared read-only provider boundary.
    :param manager: Canonical project pool owner.
    :returns: Prefix, range and retired-block facts, plus the selected network.
    """
    network = None
    prefix_observed: object = None
    try:
        prefix = read_vlan_prefix(netbox, config.vlan)
        network = IPv4Network(prefix["prefix"], strict=True)
        prefix_observed = {"count": 1, "prefix": str(network)}
    except PrefixSelectionError as error:
        prefix_observed = {
            "count": error.observed_count,
            "readError": type(error).__name__,
        }
    except READ_FAILURES as error:
        prefix_observed = {"readError": type(error).__name__}
    results = [
        _fact(
            Fact.NETBOX_PREFIX,
            {"vlan": config.vlan, "count": 1},
            prefix_observed,
            network is not None,
        )
    ]
    try:
        snapshot = read_snapshot(PoolConfig(manager, ()), netbox)
        holds, observed = _vip_range_holds(config, network, snapshot, manager)
        results.append(
            _fact(
                Fact.VIP_RANGE,
                {"first": str(config.vip_first), "count": config.vip_count},
                observed,
                holds,
            )
        )
        prefix = named_block_tag(manager, "")
        selected = named_block_tag(manager, config.block_name)
        assigned = state_tag(manager, PairState.ASSIGNED)
        retired_claims = [
            row
            for row in snapshot.addresses
            if any(tag.startswith(prefix) and tag != selected for tag in slugs(row))
            and (assigned in slugs(row) or bool(row.get("dns_name")))
        ]
        results.append(
            _fact(Fact.RETIRED_BLOCKS_EMPTY, 0, len(retired_claims), not retired_claims)
        )
    except READ_FAILURES as error:
        results.extend(
            _fact(
                fact,
                "complete compatible inventory",
                {"readError": type(error).__name__},
                False,
            )
            for fact in (Fact.VIP_RANGE, Fact.RETIRED_BLOCKS_EMPTY)
            if all(result.fact is not fact for result in results)
        )
    return tuple(results), network


def read_network_dhcp(
    config: NetworkConfig, access: DhcpAccess
) -> tuple[str, tuple[IPv4Interface, ...]]:
    """Read the selected include and host addresses in one SSH session.

    :param config: Validated path and VLAN selected by the operator.
    :param access: Existing DHCP SSH binding.
    :returns: Unchanged include text and addresses on its configured interface.
    :raises DhcpRemoteError: Read, parsing or temporary-key cleanup is incomplete.
    """

    def read(identity: Path) -> tuple[str, tuple[IPv4Interface, ...]]:
        """Use the existing pinned SSH transport with one command sequence."""
        command = (
            "sudo -n cat -- "
            + shlex.quote(config.dhcp_config_file)
            + " && printf '\\n"
            + DHCP_OUTPUT_SEPARATOR
            + "\\n' && ip -o -4 addr show"
        )
        result = run_ssh(run_command, access, identity, command)
        if result.returncode or warning_count(result.stderr or ""):
            raise DhcpRemoteError("network preflight DHCP read failed")
        text, separator, addresses = result.stdout.partition(
            "\n" + DHCP_OUTPUT_SEPARATOR + "\n"
        )
        if not separator:
            raise DhcpRemoteError("network preflight DHCP read is incomplete")
        pool = select_pool(reader_for(text).read_pool(), config.vlan)
        interface = pool.interface if pool is not None else ""
        return text, tuple(
            IPv4Interface(value) for value in _interface_addresses(addresses, interface)
        )

    try:
        result, cleanup = with_identity(access, DHCP_KEY_PREFIX, read)
    except OSError as error:
        raise NetworkCleanupError(
            "network preflight key cleanup is unverified"
        ) from error
    if cleanup is not CleanupStatus.REMOVED:
        raise NetworkCleanupError("network preflight DHCP key cleanup failed")
    return result


def _dhcp_facts(
    config: NetworkConfig, dhcp: DhcpAccess, network: IPv4Network | None, root: Path
) -> tuple[tuple[FactResult, ...], DhcpPool | DhcpPoolSet | None]:
    """Report pool, interface and informational capacity from shared DHCP parsing.

    :param config: Validated network and lease headroom.
    :param dhcp: Existing authenticated SSH binding.
    :param network: Independently observed NetBox prefix.
    :param root: Checkout supplying the authoritative node defaults.
    :returns: Three complete facts and the pool used for VIP exclusion.
    """
    try:
        text, addresses = read_network_dhcp(config, dhcp)
        pool = select_pool(reader_for(text).read_pool(), config.vlan)
        pool_holds = bool(pool and network and pool.in_network(network))
        interface_holds = bool(
            pool
            and network
            and any(
                address.ip in network
                and not pool.contains(address.ip)
                and not config.vip_first <= address.ip <= config.vip_last
                for address in addresses
            )
        )
        schema = json.loads((root / SCHEMA_FILE).read_text(encoding="utf-8"))
        nodes = sum(
            schema["properties"][role]["properties"]["replicas"]["default"]
            for role in ("controlPlane", "workers")
        )
        leases = pool.address_count if pool else 0
        pairs = config.vip_count // 2
        return (
            _fact(
                Fact.DHCP_POOL,
                {"vlan": config.vlan, "prefix": str(network)},
                pool.to_dict() if pool else None,
                pool_holds,
            ),
            _fact(
                Fact.DHCP_INTERFACE,
                "interface in prefix outside VIP and DHCP ranges",
                [str(value) for value in addresses],
                interface_holds,
            ),
            _fact(
                Fact.CAPACITY,
                {"requiredLeases": nodes * pairs + config.install_headroom},
                {
                    "availableLeases": leases,
                    "defaultNodes": nodes,
                    "pairs": pairs,
                    "headroom": config.install_headroom,
                },
                pool is not None
                and capacity_holds(pairs, nodes, config.install_headroom, leases),
            ),
        ), pool
    except READ_FAILURES as error:
        return tuple(
            _fact(
                fact,
                "complete compatible DHCP read",
                {"readError": type(error).__name__},
                False,
            )
            for fact in (Fact.DHCP_POOL, Fact.DHCP_INTERFACE, Fact.CAPACITY)
        ), None


def collect_facts(
    config: NetworkConfig,
    prism: PrismClient,
    netbox: Client,
    dhcp: DhcpAccess,
    *,
    root: Path | None = None,
) -> tuple[FactResult, ...]:
    """Collect every fact before deciding whether the configured network is ready.

    :param config: Network values read once at the job entrypoint.
    :param prism: Existing shared Prism client, used only for three bounded reads.
    :param netbox: Existing shared IPAM client, used only for reads.
    :param dhcp: Existing DHCP SSH binding.
    :param root: Checkout holding the schema defaults and project binding.
    :returns: All nine facts in their declared order, including provider failures.
    """
    checkout = ROOT if root is None else root
    prism_facts = _prism_facts(config, prism)
    netbox_facts, network = _netbox_facts(config, netbox, project_name(checkout))
    dhcp_facts, pool = _dhcp_facts(config, dhcp, network, checkout)
    results = {
        result.fact: result for result in (*prism_facts, *netbox_facts, *dhcp_facts)
    }
    if pool is not None:
        overlaps = pool.overlaps(config.vip_first, config.vip_last)
        gateway_overlap = (
            pool.gateway is not None
            and config.vip_first <= pool.gateway <= config.vip_last
        )
        vip = results[Fact.VIP_RANGE]
        results[Fact.VIP_RANGE] = replace(
            vip,
            observed=json.dumps(
                {
                    "netbox": json.loads(vip.observed),
                    "dhcpOverlap": overlaps,
                    "gatewayOverlap": gateway_overlap,
                },
                sort_keys=True,
            ),
            holds=vip.holds and not overlaps and not gateway_overlap,
        )
    return tuple(results[fact] for fact in Fact)


def fact_documents(results: tuple[FactResult, ...]) -> list[dict[str, object]]:
    """Serialize the declared fact fields for the existing smoke observation.

    :param results: Complete NET-02 facts.
    :returns: Credential-free fact documents.
    """
    return [asdict(result) for result in results]


def publish_network_presence(
    root: Path, environment: Mapping[str, str], output: Path
) -> dict[str, object]:
    """Publish all network facts through the existing registered smoke owner.

    :param root: Exact candidate checkout.
    :param environment: Native protected job bindings and network inputs.
    :param output: Caller-selected sanitized observation directory.
    :returns: Existing native smoke record, including failed fact outcomes.
    :raises ValueError: Protected native job identity cannot be established.
    """
    from nutanix_prism_common import PrismClient

    from scripts.lib.nutanix.prism_connection import ONE_ATTEMPT, connection_options

    from .ipam.configuration import client_from_environment
    from .native_job import publish_registered_record, registered_job

    if environment.get(COMMIT_REF_PROTECTED) != "true":
        raise ValueError("network preflight requires its protected native job")
    job = registered_job(root, environment, NETWORK_PRESENT_JOB)
    results: tuple[FactResult, ...] = ()
    failure = ""
    negative_passed = False
    try:
        config = network_config_from_environment(environment, job.project)
        try:
            network_config_from_environment(
                {
                    key: value
                    for key, value in environment.items()
                    if key != ci_key(job.project, NetworkVariable.VIP_FIRST_ADDRESS)
                },
                job.project,
            )
        except ValueError:
            negative_passed = True
        options = connection_options(
            environment, job.project, required_ca=True, attempts=ONE_ATTEMPT
        )
        results = collect_facts(
            config,
            PrismClient(options),
            client_from_environment(environment),
            access_from_environment(environment, job.project),
            root=root,
        )
    except READ_FAILURES as error:
        failure = type(error).__name__
    complete = len(results) == len(Fact)
    readback = complete and all(result.holds for result in results if result.blocking)
    cleanup = all(
        NetworkCleanupError.__name__ not in result.observed for result in results
    )
    observation = {"facts": fact_documents(results), "inputError": failure}
    return publish_registered_record(
        root,
        environment,
        job,
        output,
        observation,
        {
            "entrypoint": complete and not failure,
            "negative_path": negative_passed,
            "readback": readback,
            "cleanup": cleanup,
        },
        remaining_resources=() if cleanup else (DHCP_TEMPORARY_RESOURCE,),
    )
