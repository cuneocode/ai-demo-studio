"""Assign and independently verify stable VIP pairs without releasing capacity.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import copy
import hashlib
import json
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from ipaddress import IPv4Address, IPv4Interface, IPv4Network, ip_interface
from typing import Final

from .configuration import positive_integer
from .inventory import (
    NetworkIdentity,
    Snapshot,
    inspect_snapshot,
    issue,
    prefix_identity,
    prefix_scope,
    read_snapshot,
)
from .models import (
    AllocationError,
    AllocationOutcome,
    AllocationPhase,
    AllocationReceipt,
    Block,
    Client,
    Evidence,
    IpamError,
    PairState,
    PipelineContext,
    PoolConfig,
    VerifiedPair,
    interruption,
)
from .mutation import SnapshotWriter
from .ownership import (
    ADDRESSES,
    DNS_PREFIX,
    ROLES,
    TAGGED_ITEMS,
    TAGS,
    address_tags,
    block_tag,
    cluster_tag,
    description,
    is_cluster_tag,
    pair_documents,
    slugs,
    valid_fqdn,
)
from .selection import (
    PairRequest,
    explicit_pair,
    pair_from_report,
    parse_request,
    tag_ids,
)

RETIREMENT_PHASE: Final = "return-assignment"
CLUSTER_TAG_RETIREMENT_PHASE: Final = "delete-cluster-tag"
RETIREMENT_DIAGNOSTIC_ID_LIMIT: Final = 8
ABSENT_CLUSTER_PROOF: Final = "absent-cluster-reservation"


class AbsentClusterField(StrEnum):
    """Name the deletion-evidence fields of the absent-cluster proof.

    scripts/lib/dangling_objects.py writes the proof; absent_cluster_absence
    reads it. The last two name fields of other proofs that it must omit.
    """

    PROOF_TYPE = "proofType"
    CLUSTER_FQDN = "clusterFqdn"
    RETAINED_STATE_ABSENT = "retainedStateAbsent"
    ACTIVE_PIPELINE_ABSENT = "activePipelineAbsent"
    COMPLETE_VM_LIST = "completeVMListRequired"
    COMPLETE_IMAGE_LIST = "completeImageListRequired"
    DNS_RECORDS_ABSENT = "dnsRecordsAbsent"
    VM_COUNT = "observedVMCount"
    IMAGE_COUNT = "observedImageCount"
    CANDIDATE_VM_COUNT = "observedCandidateVMCount"
    CANDIDATE_IMAGE_COUNT = "observedCandidateImageCount"
    DNS = "dns"
    INFRASTRUCTURE_ID = "infrastructureID"
    ORIGINAL_PIPELINE = "originalPipelineId"


# Absent-cluster proof fields that must be exactly True.
ABSENT_CLUSTER_ASSERTIONS: Final = (
    AbsentClusterField.RETAINED_STATE_ABSENT,
    AbsentClusterField.ACTIVE_PIPELINE_ABSENT,
    AbsentClusterField.COMPLETE_VM_LIST,
    AbsentClusterField.COMPLETE_IMAGE_LIST,
    AbsentClusterField.DNS_RECORDS_ABSENT,
)
# Absent-cluster proof counts that must be exactly zero.
ABSENT_CLUSTER_ZERO_COUNTS: Final = (
    AbsentClusterField.CANDIDATE_VM_COUNT,
    AbsentClusterField.CANDIDATE_IMAGE_COUNT,
)


@dataclass(frozen=True, slots=True)
class Selection:
    """Keep a preflighted native pair and its independently observed baseline."""

    block: Block
    network: NetworkIdentity
    pair: Mapping[str, object]
    report: Mapping[str, object]
    retained: bool


def fingerprint(document: Mapping[str, object]) -> str:
    """Hash the whole caller document without retaining or publishing its values."""
    try:
        encoded = json.dumps(
            document, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    except (TypeError, ValueError):
        raise IpamError("VIP input must be a complete JSON document") from None
    return hashlib.sha256(encoded).hexdigest()


def complete_request(
    document: Mapping[str, object],
    network: IPv4Network,
    api: IPv4Address,
    ingress: IPv4Address,
) -> dict[str, object]:
    """Copy caller values and fill the selected configured network and VIP pair.

    :param document: Validated caller input whose explicit values already agree.
    :param network: Native network selected from the reviewed block inventory.
    :param api: Selected API address from an existing reserved pair.
    :param ingress: Selected ingress address from that same pair.
    :returns: Detached completed input, preserving identity and unrelated values.
    """
    completed = copy.deepcopy(dict(document))
    completed.update(
        MACHINE_NETWORK_CIDR=str(network),
        API_VIP=str(api),
        INGRESS_VIP=str(ingress),
    )
    return completed


def ownership_claims(
    config: PoolConfig, snapshot: Snapshot, cluster: str
) -> tuple[Mapping[str, object], ...]:
    """Find full-name and digest claims even when drift hides inventory ownership."""
    expected_tag = cluster_tag(config.manager, cluster)
    names = {prefix + cluster for prefix in DNS_PREFIX.values()}
    claimed = []
    for record in snapshot.addresses:
        tags = record.get("tags")
        tagged = isinstance(tags, list) and any(
            isinstance(tag, Mapping) and tag.get("slug") == expected_tag for tag in tags
        )
        name = record.get("dns_name")
        if tagged or (isinstance(name, str) and name in names):
            claimed.append(record)
    return tuple(claimed)


def retained_selection(
    request: PairRequest,
    config: PoolConfig,
    snapshot: Snapshot,
    report: Mapping[str, object],
) -> Selection | None:
    """Require all raw ownership claims to resolve to one complete configured pair."""
    claims = ownership_claims(config, snapshot, request.cluster)
    if not claims:
        return None
    matches = [
        (block, pair)
        for block in report["blocks"]
        for pair in block["pairs"]
        if pair["clusterFqdn"] == request.cluster
    ]
    if len(matches) != 1 or len(claims) != len(ROLES):
        raise IpamError("Cluster has partial, duplicated, or conflicting VIP ownership")
    observed, pair = matches[0]
    block = next(item for item in config.blocks if item.name == observed["name"])
    network = prefix_identity(block, snapshot)
    if (
        not observed["ready"]
        or pair["state"] != PairState.ASSIGNED.value
        or {record.get("id") for record in claims}
        != {pair[role]["objectId"] for role in ROLES}
        or (request.network is not None and network.network != request.network)
    ):
        raise IpamError("Retained VIP ownership does not match the requested network")
    if request.api is not None:
        selected = explicit_pair(config, request, snapshot)
        if (selected.block, selected.slot) != (block.name, pair["slot"]):
            raise IpamError("Cluster already owns a different retained VIP pair")
    return Selection(block, network, pair, report, True)


def _select(request: PairRequest, config: PoolConfig, snapshot: Snapshot) -> Selection:
    """Prefer retained ownership, then select complete enabled capacity in order."""
    report = inspect_snapshot(config, snapshot).to_dict()
    retained = retained_selection(request, config, snapshot, report)
    if retained is not None:
        return retained
    supplied = (
        explicit_pair(config, request, snapshot) if request.api is not None else None
    )
    candidates = {
        block.name: prefix_identity(block, snapshot)
        for block in config.blocks
        if block.enabled and (supplied is None or block.name == supplied.block)
    }
    networks = {
        identity
        for identity in candidates.values()
        if request.network is None or identity.network == request.network
    }
    if len(networks) > 1:
        raise IpamError("Configured allocation network is ambiguous")
    if not networks:
        raise IpamError("No enabled configured network matches the request")
    network = networks.pop()
    for block, observed in zip(config.blocks, report["blocks"], strict=True):
        if not observed["ready"] or candidates.get(block.name) != network:
            continue
        for pair in observed["pairs"]:
            if supplied is not None and (block.name, pair["slot"]) != (
                supplied.block,
                supplied.slot,
            ):
                continue
            if pair["state"] == PairState.UNASSIGNED.value:
                return Selection(block, network, pair, report, False)
    raise IpamError(
        "No complete reserved VIP pair is available for the requested network"
    )


def _required_tags(
    config: PoolConfig, selected: Selection, request: PairRequest, snapshot: Snapshot
) -> str:
    """Permit creating only the full-owner tag after all fixed tags are present."""
    cluster_slug = cluster_tag(config.manager, request.cluster)
    required = set().union(
        *(
            address_tags(
                config.manager,
                selected.block,
                selected.pair["slot"],
                role,
                request.cluster,
            )
            for role in ROLES
        )
    )
    existing = {tag["slug"]: tag for tag in snapshot.tags}
    if any(
        slug not in existing or existing[slug].get("name") != slug
        for slug in required - {cluster_slug}
    ) or (
        cluster_slug in existing and existing[cluster_slug].get("name") != cluster_slug
    ):
        raise IpamError(
            "Allocation requires prepared fixed tags and canonical ownership tags"
        )
    return cluster_slug


def _document(
    request_document: Mapping[str, object],
    request: PairRequest,
    config: PoolConfig,
    selected: Selection,
    context: PipelineContext,
) -> dict[str, object]:
    """Build a publication-safe receipt and whole-input fingerprints."""
    endpoints = {
        role: {
            **selected.pair[role],
            "description": description(
                config.manager, selected.pair["slot"], role, request.cluster
            ),
        }
        for role in ROLES
    }
    completed = complete_request(
        request_document,
        selected.network.network,
        IPv4Interface(endpoints["api"]["address"]).ip,
        IPv4Interface(endpoints["ingress"]["address"]).ip,
    )
    return {
        "version": 1,
        "operation": "allocate",
        "outcome": AllocationOutcome.RECOVERY_REQUIRED.value,
        "clusterFqdn": request.cluster,
        "block": selected.block.name,
        "slot": selected.pair["slot"],
        **endpoints,
        "sourceCommit": context.source_commit,
        "pipelineId": context.pipeline_id,
        "jobId": context.job_id,
        "submittedInputSha256": fingerprint(request_document),
        "resolvedInputSha256": fingerprint(completed),
        "writes": 0,
        "before": selected.report,
        "after": selected.report,
        "phase": AllocationPhase.PREFLIGHT.value,
        "observationPhase": AllocationPhase.PREFLIGHT.value,
        "issues": [],
    }


class AllocationWriter(SnapshotWriter[AllocationReceipt]):
    """Retain safe allocation observations through the shared mutation lifecycle."""

    def receipt(self, document: Mapping[str, object]) -> AllocationReceipt:
        """Keep trusted configuration out of serialized evidence."""
        return AllocationReceipt(document, self.config)

    def failure(self) -> AllocationError:
        """Preserve the latest complete read without attempting to release a pair."""
        self.document["outcome"] = AllocationOutcome.RECOVERY_REQUIRED.value
        self.document["issues"] = [
            {
                "code": "allocation_incomplete",
                "message": "Reconcile the recorded pair IDs and ownership before continuing.",
            }
        ]
        return AllocationError(self.receipt(copy.deepcopy(self.document)))


def _verification_snapshot(config: PoolConfig, snapshot: Snapshot) -> Snapshot:
    """Keep trusted block claims while allowing independently appended capacity."""
    block_slugs = {block_tag(config.manager, item) for item in config.blocks}
    addresses = []
    for record in snapshot.addresses:
        if not isinstance(record, Mapping) or not isinstance(
            record.get("address"), str
        ):
            raise IpamError("Native VIP inventory contains malformed address metadata")
        try:
            address = ip_interface(record.get("address")).ip
            tags = slugs(record)
        except (ValueError, TypeError, IpamError):
            raise IpamError(
                "Native VIP inventory contains malformed address metadata"
            ) from None
        if (
            address.version == 4
            and any(
                item.start_address <= address <= item.end_address
                for item in config.blocks
            )
        ) or block_slugs.intersection(tags):
            addresses.append(record)
    return Snapshot(snapshot.prefixes, snapshot.ranges, tuple(addresses), snapshot.tags)


def _verify_observed(
    receipt: AllocationReceipt,
    snapshot: Snapshot,
    *,
    require_assignment: bool = True,
) -> VerifiedPair:
    """Validate exact receipt identity against trusted configuration and fresh state.

    :param receipt: Original allocation bound to trusted pool configuration.
    :param snapshot: Complete current provider observation.
    :param require_assignment: Require original ownership, or verify its absence.
    :returns: Exact original pair with independently verified current state.
    :raises IpamError: Pair identity, expected state or raw claims differ.
    """
    if not isinstance(require_assignment, bool):
        raise IpamError("Pair verification requires an ownership expectation")
    document, config = receipt.to_dict(), receipt.config
    cluster, block_name, slot = (
        document.get("clusterFqdn"),
        document.get("block"),
        document.get("slot"),
    )
    if not valid_fqdn(cluster) or not positive_integer(slot):
        raise IpamError("Allocation receipt has an invalid cluster or stable slot")
    blocks = [block for block in config.blocks if block.name == block_name]
    if len(blocks) != 1 or not blocks[0].first_slot <= slot <= blocks[0].last_slot:
        raise IpamError(
            "Allocation receipt does not identify a trusted configured pair"
        )
    block = blocks[0]
    # Later appended blocks need not rewrite old receipts. Preserve every record
    # inside trusted intervals or bearing their tags, and inspect raw claims globally.
    scoped = _verification_snapshot(config, snapshot)
    report = inspect_snapshot(config, scoped).to_dict()
    observed_block = next(
        item for item in report["blocks"] if item["name"] == block.name
    )
    pair = pair_from_report(report, block.name, slot)
    owner = pair["clusterFqdn"]
    expected_state = PairState.ASSIGNED if owner else PairState.UNASSIGNED
    if (
        not observed_block["ready"]
        or not isinstance(owner, str)
        or (bool(owner) and not valid_fqdn(owner))
        or pair["state"] != expected_state.value
        or (require_assignment and owner != cluster)
        or (not require_assignment and ownership_claims(config, snapshot, cluster))
    ):
        raise IpamError("Allocation receipt no longer has complete verified ownership")
    for offset, role in enumerate(ROLES):
        endpoint = document.get(role)
        expected_address = (
            str(block.start_address + (slot - block.first_slot) * 2 + offset) + "/32"
        )
        if (
            not isinstance(endpoint, Mapping)
            or not positive_integer(endpoint.get("objectId"))
            or endpoint
            != {
                "objectId": pair[role]["objectId"],
                "address": pair[role]["address"],
                "description": description(config.manager, slot, role, cluster),
            }
            or endpoint.get("address") != expected_address
            or pair[role]["description"]
            != description(config.manager, slot, role, owner)
        ):
            raise IpamError(
                "Allocation receipt endpoint IDs, addresses, or roles changed"
            )
    claims = ownership_claims(config, snapshot, owner) if owner else ()
    expected_claims = {pair[role]["objectId"] for role in ROLES} if owner else set()
    if (
        len(claims) != len(expected_claims)
        or {record.get("id") for record in claims} != expected_claims
    ):
        raise IpamError(
            "Allocation receipt has partial or duplicated raw ownership claims"
        )
    return VerifiedPair(
        {
            "version": 1,
            "clusterFqdn": cluster,
            "block": block.name,
            "slot": slot,
            **{role: pair[role] for role in ROLES},
        },
        network=IPv4Network(observed_block["prefix"]["prefix"]),
    )


def verify_pair(
    receipt: AllocationReceipt,
    client: Client,
    *,
    require_assignment: bool = True,
) -> VerifiedPair:
    """Perform fresh GET-only verification of trusted boundaries and exact pair IDs.

    :param receipt: Sanitized mapping bound to separately trusted configuration.
    :param client: Provider interface used only for independent full reads.
    :param require_assignment: Require the original owner, or zero original claims.
    :returns: Original pair identity with verified ownership or absence, preserving reuse.
    :raises IpamError: Receipt or live mapping is incomplete, changed, or ambiguous.
    """
    if not isinstance(receipt, AllocationReceipt) or not isinstance(
        receipt.config, PoolConfig
    ):
        raise IpamError(
            "Pair verification requires a receipt with trusted configuration"
        )
    try:
        return _verify_observed(
            receipt,
            read_snapshot(receipt.config, client),
            require_assignment=require_assignment,
        )
    except (KeyError, TypeError, ValueError):
        raise IpamError("Allocation receipt or native inventory is malformed") from None


def _assigned(receipt: AllocationReceipt, snapshot: Snapshot) -> bool:
    """Treat drift as a failed mutation postcondition without hiding provider reads."""
    try:
        _verify_observed(receipt, snapshot)
    except IpamError:
        return False
    return True


def ensure_pair(
    request: Mapping[str, object],
    config: PoolConfig,
    client: Client,
    context: PipelineContext,
    *,
    progress: Callable[[AllocationReceipt], None] | None = None,
    admit_create: Callable[[], None] | None = None,
    initial_snapshot: Snapshot | None = None,
) -> AllocationReceipt:
    """Retain an exact existing mapping or claim one complete reserved pair.

    :param request: Validated caller input; network and paired VIPs may be omitted.
    :param config: Reviewed blocks in allocation order, without a capacity limit.
    :param client: Explicit provider used under the pipeline allocation lock.
    :param context: Protected serialized pipeline identity verified by the adapter.
    :param progress: Persist sanitized checkpoints before and after mutations.
    :param admit_create: Check live node and bootstrap lease capacity under the
        same allocation lock, only for a new claim.
    :param initial_snapshot: Pool discovered under this allocation lock before any write.
    :returns: ASSIGNED or zero-write NO_OP with independent observations.
    :raises AllocationError: Uncertain ownership remains reserved for recovery.
    """
    if not isinstance(context, PipelineContext):
        raise IpamError("Allocation requires a verified pipeline context")
    context.validate(config.manager)
    parsed = parse_request(request)
    fingerprint(request)
    snapshot = (
        initial_snapshot
        if initial_snapshot is not None
        else read_snapshot(config, client)
    )
    selected = _select(parsed, config, snapshot)
    if not selected.retained and admit_create is not None:
        admit_create()
    cluster_slug = _required_tags(config, selected, parsed, snapshot)
    writer = AllocationWriter(
        config,
        client,
        _document(request, parsed, config, selected, context),
        progress,
        "after",
    )
    try:
        writer.checkpoint(AllocationPhase.PREFLIGHT.value)
        if not selected.retained:
            snapshot = _claim(writer, parsed, selected, cluster_slug, snapshot)
        writer.checkpoint(AllocationPhase.FINAL_READBACK.value)
        snapshot = read_snapshot(config, client)
        writer.checkpoint(AllocationPhase.FINAL_READBACK.value, snapshot)
        if prefix_identity(selected.block, snapshot) != selected.network:
            raise IpamError("Selected network identity changed during allocation")
        _verify_observed(writer.receipt(writer.document), snapshot)
        writer.document["outcome"] = (
            AllocationOutcome.NO_OP.value
            if selected.retained
            else AllocationOutcome.ASSIGNED.value
        )
        return writer.checkpoint(AllocationPhase.COMPLETE.value)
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


def _claim(
    writer: AllocationWriter,
    request: PairRequest,
    selected: Selection,
    cluster_slug: str,
    snapshot: Snapshot,
) -> Snapshot:
    """Create only missing ownership metadata and update both existing endpoints."""
    if cluster_slug not in tag_ids(snapshot):
        baseline = snapshot
        snapshot = writer.apply(
            "POST",
            TAGS,
            [{"name": cluster_slug, "slug": cluster_slug}],
            lambda observed: (
                any(
                    tag.get("slug") == cluster_slug and tag.get("name") == cluster_slug
                    for tag in observed.tags
                )
                and inspect_snapshot(writer.config, observed).to_dict()
                == selected.report
            ),
            phase=AllocationPhase.CREATE_CLUSTER_TAG.value,
            unchanged=lambda observed: observed == baseline,
        )
    payload = pair_documents(
        writer.config.manager,
        selected.block,
        selected.pair,
        prefix_scope(selected.block, snapshot)[1],
        tag_ids(snapshot),
        request.cluster,
    )
    baseline = snapshot
    return writer.apply(
        "PATCH",
        ADDRESSES,
        payload,
        lambda observed: _assigned(writer.receipt(writer.document), observed),
        phase=AllocationPhase.CLAIM_PAIR.value,
        unchanged=lambda observed: observed == baseline,
    )


class _RetirementWriter(SnapshotWriter[Evidence]):
    """Reuse single-send mutation and fresh read-back for assignment return."""

    def receipt(self, document: Mapping[str, object]) -> Evidence:
        return Evidence(document)

    def failure(self) -> IpamError:
        return IpamError("Assignment return requires reconciliation")


def never_started_absence(evidence: Mapping[str, object]) -> bool:
    """Recognize the separately authorized pre-installer absence proof.

    The native adapter still authenticates the successful destroy producer. This
    branch does not satisfy, alter or manufacture a full-destroy infrastructure ID.

    :param evidence: Native destroy observation bound to its original create.
    :returns: Whether every distinct early-absence requirement is explicit.
    """
    return (
        evidence.get("proofType") == "installer-never-started"
        and all(
            evidence.get(key) is True
            for key in (
                "originalNativeAuthorityVerified",
                "installerNeverStarted",
                "originalStateAbsent",
                "originalMetadataAbsent",
                "completeVMListRequired",
                "completeImageListRequired",
            )
        )
        and all(
            type(evidence.get(key)) is int and evidence[key] == 0
            for key in ("observedCandidateVMCount", "observedCandidateImageCount")
        )
        and type(evidence.get("originalPipelineId")) is int
        and evidence["originalPipelineId"] > 0
        and bool(evidence.get("originalSourceCommit"))
        and bool(evidence.get("originalSupervisorUID"))
        and "infrastructureID" not in evidence
    )


def absent_cluster_absence(evidence: Mapping[str, object]) -> bool:
    """Recognize the scheduled proof that a held pair's cluster no longer exists.

    scripts/lib/dangling_objects.py builds it for a dangling cluster's pair once
    no running lifecycle pipeline names the cluster, its Prism VMs, images,
    leases and retained state are gone, and its DNS names have no answer. It
    never carries an infrastructure ID or an original pipeline.

    :param evidence: Absence proof built by the protected reservation job.
    :returns: Whether every absence requirement is explicit.
    """
    return (
        evidence.get(AbsentClusterField.PROOF_TYPE) == ABSENT_CLUSTER_PROOF
        and all(evidence.get(key) is True for key in ABSENT_CLUSTER_ASSERTIONS)
        and all(
            type(evidence.get(key)) is int and evidence[key] == 0
            for key in ABSENT_CLUSTER_ZERO_COUNTS
        )
        and bool(evidence.get(AbsentClusterField.CLUSTER_FQDN))
        and AbsentClusterField.INFRASTRUCTURE_ID not in evidence
        and AbsentClusterField.ORIGINAL_PIPELINE not in evidence
    )


def _retirement_difference(
    expected: Iterable[Mapping[str, object]],
    observed: Iterable[Mapping[str, object]],
) -> str:
    """Describe native evidence drift with bounded IDs, not provider values."""
    before = {row["id"]: row for row in expected}
    after = {row["id"]: row for row in observed}
    changed = sorted(
        identifier
        for identifier in before.keys() | after.keys()
        if before.get(identifier) != after.get(identifier)
    )
    if changed:
        shown = ", ".join(map(str, changed[:RETIREMENT_DIAGNOSTIC_ID_LIMIT]))
        counts = []
        for identifier in changed[:RETIREMENT_DIAGNOSTIC_ID_LIMIT]:
            wanted = before.get(identifier, {}).get(TAGGED_ITEMS)
            seen = after.get(identifier, {}).get(TAGGED_ITEMS)
            if type(wanted) is int and type(seen) is int and wanted != seen:
                counts.append(f"{identifier} expected {wanted}, observed {seen}")
        message = f"{len(changed)} native objects differ. The first IDs are {shown}."
        if counts:
            message += " The tag reference counts differ for " + ", ".join(counts) + "."
        return message
    return "The same native objects were returned in a different order."


def _by_id(rows: Iterable[Mapping[str, object]]) -> dict[object, Mapping[str, object]]:
    """Compare native collections by identity, not by provider page order."""
    return {row["id"]: row for row in rows}


def _delete_unused_cluster_tag(
    writer: SnapshotWriter[Evidence],
    cluster_slug: str,
    observed: Snapshot,
    *,
    deadline: float | None,
    before_send: Callable[[], None] | None,
) -> Snapshot:
    """Delete the cluster ownership tag once no native object carries it.

    The tag is created by ``_claim`` for one cluster only. A tag still carrying
    objects is left in place; every other native object must stay unchanged.

    :returns: The fresh snapshot proving the tag is absent, or ``observed``.
    """
    owned = next(
        (tag for tag in observed.tags if tag.get("slug") == cluster_slug), None
    )
    if owned is None:
        return observed
    count = owned.get(TAGGED_ITEMS)
    if type(count) is not int or count != 0:
        return observed
    remaining = _by_id(tag for tag in observed.tags if tag["id"] != owned["id"])

    def absent(fresh: Snapshot) -> bool:
        """Verify only the owned tag disappeared."""
        return (
            not any(
                tag.get("id") == owned["id"] or tag.get("slug") == cluster_slug
                for tag in fresh.tags
            )
            and _by_id(fresh.tags) == remaining
            and fresh.prefixes == observed.prefixes
            and _by_id(fresh.ranges) == _by_id(observed.ranges)
            and _by_id(fresh.addresses) == _by_id(observed.addresses)
        )

    fresh = writer.apply(
        "DELETE",
        f"{TAGS}{owned['id']}/",
        None,
        absent,
        phase=CLUSTER_TAG_RETIREMENT_PHASE,
        unchanged=lambda current: current == observed,
        deadline=deadline,
        before_send=before_send,
    )
    writer.document["clusterTag"] = {
        "objectId": owned["id"],
        "slug": cluster_slug,
        "deleted": True,
    }
    return fresh


def retire_pair(
    request: Mapping[str, object],
    config: PoolConfig,
    client: Client,
    context: PipelineContext,
    deletion_evidence: Mapping[str, object],
    *,
    progress: Callable[[Evidence], None] | None = None,
    deadline: float | None = None,
    before_send: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Return only the selected assignment after complete provider deletion.

    The native adapter verifies the successful original destroy job and DNS
    dependency before calling this function inside the shared allocation lock.
    Reserved address objects, ranges and other assignments are never removed.

    :param progress: Persist the selected assignment before and after the write.
    :param before_send: Optional fresh proof required for the first send and retry.
    :param deadline: Optional monotonic deadline for all sends and retries.
    """
    context.validate(config.manager)
    parsed = parse_request(request)
    complete = not (
        deletion_evidence.get("allInstallerOwnedResourceKindsVerified") is not True
        or not {"vm", "rhcos-image"}.issubset(
            deletion_evidence.get("verifiedResourceKinds", ())
        )
        or deletion_evidence.get("observedOwnedVMCount") != 0
        or deletion_evidence.get("observedOwnedImageCount") != 0
        or not deletion_evidence.get("infrastructureID")
    )
    if (
        not complete
        and not never_started_absence(deletion_evidence)
        and not absent_cluster_absence(deletion_evidence)
    ):
        raise IpamError("Assignment return requires complete original-resource absence")
    if absent_cluster_absence(deletion_evidence) and (
        deletion_evidence[AbsentClusterField.CLUSTER_FQDN] != parsed.cluster
    ):
        raise IpamError("Absent-cluster proof names a different cluster")
    snapshot = read_snapshot(config, client)
    report = inspect_snapshot(config, snapshot).to_dict()
    selected = retained_selection(parsed, config, snapshot, report)
    result: dict[str, object] = {
        "status": "passed",
        "outcome": AllocationOutcome.NO_OP.value,
        "clusterFqdn": parsed.cluster,
        "sourceCommit": context.source_commit,
        "pipelineId": context.pipeline_id,
        "jobId": context.job_id,
        "writes": 0,
        "before": report,
        "after": report,
    }
    checkpoint = {
        **result,
        "status": "failed",
        "outcome": AllocationOutcome.RECOVERY_REQUIRED.value,
    }
    writer = _RetirementWriter(config, client, checkpoint, progress, "after")

    def finish(observed: Snapshot) -> dict[str, object]:
        """Complete tag cleanup after a verified return or an interrupted one."""
        observed = _delete_unused_cluster_tag(
            writer,
            cluster_tag(config.manager, parsed.cluster),
            observed,
            deadline=deadline,
            before_send=before_send,
        )
        if writer.writes:
            result.update(
                outcome=AllocationOutcome.RETIRED.value,
                writes=writer.writes,
                after=inspect_snapshot(config, observed).to_dict(),
            )
        if "clusterTag" in writer.document:
            result["clusterTag"] = writer.document["clusterTag"]
        return result

    if selected is None:
        return finish(snapshot)
    ids = {selected.pair[role]["objectId"] for role in ROLES}
    payload = pair_documents(
        config.manager,
        selected.block,
        selected.pair,
        prefix_scope(selected.block, snapshot)[1],
        tag_ids(snapshot),
    )

    deltas = Counter(tag_id for item in payload for tag_id in item["tags"])
    deltas.subtract(
        tag["id"]
        for item in snapshot.addresses
        if item["id"] in ids
        for tag in item["tags"]
    )
    expected_tags = []
    for tag in snapshot.tags:
        delta = deltas[tag["id"]]
        if delta:
            count = tag.get(TAGGED_ITEMS)
            if type(count) is not int or count < max(0, -delta):
                raise IpamError(
                    "Assignment return requires valid native tag reference counts"
                )
            tag = {**tag, TAGGED_ITEMS: count + delta}
        expected_tags.append(tag)

    def returned(observed: Snapshot) -> bool:
        """Verify placeholders and report failed native invariants."""
        current = inspect_snapshot(config, observed).to_dict()
        pair = pair_from_report(current, selected.block.name, selected.pair["slot"])
        checks = (
            (
                not ownership_claims(config, observed, parsed.cluster),
                "owner_present",
                "NetBox still shows ownership for the selected cluster.",
            ),
            (
                pair["state"] == PairState.UNASSIGNED.value,
                "pair_not_unassigned",
                "The selected pair is not unassigned.",
            ),
            (
                all(
                    pair[role]["objectId"] == selected.pair[role]["objectId"]
                    for role in ROLES
                ),
                "pair_identity_changed",
                "The selected pair returned different native object IDs.",
            ),
            (
                all(
                    type(tag.get(TAGGED_ITEMS)) is int
                    for tag in observed.tags
                    if deltas[tag["id"]]
                ),
                "tag_count_invalid",
                "A changed tag has no integer native reference count.",
            ),
            (
                all(block["ready"] for block in current["blocks"] if block["enabled"]),
                "pool_not_ready",
                "An enabled block no longer passes the pool readiness checks.",
            ),
        )
        failures = [
            issue("vip_retirement_" + code, message, selected.block.name, pair["slot"])
            for passed, code, message in checks
            if not passed
        ]
        collections = (
            ("prefixes", snapshot.prefixes, observed.prefixes),
            ("ranges", snapshot.ranges, observed.ranges),
            ("tags", tuple(expected_tags), observed.tags),
            (
                "addresses",
                {
                    item["id"]: item
                    for item in snapshot.addresses
                    if item["id"] not in ids
                },
                {
                    item["id"]: item
                    for item in observed.addresses
                    if item["id"] not in ids
                },
            ),
        )
        for kind, expected, actual in collections:
            if expected == actual:
                continue
            left = expected.values() if isinstance(expected, Mapping) else expected
            right = actual.values() if isinstance(actual, Mapping) else actual
            failures.append(
                issue(
                    f"vip_retirement_{kind}_changed",
                    _retirement_difference(left, right),
                    selected.block.name,
                    pair["slot"],
                )
            )
        if failures:
            writer.document["issues"] = failures
            writer.checkpoint(RETIREMENT_PHASE)
        return not failures

    def unchanged_for_retry(current: Snapshot) -> bool:
        """Keep the retry checkpoint free of issues from the previous read."""
        if current != snapshot:
            return False
        writer.document.pop("issues", None)
        return True

    observed = writer.apply(
        "PATCH",
        ADDRESSES,
        payload,
        returned,
        phase=RETIREMENT_PHASE,
        unchanged=unchanged_for_retry,
        deadline=deadline,
        before_send=before_send,
    )
    return finish(observed)


def sweep_cluster_tag(
    config: PoolConfig,
    client: Client,
    context: PipelineContext,
    slug: str,
    *,
    deadline: float,
    progress: Callable[[Evidence], None] | None = None,
) -> dict[str, object]:
    """Delete one cluster ownership tag that no native object carries any more.

    A job stopped between returning a pair and deleting its tag can leave a
    tag without a pair. The scheduled collector calls this inside the shared
    allocation lock for any such tag that a retirement retry has yet to remove.

    :param slug: Planned cluster tag slug.
    :param deadline: Absolute monotonic deadline for the DELETE send.
    :param progress: Optional durable checkpoint before and after the send.
    :returns: Receipt naming the deleted tag, or NO_OP when it is already absent.
    :raises IpamError: The slug or the native tag is not this manager's cluster
        tag, or the tag still carries native objects.
    """
    context.validate(config.manager)
    if not is_cluster_tag(config.manager, {"slug": slug, "name": slug}):
        raise IpamError("Sweep target is not a cluster ownership tag")
    snapshot = read_snapshot(config, client)
    result: dict[str, object] = {
        "status": "passed",
        "outcome": AllocationOutcome.NO_OP.value,
        "clusterTag": {"slug": slug, "deleted": False},
        "sourceCommit": context.source_commit,
        "pipelineId": context.pipeline_id,
        "jobId": context.job_id,
        "writes": 0,
    }
    owned = next((tag for tag in snapshot.tags if tag.get("slug") == slug), None)
    if owned is None:
        return result
    if not is_cluster_tag(config.manager, owned):
        raise IpamError("Sweep target is not a cluster ownership tag")
    count = owned.get(TAGGED_ITEMS)
    if type(count) is not int or count != 0:
        raise IpamError("Cluster ownership tag still carries native objects")
    checkpoint = {
        **result,
        "status": "failed",
        "outcome": AllocationOutcome.RECOVERY_REQUIRED.value,
    }
    writer = _RetirementWriter(config, client, checkpoint, progress, "after")
    _delete_unused_cluster_tag(
        writer, slug, snapshot, deadline=deadline, before_send=None
    )
    result.update(
        outcome=AllocationOutcome.RETIRED.value,
        writes=writer.writes,
        clusterTag=writer.document["clusterTag"],
    )
    return result
