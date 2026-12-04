"""Define immutable inputs and sanitized evidence for managed VIP pools.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from ipaddress import IPv4Address, IPv4Network
from typing import Final, Protocol

from ..http_api import HttpResponse

NETBOX_RESERVED_STATUS: Final = "reserved"
"""NetBox IP address status of a reserved VIP pair address."""


class IpamError(RuntimeError):
    """Report a sanitized pool invariant or provider failure."""


class IpamUsageError(IpamError):
    """Report an invalid combination of IPAM command options."""


def interruption(error: BaseException) -> KeyboardInterrupt | None:
    """Retain only cancellation when wrapping a failure with recovery evidence."""
    if isinstance(error, KeyboardInterrupt):
        return error
    cause = error.__cause__
    return cause if isinstance(cause, KeyboardInterrupt) else None


class PairState(str, Enum):
    """Define the stable assignment states exposed by pool inventory."""

    ASSIGNED = "assigned"
    UNASSIGNED = "unassigned"
    INCONSISTENT = "inconsistent"


class PoolOutcome(str, Enum):
    """Define the serialized results of pool planning and preparation."""

    PLANNED = "PLANNED"
    PREPARED = "PREPARED"
    NO_OP = "NO_OP"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


class AllocationOutcome(str, Enum):
    """Define observable assignment outcomes without releasing reserved capacity."""

    RETIRED = "RETIRED"
    ASSIGNED = "ASSIGNED"
    NO_OP = "NO_OP"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


class AllocationPhase(str, Enum):
    """Name the bounded phases retained in allocation recovery evidence."""

    PREFLIGHT = "preflight"
    CREATE_CLUSTER_TAG = "create-cluster-tag"
    CLAIM_PAIR = "claim-pair"
    FINAL_READBACK = "final-readback"
    COMPLETE = "complete"


class Client(Protocol):
    """Use native NetBox JSON without binding services to one transport."""

    def request(
        self, method: str, endpoint: str, payload: object = None
    ) -> HttpResponse:
        """Exchange one bounded request with the selected provider."""
        ...

    def collection(self, endpoint: str) -> tuple[Mapping[str, object], ...]:
        """Return every page or fail without a partial inventory."""
        ...


@dataclass(frozen=True, slots=True)
class Block:
    """Describe reviewed address boundaries and stable pair numbering."""

    name: str
    prefix_id: int
    start_address: IPv4Address
    address_count: int
    first_slot: int
    enabled: bool

    @property
    def end_address(self) -> IPv4Address:
        """Derive the inclusive final address from the configured capacity."""
        return self.start_address + self.address_count - 1

    @property
    def last_slot(self) -> int:
        """Derive the final stable slot without imposing a cluster limit."""
        return self.first_slot + self.address_count // 2 - 1


@dataclass(frozen=True, slots=True)
class PoolConfig:
    """Keep reviewed blocks ordered for deterministic pool operations."""

    manager: str
    blocks: tuple[Block, ...]


@dataclass(frozen=True, slots=True)
class PipelineContext:
    """Carry verified protected-job identity into the reusable mutation core."""

    source_commit: str
    pipeline_id: str
    job_id: str
    protected: bool
    resource_group: str

    def validate(self, manager: str) -> None:
        """Require the protected, serialized context before any pool write.

        :param manager: Configured owner of the common allocation resource group.
        :raises IpamError: Identity or mutation exclusion is not established.
        """
        if (
            not isinstance(self.source_commit, str)
            or re.fullmatch(r"[0-9a-f]{40}", self.source_commit) is None
            or any(
                not isinstance(value, str)
                or re.fullmatch(r"[1-9][0-9]*", value) is None
                for value in (self.pipeline_id, self.job_id)
            )
            or self.protected is not True
            or self.resource_group != manager + "-ipam"
        ):
            raise IpamError("Pool writes require a protected serialized CI job")


@dataclass(frozen=True, slots=True)
class Evidence:
    """Detach allowlisted observations from mutable orchestration state."""

    document: Mapping[str, object]

    def to_dict(self) -> dict[str, object]:
        """Return independent evidence that callers may format or publish."""
        return copy.deepcopy(dict(self.document))


@dataclass(frozen=True, slots=True)
class InventoryReport(Evidence):
    """Expose only allowlisted live inventory and ownership issues."""


@dataclass(frozen=True, slots=True)
class PoolReceipt(Evidence):
    """Keep pool preparation evidence independent of secret-bearing input."""


@dataclass(frozen=True, slots=True)
class AllocationReceipt(Evidence):
    """Bind sanitized mapping evidence to separately trusted block configuration."""

    config: PoolConfig = field(repr=False)


@dataclass(frozen=True, slots=True)
class VerifiedPair(Evidence):
    """Expose the independently observed identity of an existing assignment."""

    network: IPv4Network = field(repr=False)


class AllocationError(IpamError):
    """Retain exact allocation observations when ownership cannot be established."""

    def __init__(self, receipt: AllocationReceipt) -> None:
        """Attach sanitized recovery evidence without provider response details."""
        super().__init__(
            "RECOVERY_REQUIRED: allocation needs reconciliation; inspect its receipt"
        )
        self.receipt = receipt


class PoolPreparationError(IpamError):
    """Retain the mutation baseline and last observation after interrupted work."""

    def __init__(self, receipt: PoolReceipt) -> None:
        """Attach sanitized recovery evidence without retaining provider errors."""
        super().__init__(
            "RECOVERY_REQUIRED: pool preparation needs reconciliation; inspect its receipt"
        )
        self.receipt = receipt
