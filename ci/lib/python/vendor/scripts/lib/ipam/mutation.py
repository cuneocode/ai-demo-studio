"""Own checkpointed single-send mutations and independent snapshot reconciliation.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import copy
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from typing import Generic, TypeVar

from .client import NetBoxError
from .inventory import Snapshot, inspect_snapshot, read_snapshot
from .models import Client, Evidence, IpamError, PoolConfig

ReceiptT = TypeVar("ReceiptT", bound=Evidence)


class SnapshotWriter(ABC, Generic[ReceiptT]):
    """Share exactly-once send/read-back ordering across owned pool operations."""

    def __init__(
        self,
        config: PoolConfig,
        client: Client,
        document: Mapping[str, object],
        progress: Callable[[ReceiptT], None] | None,
        observation_field: str,
    ) -> None:
        """Bind explicit dependencies and detached evidence without performing I/O."""
        self.config: PoolConfig = config
        self.client: Client = client
        self.writes: int = 0
        self.document: dict[str, object] = copy.deepcopy(dict(document))
        self.progress: Callable[[ReceiptT], None] | None = progress
        self.observation_field: str = observation_field

    @abstractmethod
    def receipt(self, document: Mapping[str, object]) -> ReceiptT:
        """Wrap detached evidence in the operation's concrete receipt model."""

    @abstractmethod
    def failure(self) -> IpamError:
        """Create a sanitized domain error retaining the last complete observation."""

    def checkpoint(self, phase: str, snapshot: Snapshot | None = None) -> ReceiptT:
        """Publish a detached checkpoint before sending or after a complete read."""
        self.document["phase"] = phase
        self.document["writes"] = self.writes
        if snapshot is not None:
            self.document[self.observation_field] = inspect_snapshot(
                self.config, snapshot
            ).to_dict()
            self.document["observationPhase"] = phase
        receipt = self.receipt(copy.deepcopy(self.document))
        if self.progress is not None:
            self.progress(receipt)
        return receipt

    def apply(
        self,
        method: str,
        endpoint: str,
        payload: object,
        verified: Callable[[Snapshot], bool],
        *,
        phase: str,
        unchanged: Callable[[Snapshot], bool] | None = None,
        deadline: float | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> Snapshot:
        """Reconcile every send; retry once only when uncertainty proves no change.

        :param verified: Fresh-observation success condition, never response content.
        :param unchanged: Optional exact-baseline predicate permitting one retry.
        :param before_send: Optional fresh independent proof required for each send.
        :param deadline: Optional expiry checked after the checkpoint and before each send.
        :returns: Complete independent snapshot proving the intended mutation.
        :raises IpamError: Mixed state or unproven completion requires recovery.
        """
        retry_available = unchanged is not None
        while True:
            self.writes += 1
            self.checkpoint(phase)
            if before_send is not None:
                before_send()
            uncertain = False
            try:
                if deadline is not None and time.monotonic() >= deadline:
                    raise IpamError("NetBox mutation deadline expired before send")
                self.client.request(method, endpoint, payload)
            except NetBoxError as error:
                if not error.uncertain:
                    raise
                uncertain = True
            snapshot = read_snapshot(self.config, self.client)
            self.checkpoint(phase, snapshot)
            if verified(snapshot):
                return snapshot
            if (
                uncertain
                and retry_available
                and unchanged is not None
                and unchanged(snapshot)
            ):
                retry_available = False
                continue
            raise IpamError("RECOVERY_REQUIRED: mutation failed independent read-back")
