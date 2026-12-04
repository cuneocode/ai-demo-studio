"""Resolve the job's managed VIP pool and admit a new allocation under its lock."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from scripts.lib.dhcp.dhcp_access import (
    DHCP_LEASE_FILE,
    access_from_environment,
    path_from_environment,
)
from scripts.lib.dhcp.dhcp_cleanup import read_pool_usage

from ..deployment_spec import load_schema
from ..network_presence import (
    SCHEMA_FILE,
    NetworkConfig,
    capacity_holds,
    network_config_from_environment,
)
from ..project_config import project_name
from .client import ReadOnlyClient
from .configuration import (
    client_from_environment,
    load_config,
    pool_config_from_environment,
    read_discovered_snapshot,
)
from .inventory import Snapshot, inspect_snapshot
from .models import Client, IpamError, PoolConfig
from .ownership import ADDRESSES, RANGES, TAGS
from .pool import REPAIRABLE


class PoolReadObservation(ReadOnlyClient):
    """Share complete collections between discovery and verification during one read-only provider phase."""

    def __init__(self, client: Client) -> None:
        """Start with no observations from any previous job or caller."""
        super().__init__(client)
        self._collections: dict[str, tuple[Mapping[str, object], ...]] = {}

    def collection(self, endpoint: str) -> tuple[Mapping[str, object], ...]:
        """Reuse only unfiltered native collections. Keep prefix lookups independent."""
        if endpoint not in (RANGES, ADDRESSES, TAGS):
            return super().collection(endpoint)
        if endpoint not in self._collections:
            self._collections[endpoint] = super().collection(endpoint)
        return self._collections[endpoint]


@dataclass(repr=False)
class RuntimePool:
    """Hold one job's observed configuration and lazily read its DHCP lease counts."""

    root: Path
    environment: Mapping[str, str]
    project: str
    network: NetworkConfig
    snapshot: Snapshot
    pool: PoolConfig

    @classmethod
    def read(
        cls, root: Path, environment: Mapping[str, str], client: Client
    ) -> "RuntimePool":
        """Read the configured allocation VLAN and discover existing managed ranges."""
        project = project_name(root)
        network = network_config_from_environment(environment, project)
        snapshot = read_discovered_snapshot(network, client, project)
        pool = pool_config_from_environment(network, snapshot, project)
        return cls(root, environment, project, network, snapshot, pool)

    @property
    def needs_preparation(self) -> bool:
        """Prepare the allocating range when its observed state admits reconciliation."""
        issues = inspect_snapshot(self.pool, self.snapshot).to_dict()["issues"]
        return any(
            item["block"] == self.network.block_name and item["code"] in REPAIRABLE
            for item in issues
        )

    @cached_property
    def lease_counts(self) -> tuple[int, int]:
        """Read total and free leases on the selected DHCP network together."""
        pool, leases = read_pool_usage(
            access_from_environment(self.environment, self.project),
            config_file=self.network.dhcp_config_file,
            lease_file=path_from_environment(
                self.environment, self.project, DHCP_LEASE_FILE
            ),
            vlan=self.network.vlan,
        )
        if pool.overlaps(self.network.vip_first, self.network.vip_last):
            raise IpamError("VIP range overlaps the DHCP pool")
        if (
            pool.gateway is not None
            and self.network.vip_first <= pool.gateway <= self.network.vip_last
        ):
            raise IpamError("VIP range overlaps the DHCP gateway")
        total = pool.address_count
        return total, total - len({lease.address for lease in leases})

    @cached_property
    def default_replicas(self) -> dict[str, int]:
        """Use the allocator checkout's schema as the sizing authority."""
        pools = load_schema(self.root / SCHEMA_FILE)["properties"]
        return {
            role: pools[role]["properties"]["replicas"]["default"]
            for role in ("controlPlane", "workers")
        }

    def admit_capacity(self) -> None:
        """Require all admitted pairs to fit the DHCP pool before a range write."""
        total, _ = self.lease_counts
        if not capacity_holds(
            self.network.vip_count // 2,
            sum(self.default_replicas.values()),
            self.network.install_headroom,
            total,
        ):
            raise IpamError(
                "DHCP capacity is insufficient to create or grow the VIP range"
            )

    def admit_create(self, submitted: Mapping[str, object]) -> None:
        """Reserve room for the caller's nodes and its single bootstrap VM."""
        nodes = 0
        for role, default in self.default_replicas.items():
            pool = submitted.get(role, {})
            if not isinstance(pool, Mapping):
                raise IpamError("Caller node pool is invalid")
            replicas = pool.get("replicas", default)
            if type(replicas) is not int or replicas < 0:
                raise IpamError("Caller replica count is invalid")
            nodes += replicas
        _, free = self.lease_counts
        if free < nodes + 1:
            raise IpamError("Too few free DHCP leases for the nodes and bootstrap VM")


def selected_pool_config(
    archive: Path | None,
    environment: Mapping[str, str],
    *,
    client: Client | None = None,
) -> PoolConfig:
    """Read a selected recovery snapshot or independently discover the live VIP pool."""
    if archive is not None:
        return load_config(archive)
    provider = client if client is not None else client_from_environment(environment)
    return RuntimePool.read(
        Path(__file__).resolve().parents[3], environment, provider
    ).pool
