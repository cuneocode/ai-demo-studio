"""Prepare owned VIP capacity with complete preflight and independent read-back.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from .inventory import (
    MISSING_RANGE,
    RANGE_GROWTH,
    Snapshot,
    inspect_snapshot,
    prefix_scope,
    read_snapshot,
)
from .models import (
    Block,
    Client,
    IpamError,
    PairState,
    PipelineContext,
    PoolConfig,
    PoolOutcome,
    PoolPreparationError,
    PoolReceipt,
    interruption,
)
from .mutation import SnapshotWriter
from .ownership import (
    ADDRESSES,
    RANGES,
    ROLES,
    TAGS,
    address_document,
    address_tags,
    pair_documents,
    range_document,
    range_tags,
)
from .selection import Seed, explicit_pair, parse_request
from .selection import pair_from_report as _pair
from .selection import tag_ids as _tag_ids

REPAIRABLE = frozenset(
    (MISSING_RANGE, "missing_address", "pool_preparing", RANGE_GROWTH)
)


@dataclass(frozen=True, slots=True)
class Preparation:
    """Capture the validated observation used to propose a bounded pool diff."""

    snapshot: Snapshot
    report: Mapping[str, object]
    seeds: tuple[Seed, ...]
    tags: frozenset[str]


def _seed(
    config: PoolConfig, document: Mapping[str, object], snapshot: Snapshot
) -> Seed:
    """Select exactly one configured pair from a complete explicit caller input."""
    return explicit_pair(config, parse_request(document, explicit=True), snapshot)


def _preflight(
    config: PoolConfig,
    seed_specs: Sequence[Mapping[str, object]],
    snapshot: Snapshot,
) -> Preparation:
    """Validate every interval and initial mapping before planning any write."""
    report = inspect_snapshot(config, snapshot).to_dict()
    if any(finding["code"] not in REPAIRABLE for finding in report["issues"]):
        raise IpamError("Pool preflight rejected foreign claims or metadata drift")
    seeds = tuple(_seed(config, document, snapshot) for document in seed_specs)
    if len({seed.cluster for seed in seeds}) != len(seeds) or len(
        {(seed.block, seed.slot) for seed in seeds}
    ) != len(seeds):
        raise IpamError("Initial mappings require unique full owners and slots")
    for seed in seeds:
        selected = _pair(report, seed.block, seed.slot)
        if selected["clusterFqdn"] not in ("", seed.cluster):
            raise IpamError("Initial pair is already owned by another cluster")
        if any(
            pair["clusterFqdn"] == seed.cluster
            and (block["name"], pair["slot"]) != (seed.block, seed.slot)
            for block in report["blocks"]
            for pair in block["pairs"]
        ):
            raise IpamError("Initial cluster already owns a different retained pair")
    tags = set()
    for block in config.blocks:
        tags.update(range_tags(config.manager, block, ready=False))
        tags.update(range_tags(config.manager, block, ready=True))
        tags.add(config.manager + "-state-" + PairState.ASSIGNED.value)
        for slot in range(block.first_slot, block.last_slot + 1):
            for role in ROLES:
                tags.update(address_tags(config.manager, block, slot, role))
        for seed in seeds:
            if seed.block == block.name:
                for role in ROLES:
                    tags.update(
                        address_tags(
                            config.manager, block, seed.slot, role, seed.cluster
                        )
                    )
    if any(
        tag["slug"] in tags and tag.get("name") != tag["slug"] for tag in snapshot.tags
    ):
        raise IpamError("Required tag already exists with conflicting identity")
    return Preparation(snapshot, report, seeds, frozenset(tags))


def _changes(config: PoolConfig, preparation: Preparation) -> list[dict[str, object]]:
    """Describe only allowlisted managed-object changes for operator review."""
    changes = []
    existing = {tag["slug"] for tag in preparation.snapshot.tags}
    missing_tags = sorted(preparation.tags - existing)
    if missing_tags:
        changes.append({"operation": "create-tags", "slugs": missing_tags})
    for block in preparation.report["blocks"]:
        missing = [
            pair[role]["address"]
            for pair in block["pairs"]
            for role in ROLES
            if pair[role]["objectId"] is None
        ]
        seeds = [
            seed
            for seed in preparation.seeds
            if seed.block == block["name"]
            and _pair(preparation.report, seed.block, seed.slot)["clusterFqdn"]
            != seed.cluster
        ]
        if block["rangeId"] is None:
            changes.append({"operation": "create-range", "block": block["name"]})
        elif any(finding["code"] == RANGE_GROWTH for finding in block["issues"]):
            changes.append({"operation": "grow-range", "block": block["name"]})
        if missing:
            changes.append(
                {
                    "operation": "reserve-addresses",
                    "block": block["name"],
                    "addresses": missing,
                }
            )
        for seed in seeds:
            changes.append(
                {
                    "operation": "seed-pair",
                    "block": seed.block,
                    "slot": seed.slot,
                    "clusterFqdn": seed.cluster,
                }
            )
        if missing or seeds or not block["ready"]:
            changes.append({"operation": "verify-ready", "block": block["name"]})
    return changes


def plan_pool(
    config: PoolConfig,
    seed_specs: Sequence[Mapping[str, object]],
    client: Client,
) -> PoolReceipt:
    """Return a proposed pool diff using GET operations only.

    :param config: Reviewed block boundaries and owner.
    :param seed_specs: Existing complete caller documents, held only in memory.
    :param client: Explicit provider boundary.
    :returns: Sanitized diff and the current independent inventory.
    """
    preparation = _preflight(config, seed_specs, read_snapshot(config, client))
    return PoolReceipt(
        {
            "version": 1,
            "operation": "pool",
            "outcome": PoolOutcome.PLANNED.value,
            "writes": 0,
            "before": preparation.report,
            "inventory": preparation.report,
            "phase": "planned",
            "observationPhase": "preflight",
            "changes": _changes(config, preparation),
            "issues": [],
        }
    )


class PoolWriter(SnapshotWriter[PoolReceipt]):
    """Checkpoint observations and reconcile writes before advancing preparation."""

    def __init__(
        self,
        config: PoolConfig,
        client: Client,
        preparation: Preparation,
        context: PipelineContext,
        progress: Callable[[PoolReceipt], None] | None,
    ) -> None:
        """Bind explicit dependencies; construction performs no I/O."""
        document = {
            "version": 1,
            "operation": "pool",
            "outcome": PoolOutcome.RECOVERY_REQUIRED.value,
            "sourceCommit": context.source_commit,
            "pipelineId": context.pipeline_id,
            "jobId": context.job_id,
            "writes": 0,
            "changes": _changes(config, preparation),
            "before": preparation.report,
            "inventory": preparation.report,
            "phase": "preflight",
            "observationPhase": "preflight",
            "issues": [],
        }
        super().__init__(config, client, document, progress, "inventory")

    def receipt(self, document: Mapping[str, object]) -> PoolReceipt:
        """Wrap detached pool observations using the existing public receipt."""
        return PoolReceipt(document)

    def failure(self) -> PoolPreparationError:
        """Preserve the baseline and last observed state without exception details."""
        self.document["outcome"] = PoolOutcome.RECOVERY_REQUIRED.value
        self.document["issues"] = [
            {
                "code": "preparation_incomplete",
                "message": "Reconcile the recorded phase and observed reservations.",
            }
        ]
        return PoolPreparationError(PoolReceipt(self.document))


def _range_observed(
    config: PoolConfig, block: Block, snapshot: Snapshot, ready: bool
) -> bool:
    """Check the exact owned range after creating or changing its readiness."""
    report = inspect_snapshot(config, snapshot).to_dict()
    observed = next(item for item in report["blocks"] if item["name"] == block.name)
    range_issues = [
        finding
        for finding in observed["issues"]
        if finding["code"]
        in ("range_drift", "range_conflict", MISSING_RANGE, RANGE_GROWTH)
    ]
    record = next(
        (item for item in snapshot.ranges if item.get("id") == observed["rangeId"]),
        None,
    )
    return (
        record is not None
        and not range_issues
        and {tag["slug"] for tag in record["tags"]}
        == range_tags(config.manager, block, ready=ready)
    )


def _assert_prepared(
    config: PoolConfig, seeds: tuple[Seed, ...], snapshot: Snapshot, *, ready: bool
) -> Mapping[str, object]:
    """Require every address and seed before publishing or accepting readiness."""
    report = inspect_snapshot(config, snapshot).to_dict()
    allowed = set() if ready else {"pool_preparing"}
    if any(finding["code"] not in allowed for finding in report["issues"]) or any(
        _pair(report, seed.block, seed.slot)["clusterFqdn"] != seed.cluster
        for seed in seeds
    ):
        raise IpamError(
            "Pool read-back has incomplete reservations or initial mappings"
        )
    return report


def reconcile_pool(
    config: PoolConfig,
    seed_specs: Sequence[Mapping[str, object]],
    client: Client,
    context: PipelineContext,
    *,
    progress: Callable[[PoolReceipt], None] | None = None,
    admit_capacity: Callable[[], None] | None = None,
) -> PoolReceipt:
    """Prepare missing owned reservations and seed explicit pairs under one lock.

    :param config: Reviewed immutable block intervals.
    :param seed_specs: Explicit existing mappings that must precede readiness.
    :param client: NetBox provider; uncertain writes are reconciled, never replayed.
    :param context: Protected serialized pipeline identity verified by the adapter.
    :param progress: Persist sanitized checkpoints before and after provider writes.
    :param admit_capacity: Verify the live DHCP capacity before creating or
        growing the configured range. Growth requires explicit admission.
    :returns: Exact write count, source identity, and independent final inventory.
    :raises IpamError: Access, ownership, scope, or read-back cannot be proved.
    """
    if not isinstance(context, PipelineContext):
        raise IpamError("Pool writes require a verified pipeline context")
    context.validate(config.manager)
    preparation = _preflight(config, seed_specs, read_snapshot(config, client))
    issues = preparation.report["issues"]
    if (
        any(finding["code"] == RANGE_GROWTH for finding in issues)
        and admit_capacity is None
    ):
        raise IpamError("Range growth requires verified DHCP capacity")
    if admit_capacity is not None:
        disabled = {block.name for block in config.blocks if not block.enabled}
        if any(finding.get("block") in disabled for finding in issues):
            raise IpamError("A discovered block requires repair")
        if any(finding["code"] in (MISSING_RANGE, RANGE_GROWTH) for finding in issues):
            admit_capacity()
    writer = PoolWriter(config, client, preparation, context, progress)
    try:
        writer.checkpoint("preflight")
        return _prepare_pool(config, seed_specs, preparation, writer)
    except (
        IpamError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        KeyboardInterrupt,
        SystemExit,
    ) as error:
        raise writer.failure() from interruption(error)


def _prepare_pool(
    config: PoolConfig,
    seed_specs: Sequence[Mapping[str, object]],
    preparation: Preparation,
    writer: PoolWriter,
) -> PoolReceipt:
    """Perform preflighted preparation through the checkpointed mutation owner."""
    snapshot = preparation.snapshot
    missing_tags = sorted(preparation.tags - _tag_ids(snapshot).keys())
    if missing_tags:
        snapshot = writer.apply(
            "POST",
            TAGS,
            [{"name": slug, "slug": slug} for slug in missing_tags],
            lambda observed: all(slug in _tag_ids(observed) for slug in missing_tags),
            phase="create-tags",
        )
    # Readiness is withdrawn before creating or seeding records in changed blocks.
    changing_blocks = {
        change["block"] for change in writer.document["changes"] if "block" in change
    }
    for block in config.blocks:
        if block.name not in changing_blocks:
            continue
        report = _preflight(config, seed_specs, snapshot).report
        observed = next(item for item in report["blocks"] if item["name"] == block.name)
        vrf = prefix_scope(block, snapshot)[1]
        if not _range_observed(config, block, snapshot, False):
            endpoint = (
                RANGES
                if observed["rangeId"] is None
                else f"{RANGES}{observed['rangeId']}/"
            )
            snapshot = writer.apply(
                "POST" if observed["rangeId"] is None else "PATCH",
                endpoint,
                range_document(
                    config.manager, block, vrf, _tag_ids(snapshot), ready=False
                ),
                lambda current, selected=block: _range_observed(
                    config, selected, current, False
                ),
                phase="prepare-range",
            )
    preparation = _preflight(config, seed_specs, snapshot)
    missing_addresses = []
    for block in config.blocks:
        for offset in range(block.address_count):
            pair = _pair(preparation.report, block.name, block.first_slot + offset // 2)
            if pair[ROLES[offset % 2]]["objectId"] is None:
                missing_addresses.append(
                    address_document(
                        config.manager,
                        block,
                        offset,
                        prefix_scope(block, snapshot)[1],
                        _tag_ids(snapshot),
                    )
                )
    if missing_addresses:
        snapshot = writer.apply(
            "POST",
            ADDRESSES,
            missing_addresses,
            lambda current: (
                not any(
                    finding["code"] not in {"pool_preparing"}
                    for finding in inspect_snapshot(config, current).to_dict()["issues"]
                )
            ),
            phase="reserve-addresses",
        )
    for seed in preparation.seeds:
        report = _preflight(config, seed_specs, snapshot).report
        observed_pair = _pair(report, seed.block, seed.slot)
        if observed_pair["clusterFqdn"] == seed.cluster:
            continue
        block = next(block for block in config.blocks if block.name == seed.block)
        payload = pair_documents(
            config.manager,
            block,
            observed_pair,
            prefix_scope(block, snapshot)[1],
            _tag_ids(snapshot),
            seed.cluster,
        )
        snapshot = writer.apply(
            "PATCH",
            ADDRESSES,
            payload,
            lambda current, selected=seed: (
                _pair(
                    inspect_snapshot(config, current).to_dict(),
                    selected.block,
                    selected.slot,
                )["clusterFqdn"]
                == selected.cluster
            ),
            phase="seed-pair",
        )
    _assert_prepared(config, preparation.seeds, snapshot, ready=False)
    for block in config.blocks:
        observed = next(
            item
            for item in inspect_snapshot(config, snapshot).to_dict()["blocks"]
            if item["name"] == block.name
        )
        if not observed["ready"]:
            snapshot = writer.apply(
                "PATCH",
                f"{RANGES}{observed['rangeId']}/",
                range_document(
                    config.manager,
                    block,
                    prefix_scope(block, snapshot)[1],
                    _tag_ids(snapshot),
                    ready=True,
                ),
                lambda current, selected=block: _range_observed(
                    config, selected, current, True
                ),
                phase="publish-ready",
            )
    writer.checkpoint("final-readback")
    final_snapshot = read_snapshot(config, writer.client)
    writer.checkpoint("final-readback", final_snapshot)
    _assert_prepared(config, preparation.seeds, final_snapshot, ready=True)
    writer.document["outcome"] = (
        PoolOutcome.PREPARED.value if writer.writes else PoolOutcome.NO_OP.value
    )
    return writer.checkpoint("complete")
