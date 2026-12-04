"""Qualify run-owned VIP claims and restore only their proven reservation state.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import copy
import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum, StrEnum
from typing import Final, Literal, TypedDict, TypeGuard

from scripts.lib.ipam.allocation import (
    ensure_pair,
    ownership_claims,
    retained_selection,
    verify_pair,
)
from scripts.lib.ipam.configuration import positive_integer
from scripts.lib.ipam.inventory import (
    Snapshot,
    inspect_snapshot,
    prefix_scope,
    read_snapshot,
)
from scripts.lib.ipam.models import (
    AllocationError,
    AllocationOutcome,
    AllocationReceipt,
    Client,
    Evidence,
    IpamError,
    PairState,
    PipelineContext,
    PoolConfig,
    interruption,
)
from scripts.lib.ipam.mutation import SnapshotWriter
from scripts.lib.ipam.ownership import (
    ADDRESSES,
    ROLES,
    TAGGED_ITEMS,
    TAGS,
    cluster_tag,
    description,
    pair_documents,
    valid_fqdn,
)
from scripts.lib.ipam.selection import pair_from_report, parse_request, tag_ids
from scripts.lib.smoke.smoke_journal import SmokeJournal, encode_document

IDENTITY_FIELDS: Final = ("sourceCommit", "pipelineId", "jobId")
SELECTION_FIELDS: Final = ("runFqdn", "block", "slot", *ROLES)
JOURNAL_FIELDS: Final = frozenset(
    (
        "version",
        "operation",
        *IDENTITY_FIELDS,
        *SELECTION_FIELDS,
        "baseline",
        "allocation",
        "tagInitiallyAbsent",
        "runTag",
        "phase",
    )
)
FAILURES: Final = (
    IpamError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    StopIteration,
    AttributeError,
)


class SmokeOutcome(str, Enum):
    """Distinguish completed qualification, restoration, and unproven recovery."""

    PASSED = "PASSED"
    RESTORED = "RESTORED"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


class SmokePhase(StrEnum):
    """Name durable claim and restoration phases without implying a process kill."""

    BASELINE = "baseline"
    CLAIM = "claim"
    INTERRUPTED = "interrupted"
    RESTORE_PAIR = "restore-pair"
    DELETE_TAG = "delete-tag"
    COMPLETE = "complete"


class SmokeCluster(TypedDict):
    """Identify the cluster for a temporary IPAM reservation."""

    name: str
    baseDomain: str


class SmokeRequest(TypedDict):
    """Caller-shaped allocation request for one smoke identity."""

    cluster: SmokeCluster
    MACHINE_NETWORK_CIDR: str


class RunEndpoint(TypedDict):
    """Identify a native reservation by its object ID, address and ownership text."""

    objectId: int
    address: str
    description: str


class RunTag(TypedDict):
    """Record the immutable ID and project-scoped identity of the created tag."""

    objectId: int
    slug: str
    name: str


class RunIdentity(TypedDict):
    """Immutable GitLab coordinates of the protected IPAM writer."""

    sourceCommit: str
    pipelineId: str
    jobId: str


class SmokeStage(RunIdentity):
    """Persist the selected pair, original provider evidence and current recovery phase."""

    version: Literal[1]
    operation: Literal["smoke-recovery"]
    runFqdn: str
    block: str
    slot: int
    api: RunEndpoint
    ingress: RunEndpoint
    baseline: Mapping[str, object]
    allocation: Mapping[str, object] | None
    tagInitiallyAbsent: Literal[True]
    runTag: RunTag | None
    phase: SmokePhase


def _run_endpoint(value: object) -> TypeGuard[RunEndpoint]:
    """Recognize the complete native reservation consumed by smoke recovery.

    :param value: Endpoint from an inventory or persisted journal.
    :returns: Whether it carries a positive ID, address and ownership description.
    """
    return (
        isinstance(value, dict)
        and positive_integer(value.get("objectId"))
        and isinstance(value.get("address"), str)
        and isinstance(value.get("description"), str)
    )


@dataclass(frozen=True, slots=True)
class SmokeReceipt(Evidence):
    """Expose sanitized qualification evidence and truthful cleanup observations."""


class SmokeError(IpamError):
    """Retain the exact run identity when qualification or restoration fails."""

    def __init__(self, receipt: SmokeReceipt) -> None:
        """Attach evidence without retaining provider exception text."""
        super().__init__("RECOVERY_REQUIRED: inspect the recorded smoke run and pair")
        self.receipt = receipt


def _identity(context: PipelineContext) -> RunIdentity:
    """Render the verified execution identity stored with the journal.

    :param context: Protected pipeline and job that own this request.
    :returns: Immutable commit, pipeline and job IDs in their persisted fields.
    """
    return {
        "sourceCommit": context.source_commit,
        "pipelineId": context.pipeline_id,
        "jobId": context.job_id,
    }


def _run_name(manager: str, context: PipelineContext) -> str:
    """Build a bounded DNS label from configured ownership and native run identity."""
    suffix = "-smoke-" + context.pipeline_id + "-" + context.job_id
    if len(suffix) >= 63:
        suffix = (
            "-smoke-"
            + hashlib.sha256(encode_document(_identity(context))).hexdigest()[:24]
        )
    return manager[: 63 - len(suffix)].rstrip("-") + suffix


def _selection(document: Mapping[str, object]) -> dict[str, object]:
    """Copy the exact recorded owner, stable slot, and native endpoint identities."""
    return {key: copy.deepcopy(document[key]) for key in SELECTION_FIELDS}


def _assigned_inventory(stage: Mapping[str, object]) -> dict[str, object]:
    """Describe the sole allowed inventory change from one reserved baseline."""
    report = copy.deepcopy(stage["baseline"])
    block = next(item for item in report["blocks"] if item["name"] == stage["block"])
    pair = pair_from_report(report, stage["block"], stage["slot"])
    pair["clusterFqdn"] = stage["runFqdn"]
    pair["state"] = PairState.ASSIGNED.value
    block["assignedPairs"] += 1
    block["unassignedPairs"] -= 1
    for role in ROLES:
        pair[role]["description"] = description(
            report["manager"], stage["slot"], role, stage["runFqdn"]
        )
    return report


def _prepare(
    config: PoolConfig,
    seed_specs: Sequence[Mapping[str, object]],
    client: Client,
    context: PipelineContext,
) -> tuple[SmokeRequest, SmokeStage]:
    """Choose an unassigned pair in the same network as a retained seed.

    :param config: Pool configuration that owns the reservations.
    :param seed_specs: Existing clusters whose VIP pairs must be preserved.
    :param client: NetBox reader for current reservations, claims and tags.
    :param context: Protected writer identity embedded in the new journal.
    :returns: The temporary allocation request and its pre-allocation journal.
    :raises IpamError: The seed ownership, available capacity or baseline cannot be verified.
    """
    if not isinstance(context, PipelineContext):
        raise IpamError("Smoke requires a verified protected pipeline context")
    context.validate(config.manager)
    if not seed_specs:
        raise IpamError("Smoke requires configured seed domain and machine network")
    snapshot = read_snapshot(config, client)
    baseline = inspect_snapshot(config, snapshot).to_dict()
    if baseline["issues"]:
        raise IpamError("Smoke requires a complete pool without inventory drift")
    networks: dict[str, str] = {}
    protected_ids = set()
    for document in seed_specs:
        request = parse_request(document)
        retained = retained_selection(request, config, snapshot, baseline)
        if retained is None:
            raise IpamError("Smoke seed mapping is not independently retained")
        protected_ids.update(retained.pair[role]["objectId"] for role in ROLES)
        networks.setdefault(
            str(retained.network.network), request.cluster.split(".", 1)[1]
        )
    for block, observed in zip(config.blocks, baseline["blocks"], strict=True):
        network = str(prefix_scope(block, snapshot)[0])
        if not block.enabled or not observed["ready"] or network not in networks:
            continue
        for pair in observed["pairs"]:
            if pair["state"] != PairState.UNASSIGNED.value or any(
                pair[role]["objectId"] in protected_ids for role in ROLES
            ):
                continue
            name = _run_name(config.manager, context)
            request: SmokeRequest = {
                "cluster": {"name": name, "baseDomain": networks[network]},
                "MACHINE_NETWORK_CIDR": network,
            }
            fqdn = parse_request(request).cluster
            if ownership_claims(config, snapshot, fqdn) or cluster_tag(
                config.manager, fqdn
            ) in tag_ids(snapshot):
                raise IpamError(
                    "Smoke run identity already exists; recover its journal first"
                )
            api, ingress, slot = pair["api"], pair["ingress"], pair["slot"]
            if not (
                _run_endpoint(api) and _run_endpoint(ingress) and positive_integer(slot)
            ):
                raise IpamError("Smoke baseline is missing its reserved pair identity")
            return request, {
                "version": 1,
                "operation": "smoke-recovery",
                **_identity(context),
                "runFqdn": fqdn,
                "block": block.name,
                "slot": slot,
                "api": copy.deepcopy(api),
                "ingress": copy.deepcopy(ingress),
                "baseline": baseline,
                "allocation": None,
                "tagInitiallyAbsent": True,
                "runTag": None,
                "phase": SmokePhase.BASELINE,
            }
    raise IpamError(
        "Smoke has no complete unassigned pair in a configured seed network"
    )


def _record_tag(stage: SmokeStage, config: PoolConfig, client: Client) -> None:
    """Capture a newly created run tag's exact native identity independently."""
    slug = cluster_tag(config.manager, stage["runFqdn"])
    matches = [tag for tag in client.collection(TAGS) if tag.get("slug") == slug]
    if len(matches) > 1:
        raise IpamError("Smoke run tag has ambiguous native identity")
    if matches:
        tag = matches[0]
        identifier = tag.get("id")
        if not positive_integer(identifier) or tag.get("name") != slug:
            raise IpamError("Smoke run tag identity changed")
        recorded: RunTag = {"objectId": identifier, "slug": slug, "name": slug}
        if stage["runTag"] is not None and stage["runTag"] != recorded:
            raise IpamError("Smoke run tag identity changed")
        stage["runTag"] = recorded


def _validate_stage(
    stage: Mapping[str, object], config: PoolConfig, context: PipelineContext
) -> SmokeStage:
    """
    Bind cleanup authority to the recorded same-job baseline and exact pair.

    :param stage: Journal read back from storage or just produced by preparation.
    :param config: Pool whose manager must own the original reservations.
    :param context: Protected writer whose identity must match the journal.
    :returns: The typed journal authorized for this recovery.
    :raises IpamError: The run, reserved pair, allocation or tag differs from the baseline.
    """
    if not isinstance(context, PipelineContext):
        raise IpamError("Smoke recovery requires a verified pipeline context")
    context.validate(config.manager)
    fqdn, block, slot = stage.get("runFqdn"), stage.get("block"), stage.get("slot")
    baseline, phase = stage.get("baseline"), stage.get("phase")
    if (
        stage.keys() != JOURNAL_FIELDS
        or type(stage["version"]) is not int
        or stage["version"] != 1
        or stage["operation"] != "smoke-recovery"
        or any(stage[key] != value for key, value in _identity(context).items())
        or stage["tagInitiallyAbsent"] is not True
        or not isinstance(phase, str)
        or phase not in (SmokePhase.BASELINE, SmokePhase.CLAIM, SmokePhase.INTERRUPTED)
        or not valid_fqdn(fqdn)
        or fqdn.split(".", 1)[0] != _run_name(config.manager, context)
        or not isinstance(block, str)
        or not isinstance(baseline, Mapping)
        or baseline.get("manager") != config.manager
        or baseline.get("issues") != []
        or not positive_integer(slot)
    ):
        raise IpamError("Smoke recovery journal does not match this protected run")
    pair = pair_from_report(baseline, block, slot)
    api, ingress = stage["api"], stage["ingress"]
    if (
        pair["state"] != PairState.UNASSIGNED.value
        or pair["clusterFqdn"]
        or not _run_endpoint(api)
        or not _run_endpoint(ingress)
        or api != pair["api"]
        or ingress != pair["ingress"]
    ):
        raise IpamError("Smoke recovery baseline is not the recorded reserved pair")

    allocation = stage["allocation"]
    if allocation is not None:
        expected = pair_from_report(
            _assigned_inventory(stage), stage["block"], stage["slot"]
        )
        if (
            not isinstance(allocation, Mapping)
            or allocation.get("clusterFqdn") != stage["runFqdn"]
            or allocation.get("block") != stage["block"]
            or allocation.get("slot") != stage["slot"]
            or any(allocation.get(key) != stage[key] for key in IDENTITY_FIELDS)
            or allocation.get("before") != stage["baseline"]
            or any(allocation.get(role) != expected[role] for role in ROLES)
            or type(allocation.get("writes")) is not int
            or allocation["writes"] < 0
        ):
            raise IpamError(
                "Smoke recovery allocation identity differs from its journal"
            )
    tag = stage["runTag"]
    recorded_tag: RunTag | None = None
    if tag is not None and (
        not isinstance(tag, Mapping)
        or tag.keys() != {"objectId", "name", "slug"}
        or not positive_integer(tag["objectId"])
        or tag["name"] != tag["slug"]
        or tag["slug"] != cluster_tag(config.manager, stage["runFqdn"])
        or not isinstance(allocation, Mapping)
        or allocation["writes"] < 1
    ):
        raise IpamError("Smoke recovery run tag is not the recorded native object")

    if tag is not None:
        recorded_tag = {
            "objectId": tag["objectId"],
            "name": tag["name"],
            "slug": tag["slug"],
        }
    return {
        "version": 1,
        "operation": "smoke-recovery",
        **_identity(context),
        "runFqdn": fqdn,
        "block": block,
        "slot": slot,
        "api": api,
        "ingress": ingress,
        "baseline": baseline,
        "allocation": allocation,
        "tagInitiallyAbsent": True,
        "runTag": recorded_tag,
        "phase": SmokePhase(phase),
    }


def cleanup_status(
    config: PoolConfig, client: Client, stage: Mapping[str, object]
) -> dict[str, object]:
    """Independently report remaining run claims without pretending failed reads passed."""
    if not valid_fqdn(stage.get("runFqdn")) or any(
        not isinstance(stage.get(role), Mapping)
        or not positive_integer(stage[role].get("objectId"))
        for role in ROLES
    ):
        return {"complete": False, "remainingResources": []}
    slug = cluster_tag(config.manager, stage["runFqdn"])
    try:
        snapshot = read_snapshot(config, client)
        report = inspect_snapshot(config, snapshot).to_dict()
        claims = ownership_claims(config, snapshot, stage["runFqdn"])
        resources = [f"netbox:ip-address:{record['id']}" for record in claims]
        resources.extend(
            f"netbox:tag:{tag['id']}"
            for tag in snapshot.tags
            if tag.get("slug") == slug
            or (
                isinstance(stage.get("runTag"), Mapping)
                and tag.get("id") == stage["runTag"].get("objectId")
            )
        )
        return {
            "complete": report == stage["baseline"] and not resources,
            "remainingResources": resources,
        }
    except FAILURES:
        return {
            "complete": False,
            "remainingResources": [
                *(f"netbox:ip-address:{stage[role]['objectId']}" for role in ROLES),
                "netbox:tag:" + slug,
            ],
        }


def _tag_detail(client: Client, tag: Mapping[str, object], count: int) -> None:
    """Require native global reference count and exact tag identity before cleanup."""
    observed = client.request("GET", f"{TAGS}{tag['objectId']}/").data
    if (
        not isinstance(observed, Mapping)
        or not positive_integer(observed.get("id"))
        or observed.get("id") != tag["objectId"]
        or observed.get("slug") != tag["slug"]
        or observed.get("name") != tag["name"]
        or type(observed.get(TAGGED_ITEMS)) is not int
        or observed[TAGGED_ITEMS] != count
    ):
        raise IpamError("Smoke run tag identity or global reference count is unproven")


class RestorationWriter(SnapshotWriter[SmokeReceipt]):
    """Restore one run's exact placeholders through the shared mutation lifecycle."""

    def receipt(self, document: Mapping[str, object]) -> SmokeReceipt:
        """Detach restoration evidence from subsequent checkpoints."""
        return SmokeReceipt(document)

    def failure(self) -> SmokeError:
        """Retain the last complete restoration observation."""
        return SmokeError(self.receipt(self.document))


def _restore(
    stage: SmokeStage,
    config: PoolConfig,
    client: Client,
    progress: Callable[[SmokeReceipt], None] | None,
    *,
    before_write: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Restore complete owned pairs or unused run tags; reject every mixed state."""
    snapshot = read_snapshot(config, client)
    before = inspect_snapshot(config, snapshot).to_dict()
    assigned = _assigned_inventory(stage)
    if before not in (stage["baseline"], assigned):
        raise IpamError("Smoke recovery observed foreign, mixed, or changed inventory")
    tag = stage["runTag"]
    tags = [
        item
        for item in snapshot.tags
        if item.get("slug") == cluster_tag(config.manager, stage["runFqdn"])
        or (tag is not None and item.get("id") == tag["objectId"])
    ]
    if tags and (
        tag is None
        or len(tags) != 1
        or tags[0].get("id") != tag["objectId"]
        or tags[0].get("slug") != tag["slug"]
        or tags[0].get("name") != tag["name"]
    ):
        raise IpamError("Smoke recovery cannot adopt an unrecorded run tag")
    if before == assigned and (not tags or not stage["allocation"]):
        raise IpamError("Smoke recovery assignment lacks its recorded run tag")
    if tags:
        _tag_detail(client, tag, len(ROLES) if before == assigned else 0)
    if before_write is not None:
        before_write()
    document = {
        **_selection(stage),
        "before": before,
        "after": before,
        "writes": 0,
        "tag": None,
    }
    writer = RestorationWriter(config, client, document, progress, "after")
    try:
        return _restore_records(
            writer, stage, snapshot, before == assigned, tag if tags else None
        )
    except (*FAILURES, KeyboardInterrupt, SystemExit) as error:
        raise writer.failure() from interruption(error)


def _restore_records(
    writer: RestorationWriter,
    stage: Mapping[str, object],
    snapshot: Snapshot,
    assigned: bool,
    tag: Mapping[str, object] | None,
) -> dict[str, object]:
    """Keep all cleanup mutations behind the shared checkpointed write owner."""
    config, client = writer.config, writer.client
    if assigned:
        block = next(item for item in config.blocks if item.name == stage["block"])
        payload = pair_documents(
            config.manager,
            block,
            stage,
            prefix_scope(block, snapshot)[1],
            tag_ids(snapshot),
        )
        snapshot = writer.apply(
            "PATCH",
            ADDRESSES,
            payload,
            lambda observed: (
                inspect_snapshot(config, observed).to_dict() == stage["baseline"]
            ),
            phase=SmokePhase.RESTORE_PAIR.value,
        )
    if tag is not None:
        _tag_detail(client, tag, 0)
        writer.document["tag"] = {
            **tag,
            "created": True,
            "referenceCount": 0,
            "absent": False,
        }
        snapshot = writer.apply(
            "DELETE",
            f"{TAGS}{tag['objectId']}/",
            None,
            lambda observed: (
                not any(
                    item.get("id") == tag["objectId"] or item.get("slug") == tag["slug"]
                    for item in observed.tags
                )
                and inspect_snapshot(config, observed).to_dict() == stage["baseline"]
            ),
            phase=SmokePhase.DELETE_TAG.value,
        )
        writer.document["tag"]["absent"] = True
    writer.checkpoint(SmokePhase.COMPLETE.value, snapshot)
    return writer.receipt(writer.document).to_dict()


def recover_smoke(
    config: PoolConfig,
    client: Client,
    context: PipelineContext,
    *,
    journal: SmokeJournal,
    progress: Callable[[SmokeReceipt], None] | None = None,
) -> SmokeReceipt:
    """Read the persisted same-job authority and restore only the recorded smoke run.

    :param config: Pool whose baseline must be restored.
    :param client: NetBox connection used for fresh provider read-back.
    :param context: Protected writer identity bound to the journal.
    :param journal: Durable claim baseline and exact object identities.
    :param progress: Persist each restoration checkpoint before its next mutation.
    :returns: Independent restoration and native run-tag removal evidence.
    :raises SmokeError: Changed ownership or incomplete cleanup remains inspectable.
    """
    raw_stage, digest = journal.load()
    result = {
        "version": 1,
        "operation": "recover-smoke",
        "outcome": SmokeOutcome.RECOVERY_REQUIRED.value,
        **{key: raw_stage.get(key) for key in (*IDENTITY_FIELDS, *SELECTION_FIELDS)},
        "journalSha256": digest,
        "freshClient": False,
        "issues": [],
        "cleanup": {"complete": False, "remainingResources": []},
    }
    stage: SmokeStage | None = None
    try:
        stage = _validate_stage(raw_stage, config, context)
        result["restoration"] = _restore(stage, config, client, progress)
        result["cleanup"] = cleanup_status(config, client, stage)
        if result["cleanup"]["complete"] is not True:
            raise IpamError("Smoke restoration does not match the complete baseline")
        result["outcome"] = SmokeOutcome.RESTORED.value
        return SmokeReceipt(result)
    except (*FAILURES, KeyboardInterrupt, SystemExit) as failure:
        if isinstance(failure, SmokeError):
            result["restoration"] = failure.receipt.to_dict()
        result["cleanup"] = (
            cleanup_status(config, client, stage)
            if stage is not None
            else {"complete": False, "remainingResources": []}
        )
        result["issues"] = [
            {
                "code": "recovery_incomplete",
                "message": "Reconcile the recorded run owner and pair before retrying cleanup.",
            }
        ]
        raise SmokeError(SmokeReceipt(result)) from interruption(failure)


def _claim(
    request: Mapping[str, object],
    config: PoolConfig,
    client: Client,
    context: PipelineContext,
    stage: SmokeStage,
    journal: SmokeJournal,
    progress: Callable[[AllocationReceipt], None],
    *,
    interrupt: bool,
) -> AllocationReceipt:
    """Persist real allocation observations before injecting one controlled interruption."""
    interrupted = False

    def checkpoint(receipt: AllocationReceipt) -> None:
        """Make the exact baseline and observed tag durable before another write."""
        nonlocal interrupted
        document = receipt.to_dict()
        stage["allocation"] = document
        stage["phase"] = SmokePhase.CLAIM
        if stage["runTag"] is None and document["writes"]:
            _record_tag(stage, config, client)
        should_interrupt = (
            interrupt
            and not interrupted
            and document["after"] == _assigned_inventory(stage)
        )
        if should_interrupt:
            stage["phase"] = SmokePhase.INTERRUPTED
        journal.save(stage)
        progress(receipt)
        if should_interrupt:
            interrupted = True
            raise OSError("Controlled smoke interruption after persisted read-back")

    try:
        receipt = ensure_pair(request, config, client, context, progress=checkpoint)
    except AllocationError as failure:
        stage["allocation"] = failure.receipt.to_dict()
        if stage["runTag"] is None:
            _record_tag(stage, config, client)
        journal.save(stage)
        progress(failure.receipt)
        if not interrupted:
            raise
        return failure.receipt
    if interrupt:
        raise IpamError("Controlled smoke interruption was not exercised")
    verify_pair(receipt, client)
    return receipt


def interrupt_smoke_claim(
    request: Mapping[str, object],
    config: PoolConfig,
    client: Client,
    context: PipelineContext,
    *,
    stage: SmokeStage,
    journal: SmokeJournal,
    progress: Callable[[AllocationReceipt], None] | None = None,
) -> dict[str, object]:
    """Persist and independently verify the interrupted claim before a worker exits.

    The same claim algorithm supplies both same-process and killed-worker proof.
    A caller may terminate only after this complete journal has been read back.
    """
    _validate_stage(stage, config, context)
    interrupted = _claim(
        request,
        config,
        client,
        context,
        stage,
        journal,
        progress or (lambda receipt: None),
        interrupt=True,
    ).to_dict()
    persisted, digest = journal.load()
    if persisted != stage or persisted["allocation"] != interrupted:
        raise IpamError(
            "Interrupted smoke claim differs from persisted recovery evidence"
        )
    return {
        "claim": interrupted,
        "journal": persisted,
        "journalSha256": digest,
        "persisted": True,
    }


def run_smoke(
    config: PoolConfig,
    seed_specs: Sequence[Mapping[str, object]],
    client: Client,
    context: PipelineContext,
    *,
    journal: SmokeJournal,
    client_factory: Callable[[], Client],
    progress: Callable[[SmokeReceipt], None] | None = None,
    interruption_backend: Callable[
        [Mapping[str, object], dict[str, object], SmokeJournal],
        tuple[dict[str, object], dict[str, object]],
    ]
    | None = None,
    before_failure_recovery: Callable[[], None] | None = None,
) -> SmokeReceipt:
    """Qualify allocation, zero-write retention, and controlled same-job recovery.

    :param seed_specs: Existing explicit mappings supplying approved domain/network.
    :param client_factory: Construct a distinct transport for persisted-claim recovery.
    :param journal: Atomic recovery authority established before the first write.
    :param progress: Persist publication-safe checkpoints for interruption evidence.
    :returns: A complete receipt only after exact baseline restoration.
    :raises SmokeError: Qualification failed, with truthful remaining resource state.
    """
    request, stage = _prepare(config, seed_specs, client, context)
    journal.save(stage)
    result: dict[str, object] = {
        "version": 1,
        "operation": "smoke",
        "outcome": SmokeOutcome.RECOVERY_REQUIRED.value,
        **_identity(context),
        **_selection(stage),
        "baseline": copy.deepcopy(stage["baseline"]),
        "cleanup": {"complete": True, "remainingResources": []},
        "issues": [],
    }

    def checkpoint() -> None:
        """Publish detached evidence without changing the claim journal."""
        if progress is not None:
            progress(SmokeReceipt(copy.deepcopy(result)))

    def claim_progress(receipt: AllocationReceipt) -> None:
        """Retain the newest allocation evidence before its next possible mutation."""
        result["currentAllocation"] = receipt.to_dict()
        result["cleanup"] = {
            "complete": False,
            "remainingResources": [
                *(f"netbox:ip-address:{stage[role]['objectId']}" for role in ROLES),
                "netbox:tag:" + cluster_tag(config.manager, stage["runFqdn"]),
            ],
        }
        checkpoint()

    def restore_progress(receipt: SmokeReceipt) -> None:
        """Preserve actual cleanup checkpoints without replacing interruption proof."""
        result["currentRestoration"] = receipt.to_dict()
        checkpoint()

    try:
        checkpoint()
        result["claim"] = _claim(
            request,
            config,
            client,
            context,
            stage,
            journal,
            claim_progress,
            interrupt=False,
        ).to_dict()
        result["repeat"] = ensure_pair(request, config, client, context).to_dict()
        if (
            result["repeat"]["outcome"] != AllocationOutcome.NO_OP.value
            or result["repeat"]["writes"] != 0
        ):
            raise IpamError("Repeated smoke allocation must perform zero writes")
        normal = recover_smoke(
            config, client, context, journal=journal, progress=restore_progress
        ).to_dict()
        result["restoration"] = normal["restoration"]
        result["cleanup"] = normal["cleanup"]
        checkpoint()
        stage.update(allocation=None, runTag=None, phase=SmokePhase.BASELINE)
        journal.save(stage)
        if interruption_backend is None:
            interrupted = interrupt_smoke_claim(
                request,
                config,
                client,
                context,
                stage=stage,
                journal=journal,
                progress=claim_progress,
            )
            result["interruption"] = interrupted
            checkpoint()
            fresh = client_factory()
            if fresh is client:
                raise IpamError("Controlled smoke recovery requires a distinct client")
            recovery = recover_smoke(
                config, fresh, context, journal=journal, progress=restore_progress
            ).to_dict()
            recovery["freshClient"] = True
        else:
            interrupted, recovery = interruption_backend(request, stage, journal)
            fresh = client_factory()
            if fresh is client:
                raise IpamError("Pod recovery read-back requires a distinct client")
        result["interruption"] = interrupted
        result["recovery"] = recovery
        checkpoint()
        result["cleanup"] = recovery["cleanup"]
        result["final"] = inspect_snapshot(
            config, read_snapshot(config, fresh)
        ).to_dict()
        result["outcome"] = SmokeOutcome.PASSED.value
        validate_smoke_receipt(
            result,
            commit=context.source_commit,
            pipeline_id=context.pipeline_id,
            job_id=context.job_id,
        )
        checkpoint()
        return SmokeReceipt(result)
    except (*FAILURES, KeyboardInterrupt, SystemExit) as error:
        cancelled = interruption(error)
        # Qualification always fails after an unexpected interruption, even if
        # run-owned cleanup succeeds. Production assignments are never retired.
        result["outcome"] = SmokeOutcome.RECOVERY_REQUIRED.value
        try:
            if before_failure_recovery is not None:
                before_failure_recovery()
            recovered = recover_smoke(
                config, client, context, journal=journal, progress=restore_progress
            )
            result["failureRecovery"] = recovered.to_dict()
        except (*FAILURES, KeyboardInterrupt, SystemExit) as failure:
            cancelled = cancelled or interruption(failure)
            result["failureRecovery"] = (
                failure.receipt.to_dict()
                if isinstance(failure, SmokeError)
                else {"outcome": SmokeOutcome.RECOVERY_REQUIRED.value}
            )
        result["cleanup"] = cleanup_status(config, client, stage)
        result["issues"] = [
            {
                "code": "smoke_incomplete",
                "message": "Qualification failed; inspect the persisted run identity and cleanup evidence.",
            }
        ]
        raise SmokeError(SmokeReceipt(result)) from cancelled


def _accept(condition: bool) -> None:
    """Reject unproven acceptance evidence with a credential-free diagnostic."""
    if not condition:
        raise IpamError(
            "IPAM smoke receipt does not prove exact qualification and restoration"
        )


def _clean(document: Mapping[str, object]) -> bool:
    """Require a typed complete cleanup result without boolean/integer aliases."""
    return (
        isinstance(document, Mapping)
        and document.keys() == {"complete", "remainingResources"}
        and document["complete"] is True
        and document["remainingResources"] == []
    )


def _valid_selection(document: Mapping[str, object]) -> bool:
    """Validate native identifiers before comparing nested evidence records."""
    return positive_integer(document["slot"]) and all(
        positive_integer(document[role]["objectId"]) for role in ROLES
    )


def _validate_restoration(
    restoration: Mapping[str, object],
    document: Mapping[str, object],
    assigned: Mapping[str, object],
) -> None:
    """Require exact pair restoration plus globally unreferenced run-tag removal."""
    tag = restoration["tag"]
    _accept(
        _valid_selection(restoration)
        and _selection(restoration) == _selection(document)
        and restoration["before"] == assigned
        and restoration["after"] == document["baseline"]
        and type(restoration["writes"]) is int
        and restoration["writes"] >= 2
        and isinstance(tag, Mapping)
        and positive_integer(tag["objectId"])
        and tag["slug"]
        == cluster_tag(document["baseline"]["manager"], document["runFqdn"])
        and tag["name"] == tag["slug"]
        and tag["created"] is True
        and type(tag["referenceCount"]) is int
        and tag["referenceCount"] == 0
        and tag["absent"] is True
    )


def validate_smoke_receipt(
    document: Mapping[str, object],
    *,
    commit: str,
    pipeline_id: str,
    job_id: str,
) -> None:
    """Bind native aggregate acceptance to complete, internally consistent evidence.

    :param document: Allowlisted supporting receipt from the selected native job.
    :param commit: Exact source identity required by the existing aggregate.
    :param pipeline_id: Exact pipeline producing both envelope and supporting data.
    :param job_id: Exact native job producing the evidence.
    :raises IpamError: Any identity, persistence, NO_OP, or restoration proof differs.
    """
    try:
        _validate_receipt(document, commit, pipeline_id, job_id)
    except (*FAILURES, IndexError):
        raise IpamError("IPAM smoke receipt is incomplete or inconsistent") from None


def _validate_receipt(
    document: Mapping[str, object], commit: str, pipeline_id: str, job_id: str
) -> None:
    """Compare every observed phase against the one captured reserved baseline."""
    identity = dict(zip(IDENTITY_FIELDS, (commit, pipeline_id, job_id), strict=True))
    baseline = document["baseline"]
    pair = pair_from_report(baseline, document["block"], document["slot"])
    _accept(
        type(document["version"]) is int
        and document["version"] == 1
        and document["operation"] == "smoke"
        and document["outcome"] == SmokeOutcome.PASSED.value
        and all(document[key] == value for key, value in identity.items())
        and valid_fqdn(document["runFqdn"])
        and not baseline["issues"]
        and positive_integer(document["slot"])
        and pair["state"] == PairState.UNASSIGNED.value
        and not pair["clusterFqdn"]
        and all(
            document[role] == pair[role] and positive_integer(pair[role]["objectId"])
            for role in ROLES
        )
        and document["final"] == baseline
        and _clean(document["cleanup"])
        and document["issues"] == []
    )
    assigned = _assigned_inventory(document)
    expected = pair_from_report(assigned, document["block"], document["slot"])
    for name, outcome, before in (
        ("claim", AllocationOutcome.ASSIGNED.value, baseline),
        ("repeat", AllocationOutcome.NO_OP.value, assigned),
        ("interruption", AllocationOutcome.RECOVERY_REQUIRED.value, baseline),
    ):
        claim = document[name]["claim"] if name == "interruption" else document[name]
        _accept(
            claim["version"] == 1
            and type(claim["version"]) is int
            and claim["operation"] == "allocate"
            and claim["outcome"] == outcome
            and claim["clusterFqdn"] == document["runFqdn"]
            and _valid_selection(claim)
            and claim["block"] == document["block"]
            and claim["slot"] == document["slot"]
            and all(claim[key] == value for key, value in identity.items())
            and all(claim[role] == expected[role] for role in ROLES)
            and claim["before"] == before
            and claim["after"] == assigned
            and type(claim["writes"]) is int
            and (claim["writes"] == 0 if name == "repeat" else claim["writes"] >= 2)
            and all(
                isinstance(claim[key], str)
                and re.fullmatch(r"[0-9a-f]{64}", claim[key]) is not None
                for key in ("submittedInputSha256", "resolvedInputSha256")
            )
        )
    _accept(
        all(
            document["claim"][key]
            == document["repeat"][key]
            == document["interruption"]["claim"][key]
            for key in ("submittedInputSha256", "resolvedInputSha256")
        )
    )
    interruption, recovery = document["interruption"], document["recovery"]
    stage = interruption["journal"]
    context = PipelineContext(
        commit, pipeline_id, job_id, True, baseline["manager"] + "-ipam"
    )
    context.validate(baseline["manager"])
    _accept(
        stage.keys() == JOURNAL_FIELDS
        and stage["version"] == 1
        and type(stage["version"]) is int
        and stage["operation"] == "smoke-recovery"
        and stage["phase"] == SmokePhase.INTERRUPTED.value
        and stage["tagInitiallyAbsent"] is True
        and stage["allocation"] == interruption["claim"]
        and stage["baseline"] == baseline
        and _valid_selection(stage)
        and _selection(stage) == _selection(document)
        and all(stage[key] == value for key, value in identity.items())
        and stage["runFqdn"].split(".", 1)[0] == _run_name(baseline["manager"], context)
        and interruption["persisted"] is True
        and interruption["journalSha256"]
        == hashlib.sha256(encode_document(stage)).hexdigest()
        and recovery["journalSha256"] == interruption["journalSha256"]
        and recovery["freshClient"] is True
        and recovery["version"] == 1
        and type(recovery["version"]) is int
        and recovery["operation"] == "recover-smoke"
        and recovery["outcome"] == SmokeOutcome.RESTORED.value
        and _valid_selection(recovery)
        and _selection(recovery) == _selection(document)
        and all(recovery[key] == value for key, value in identity.items())
        and _clean(recovery["cleanup"])
    )
    _validate_restoration(document["restoration"], document, assigned)
    _validate_restoration(recovery["restoration"], document, assigned)
    _accept(
        positive_integer(stage["runTag"]["objectId"])
        and stage["runTag"]
        == {
            key: recovery["restoration"]["tag"][key]
            for key in ("objectId", "slug", "name")
        }
    )
