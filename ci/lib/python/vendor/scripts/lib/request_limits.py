"""Enforce configured per-node creation caps on already defaulted input.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from enum import StrEnum
from typing import Final, Self

from .project_config import positive_integer


class NodePool(StrEnum):
    """Name the caller schema's independently sized node pools."""

    CONTROL_PLANE = "controlPlane"
    WORKERS = "workers"


class NodeField(StrEnum):
    """Keep the existing sizing field names and total-CPU diagnostic together."""

    SOCKETS = "cpus"
    CORES = "coresPerSocket"
    MEMORY = "memoryMiB"
    OS_DISK = "osDisk"
    DISK_SIZE = "diskSizeGiB"
    VCPUS = "vcpus"


# Supported per-node minima of the selected OpenShift release, grounded on the
# installer workflow in docs/phase1_contract.md [R1]; total vCPUs are sockets
# multiplied by cores per socket [R3]. They are contract constants, not CI
# inputs: a release floor never depends on deployment capacity.
MIN_NODE_VCPUS: Final = {
    NodePool.CONTROL_PLANE: 4,
    NodePool.WORKERS: 2,
}
MIN_NODE_MEMORY_MIB: Final = {
    NodePool.CONTROL_PLANE: 16384,
    NodePool.WORKERS: 8192,
}


class LimitsError(ValueError):
    """Expose only controlled field names when creation sizing is invalid."""


def _positive_integer(value: object, field: str) -> int:
    """Require a positive integer without treating booleans as numeric sizes.

    :param value: One parsed cap or schema-sized node resource.
    :param field: Caller-controlled configuration key or known schema field name.
    :returns: The unchanged integer.
    :raises LimitsError: The value is not a positive integer.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise LimitsError(field + " limit requires a positive integer.")
    return value


@dataclass(frozen=True, slots=True)
class NodeLimits:
    """Supply positive per-node maxima independently of any project identity.

    :param vcpus: Maximum sockets multiplied by cores per socket on one node.
    :param memory_mib: Maximum memory in MiB on one node.
    :param os_disk_gib: Maximum OS disk size in GiB on one node.
    """

    vcpus: int
    memory_mib: int
    os_disk_gib: int

    def __post_init__(self) -> None:
        """Preserve positive integer cap invariants for direct library callers."""
        for field in fields(self):
            _positive_integer(getattr(self, field.name), field.name)

    @classmethod
    def from_environment(
        cls, environment: Mapping[str, object], keys: Sequence[str]
    ) -> Self:
        """Parse explicit vCPU, memory-MiB and disk-GiB CI keys in that order.

        :param environment: Run-owned CI values; no ambient fallback is read.
        :param keys: The configuration owner's three creation-cap key names.
        :returns: Immutable caps parsed from positive ASCII decimal text.
        :raises LimitsError: A cap is missing, empty or not positive decimal text.
        """
        if isinstance(keys, (str, bytes)) or len(keys) != len(fields(cls)):
            raise LimitsError("Creation limit configuration keys are invalid.")
        parsed: list[int] = []
        for key in keys:
            try:
                parsed_value = positive_integer(environment.get(key), key)
            except ValueError:
                raise LimitsError(
                    key + " limit requires positive decimal text."
                ) from None
            parsed.append(parsed_value)
        return cls(*parsed)


def validate_node_limits(resolved: Mapping[str, object], limits: NodeLimits) -> None:
    """Reject a defaulted node pool that exceeds any configured per-node cap.

    :param resolved: Schema-validated input after the existing renderer's defaults.
    :param limits: Explicit configured maxima; no deployment values are embedded.
    :raises LimitsError: A pool is incomplete, malformed or exceeds a cap.
    """
    for pool_name in NodePool:
        pool = resolved.get(pool_name)
        if not isinstance(pool, Mapping):
            raise LimitsError(pool_name + " limit requires a resolved node pool.")
        disk = pool.get(NodeField.OS_DISK)
        if not isinstance(disk, Mapping):
            raise LimitsError(
                pool_name + "." + NodeField.OS_DISK + " limit requires a resolved disk."
            )
        resources = (
            (
                NodeField.VCPUS,
                _positive_integer(
                    pool.get(NodeField.SOCKETS), pool_name + "." + NodeField.SOCKETS
                )
                * _positive_integer(
                    pool.get(NodeField.CORES), pool_name + "." + NodeField.CORES
                ),
                limits.vcpus,
            ),
            (
                NodeField.MEMORY,
                _positive_integer(
                    pool.get(NodeField.MEMORY), pool_name + "." + NodeField.MEMORY
                ),
                limits.memory_mib,
            ),
            (
                NodeField.DISK_SIZE,
                _positive_integer(
                    disk.get(NodeField.DISK_SIZE),
                    pool_name + "." + NodeField.DISK_SIZE,
                ),
                limits.os_disk_gib,
            ),
        )
        for resource, observed, maximum in resources:
            if observed > maximum:
                raise LimitsError(
                    pool_name + "." + resource + " creation limit exceeded."
                )


def validate_node_floor(resolved: Mapping[str, object]) -> None:
    """Reject a defaulted node pool below the release's supported minimums.

    :param resolved: Schema-validated input after the existing renderer's defaults.
    :raises LimitsError: A pool is incomplete, malformed or under the release floor.
    """
    for pool_name in NodePool:
        pool = resolved.get(pool_name)
        if not isinstance(pool, Mapping):
            raise LimitsError(pool_name + " sizing requires a resolved node pool.")
        resources = (
            (
                NodeField.VCPUS,
                _positive_integer(
                    pool.get(NodeField.SOCKETS), pool_name + "." + NodeField.SOCKETS
                )
                * _positive_integer(
                    pool.get(NodeField.CORES), pool_name + "." + NodeField.CORES
                ),
                MIN_NODE_VCPUS[pool_name],
            ),
            (
                NodeField.MEMORY,
                _positive_integer(
                    pool.get(NodeField.MEMORY), pool_name + "." + NodeField.MEMORY
                ),
                MIN_NODE_MEMORY_MIB[pool_name],
            ),
        )
        for resource, observed, minimum in resources:
            if observed < minimum:
                raise LimitsError(
                    pool_name + "." + resource + " creation minimum not met."
                )
