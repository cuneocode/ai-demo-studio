"""Plan, delete and verify every object a dangling cluster left behind.

Audience: maintainers. A workflow that fails or never finishes does not clean
up after itself, so the protected schedule job cluster.reservations.scheduled
in .gitlab/ci/lifecycle.yml runs this pass through
scripts/lib/k8s/cluster_lifecycle.py. The job reads each source once: the
assigned NetBox pairs, the leases in our DHCP pool, the Prism VM and image
inventory with categories, the running lifecycle requests, the retained
state with the cluster book, and the installer directories on the job's
retained volume.

Every object is keyed by its cluster FQDN through the names and tags the
workflow gives it:

- retained state: clusters/<FQDN>/ and book/<FQDN>.json in the state project;
- installer directories: clusters/<FQDN> on the retained volume, when another
  source knows the cluster or its metadata.json names the FQDN's first label,
  and clusters/completed-<digest>, the finished generation whose FQDN and
  recorded infrastructure ID hash to that name; any other entry is reported
  unattributed and never deleted;
- NetBox: the assigned VIP pair whose owner is the FQDN, and each of our
  cluster tags that no object carries: a job stopped between returning a
  pair and deleting its tag leaves one, and no later retirement sees it. A
  running request keeps its cluster's tag;
- Prism: VMs and images that carry kubernetes-io-cluster-<infrastructure
  ID>=owned (VMs also KubernetesClusterName=<infrastructure ID>), where the
  infrastructure ID is one the manifest or the book recorded, or else the
  installer base of the cluster label plus five random characters, only for
  a cluster whose manifest records no ID or whose book holds an install
  attempt that recorded none and was not deleted since;
- DHCP: leases whose hostname starts with "<infrastructure ID>-", or whose MAC
  is on one of the cluster's VMs.

Prism is shared with other teams whose installers set the same categories,
so an ID nobody recorded is someone else's, even when its name looks like
ours. A Prism object is deleted only through an ID our manifest or book
recorded, or an installer-base ID our network proves: every VM it claims
sits only on our Prism subnet (PRISM_SUBNET_UUID) and holds a lease in our
DHCP pool for each MAC, or, lacking a lease, the cluster's own
clusters/<FQDN> directory records exactly that ID in its metadata.json. Every
VM deleted must also sit only on our subnet.

A cluster is kept while a running lifecycle request names it, or while the
book shows it deployed with no delete attempt since and Prism still has one
of its VMs. An ambiguous attribution, a VIP on a VM the cluster does not own,
or a VM or image with an unproven owner also keeps it, and turns the run red
because nobody decided it. Every other cluster with an object is dangling.

build_plan() decides from the inventory alone and lists every object with its
evidence: the source of each infrastructure ID and how each object matched.
scripts/ci/cluster_lifecycle.py without --apply prints that plan from the
same reads; the job publishes it before the first write. apply() then
works cluster by cluster: it captures the leases, deletes all VMs at once, and
then deletes images, releases leases, removes state, clears DNS and returns
the pair. Unused cluster tags go after every pair. A later step runs only
after the earlier objects are gone. One
cluster's failure never stops another cluster. An installer directory is the
last record of a failed install's infrastructure ID, so remove_directories()
deletes it only after the fresh read of every source proves the cluster gone
and nothing carries an ID the cluster or the directory names. verify() reads
each source again and proves every planned object absent and every kept
cluster unchanged.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from ipaddress import IPv4Interface
from typing import TYPE_CHECKING, Final

from scripts.lib.dhcp.dhcp_access import SPEC_NETWORK
from scripts.lib.dns.dns_pipeline import DnsInputField
from scripts.lib.k8s.cluster_state.workspace import (
    COMPLETED_PREFIX,
    InstallerDirectory,
    completed_directory_name,
)
from scripts.lib.ocp.installer_categories import (
    INSTALLER_CLUSTER_CATEGORY,
    INSTALLER_OWNER_CATEGORY_PREFIX,
    INSTALLER_OWNER_VALUE,
)

from .ipam.allocation import ABSENT_CLUSTER_PROOF, AbsentClusterField
from .ipam.models import PairState
from .ipam.ownership import ROLES, TAGGED_ITEMS, cluster_tag, is_cluster_tag

if TYPE_CHECKING:
    from nutanix_prism_common import VmDeletionResult

    from scripts.lib.dhcp.dhcp_cleanup import LeaseCapture, LeaseCleanup, PoolLease

# OpenShift names cluster infrastructure <base>-<5 random characters> and
# keeps the whole name within 27 characters, so a long cluster name appears
# in Prism truncated (134241-433994709038-agents becomes 134241-433994709038-a).
INFRA_ID_MAX_LENGTH: Final = 27
INFRA_ID_RANDOM_LENGTH: Final = 5
# The installer uploads one image of each suffix per infrastructure ID.
INSTALLER_IMAGE_SUFFIXES: Final = ("rhcos", "bootstrap-ign.iso")
INSTALLER_IMAGE: Final = re.compile(
    "(?P<infra>[a-z0-9-]+-[a-z0-9]{"
    + str(INFRA_ID_RANDOM_LENGTH)
    + "})-(?:"
    + "|".join(map(re.escape, INSTALLER_IMAGE_SUFFIXES))
    + ")"
)
# Installer node VMs are <infrastructure ID>-master-<n>, -worker-<5 random>
# or -bootstrap, so a VM without categories still names its cluster.
INSTALLER_VM: Final = re.compile(
    "(?P<infra>[a-z0-9-]+-[a-z0-9]{"
    + str(INFRA_ID_RANDOM_LENGTH)
    + "})-(?:master-[0-9]+|worker-[a-z0-9]{"
    + str(INFRA_ID_RANDOM_LENGTH)
    + "}|bootstrap)"
)
FAILURE_TEXT_LIMIT: Final = 200
# An exception's failure text: its type name, then its message or Prism detail.
FAILURE_TEXT_FORMAT: Final = "{kind}: {detail}"


class PrismKind(StrEnum):
    """Name the Prism inventories the pass reads completely."""

    VM = "vm"
    IMAGE = "image"


class ObjectKind(StrEnum):
    """Name the object a plan entry or result row is about."""

    VM = "prism-vm"
    IMAGE = "prism-image"
    LEASE = "dhcp-lease"
    STATE = "retained-state"
    PAIR = "netbox-pair"
    DIRECTORY = "installer-directory"
    TAG = "netbox-tag"


class Verdict(StrEnum):
    """Name why a cluster is kept, or that it is dangling."""

    PIPELINE_ACTIVE = "pipeline-active"
    DEPLOYED = "deployed"
    AMBIGUOUS = "ambiguous"
    VIP_IN_USE = "vip-in-use"
    UNPROVEN = "unproven-owner"
    DANGLING = "dangling"


class IdSource(StrEnum):
    """Name what bound an infrastructure ID to its cluster."""

    MANIFEST = "manifest"
    BOOK = "book"
    # Installer base, proven ours by our Prism subnet and DHCP pool leases.
    NETWORK = "network"
    # Installer base on our Prism subnet that the cluster's own installer
    # metadata.json on the retained volume records exactly.
    INSTALLER_METADATA = "installer-metadata"
    # Installer base claimed through the installer's cluster category by VMs
    # that all sit, with NICs, only on our Prism subnet; no lease or
    # metadata.json is required, so it outlives DHCP lease expiry.
    CLUSTER_TAG = "cluster-tag"
    INSTALLER_BASE = "installer-base"


class Match(StrEnum):
    """Name how one object matched its cluster."""

    CATEGORY = "category"
    NAME = "name"
    VM_MAC = "vm-mac"
    HOSTNAME = "hostname"


class CleanupOutcome(StrEnum):
    """Name what happened to one object of a dangling cluster."""

    DELETED = "deleted"
    RELEASED = "released"
    ALREADY_ABSENT = "already-absent"
    BLOCKED = "blocked"
    FAILED = "failed"


class ReportField(StrEnum):
    """Name the fields of the plan, result rows and verification."""

    KIND = "kind"
    CLUSTER = "clusterFqdn"
    VERDICT = "verdict"
    INFRA = "infrastructureId"
    NAME = "name"
    UUID = "uuid"
    MAC = "mac"
    ADDRESS = "address"
    HOSTNAME = "hostname"
    BLOCK = "block"
    SLOT = "slot"
    OUTCOME = "outcome"
    FAILURE = "failure"
    EVIDENCE = "evidence"
    VERIFIED_ABSENT = "verifiedAbsent"
    OBJECTS = "objects"
    EVIDENCE_RUNNING = "runningRequest"
    EVIDENCE_DEPLOYED = "bookDeployed"
    EVIDENCE_IDS = "infrastructureIds"
    EVIDENCE_VIP_HOLDERS = "vipHolders"
    EVIDENCE_ID_SOURCES = "idSources"
    ID_SOURCE = "idSource"
    MATCHED_BY = "matchedBy"
    SUBNETS = "subnets"
    SUBNET = "subnet"
    UNDECIDED = "undecided"
    VM = "vm"
    TASK_UUID = "taskUuid"
    ABSENCE_VERIFIED = "absenceVerified"
    CLUSTERS = "clusters"
    UNATTRIBUTED = "unattributed"
    KEPT = "kept"
    KEPT_CHANGED = "keptChanged"
    LEFT = "left"
    COMPLETE = "complete"
    OBJECT_ID = "objectId"
    TAGGED_ITEMS = "taggedItems"


# Outcomes after which the object is gone.
GONE: Final = frozenset(
    (CleanupOutcome.DELETED, CleanupOutcome.RELEASED, CleanupOutcome.ALREADY_ABSENT)
)
# Outcomes that wrote to Prism, DHCP, the state project, DNS or NetBox.
CHANGED: Final = frozenset((CleanupOutcome.DELETED, CleanupOutcome.RELEASED))
# Verdicts that keep objects nobody decided about, so the run is not complete.
UNDECIDED: Final = frozenset((Verdict.AMBIGUOUS, Verdict.VIP_IN_USE, Verdict.UNPROVEN))
# ID sources our own records give; they sort before every other source.
RECORDED: Final = frozenset((IdSource.MANIFEST, IdSource.BOOK))
# ID sources that may delete a Prism object.
PROVEN: Final = RECORDED | {
    IdSource.NETWORK,
    IdSource.INSTALLER_METADATA,
    IdSource.CLUSTER_TAG,
}
PLAN_SUBNET_LINE: Final = "PLAN subnet {subnet}"
PLAN_CLUSTER_LINE: Final = "PLAN {verdict} {cluster} ids={ids}"
PLAN_OBJECT_LINE: Final = "PLAN   {kind} {fields}"
PLAN_UNATTRIBUTED_LINE: Final = "PLAN unattributed {kind} {fields}"
PLAN_UNUSED_LINE: Final = "PLAN unused {kind} {fields}"
PLAN_UNREAD_LINE: Final = "PLAN unread {kind}: only the scheduled job mounts the volume"
PLAN_TOTALS_LINE: Final = "PLAN totals {totals}"
PLAN_ID_FORMAT: Final = "{infra}({source})"
PLAN_FIELD_FORMAT: Final = "{key}={value}"
PLAN_NONE: Final = "-"
BLOCKED_BY_CAPTURE: Final = "the cluster's leases were not captured"
BLOCKED_BY_VMS: Final = "the cluster's VMs are not all proved absent"
BLOCKED_BY_OBJECTS: Final = "the cluster's VMs, images or leases are not all gone"
BLOCKED_BY_STATE: Final = "the cluster's retained state is not removed"
BLOCKED_BY_CLUSTER: Final = "the fresh read does not prove the cluster gone"
BLOCKED_BY_CLAIM: Final = "a VM, image or lease still carries the cluster's ID"
MISSING_READBACK: Final = "lease read-back is missing"
LACKS_OWNERSHIP: Final = "VM does not carry the installer ownership category"
LACKS_CLUSTER: Final = "Prism reported no physical cluster for the VM"

Row = dict[str, object]


class PlanError(RuntimeError):
    """The inventory cannot attribute an object to a cluster."""


@dataclass(frozen=True, slots=True)
class HeldPair:
    """One assigned NetBox pair and the cluster that holds it.

    :ivar block: Configured IPAM block name.
    :ivar slot: Pair slot within the block.
    :ivar network: The block's machine network CIDR.
    :ivar cluster: Owner cluster FQDN from the inspected pool report.
    :ivar api: API VIP host address.
    :ivar ingress: Ingress VIP host address.
    :ivar object_ids: NetBox IP address object ID per VIP role.
    """

    block: str
    slot: int
    network: str
    cluster: str
    api: str
    ingress: str
    object_ids: Mapping[str, int]

    @property
    def name(self) -> str:
        """Return the cluster's first DNS label."""
        return self.cluster.split(".", 1)[0]

    @property
    def base_domain(self) -> str:
        """Return the domain below the cluster label."""
        return self.cluster.split(".", 1)[1]

    def request(self) -> dict[str, object]:
        """Return the explicit identity the retirement writer validates.

        :returns: Cluster name and base domain, machine network and both VIPs.
        """
        return {
            DnsInputField.CLUSTER: {
                DnsInputField.NAME: self.name,
                DnsInputField.BASE_DOMAIN: self.base_domain,
            },
            SPEC_NETWORK: self.network,
            DnsInputField.API_VIP: self.api,
            DnsInputField.INGRESS_VIP: self.ingress,
        }


@dataclass(frozen=True, slots=True)
class PrismEntity:
    """One VM or image from a complete Prism inventory.

    :ivar kind: Inventory the entity came from.
    :ivar uuid: Prism UUID of the entity.
    :ivar name: Entity name; None only when Prism reported none.
    :ivar categories: Sorted metadata.categories pairs.
    :ivar cluster_uuid: Physical cluster UUID of a VM; None for an image.
    :ivar addresses: Primary and secondary NIC addresses of a VM.
    :ivar macs: Lowercase NIC MAC addresses of a VM.
    :ivar subnets: Prism subnet UUID of each VM NIC; "" when Prism names none.
    """

    kind: PrismKind
    uuid: str
    name: str | None
    categories: tuple[tuple[str, str], ...] = ()
    cluster_uuid: str | None = None
    addresses: tuple[str, ...] = ()
    macs: tuple[str, ...] = ()
    subnets: tuple[str, ...] = ()

    def on_subnet(self, subnet: str) -> bool:
        """Return whether the entity is a VM whose every NIC is on one subnet.

        :param subnet: Prism subnet UUID.
        :returns: True when the VM has a NIC and each is on subnet.
        """
        from nutanix_prism_common import every_nic_on_subnet

        return every_nic_on_subnet(self.subnets, subnet)

    def owner_ids(self) -> frozenset[str]:
        """Return the infrastructure IDs this entity's categories or name carry.

        Example: categories (("kubernetes-io-cluster-lab-a-957ch", "owned"),)
        return {"lab-a-957ch"}; so does a VM named "lab-a-957ch-master-0".

        :returns: Installer infrastructure IDs that claim the entity.
        """
        ids = {
            key.removeprefix(INSTALLER_OWNER_CATEGORY_PREFIX)
            for key, value in self.categories
            if key.startswith(INSTALLER_OWNER_CATEGORY_PREFIX)
            and value == INSTALLER_OWNER_VALUE
        }
        ids.update(
            value for key, value in self.categories if key == INSTALLER_CLUSTER_CATEGORY
        )
        pattern = INSTALLER_IMAGE if self.kind is PrismKind.IMAGE else INSTALLER_VM
        match = pattern.fullmatch(str(self.name))
        if match is not None:
            ids.add(match["infra"])
        return frozenset(ids)

    def carries_ownership(self, infrastructure_id: str) -> bool:
        """Return whether the entity carries the installer ownership pair.

        :param infrastructure_id: Installer infrastructure ID.
        :returns: True when kubernetes-io-cluster-<ID>=owned is present.
        """
        return (
            INSTALLER_OWNER_CATEGORY_PREFIX + infrastructure_id,
            INSTALLER_OWNER_VALUE,
        ) in self.categories

    def match(self, infrastructure_id: str) -> Match:
        """Return how this entity matched one infrastructure ID.

        :param infrastructure_id: The ID that claims the entity.
        :returns: CATEGORY when a category names the ID, otherwise NAME.
        """
        if (
            self.carries_ownership(infrastructure_id)
            or (
                INSTALLER_CLUSTER_CATEGORY,
                infrastructure_id,
            )
            in self.categories
        ):
            return Match.CATEGORY
        return Match.NAME


@dataclass(frozen=True, slots=True)
class ClusterTag:
    """One NetBox cluster ownership tag of our manager.

    :ivar object_id: Native tag ID.
    :ivar slug: The cluster_tag _claim creates for one cluster FQDN.
    :ivar tagged_items: Native count of objects that carry the tag; None when
        NetBox reports no integer count.
    :ivar cluster: The FQDN of this run's sources whose cluster_tag is the
        slug; None when it hashes none of them.
    """

    object_id: int
    slug: str
    tagged_items: int | None
    cluster: str | None

    @property
    def unused(self) -> bool:
        """Return whether NetBox proves that no object carries the tag."""
        return self.tagged_items == 0


def cluster_tags(
    manager: str, tags: Sequence[Mapping[str, object]], known: Iterable[str]
) -> tuple[ClusterTag, ...]:
    """Select our manager's cluster ownership tags from the native tag list.

    The slug hashes the FQDN, so a tag is attributed only by hashing the
    clusters another source names.

    :param manager: Configured pool manager.
    :param tags: Complete native NetBox tag collection.
    :param known: Cluster FQDNs this run's sources name.
    :returns: Every cluster tag with its known FQDN, sorted by slug.
    """
    owners = {cluster_tag(manager, fqdn): fqdn for fqdn in known}
    selected = []
    for tag in tags:
        if not is_cluster_tag(manager, tag):
            continue
        count = tag.get(TAGGED_ITEMS)
        slug = str(tag["slug"])
        selected.append(
            ClusterTag(
                int(tag["id"]),
                slug,
                count if type(count) is int else None,
                owners.get(slug),
            )
        )
    return tuple(sorted(selected, key=lambda tag: tag.slug))


@dataclass(frozen=True, slots=True)
class Inventory:
    """Every source the plan decides from, each read once per run.

    :ivar pairs: Assigned NetBox pairs, read under the shared IPAM resource group.
    :ivar leases: Every ordinary lease inside our DHCP pool.
    :ivar entities: Complete Prism VM and image inventory.
    :ivar active: Cluster FQDNs that running lifecycle requests name.
    :ivar retained: Retained cluster FQDN to its manifest's infrastructure ID,
        None when the manifest records none or cannot be read.
    :ivar booked: Cluster FQDN of every cluster book to the infrastructure IDs
        its entries recorded.
    :ivar deployed: Booked cluster FQDNs deployed with no delete attempt since.
    :ivar unrecorded: Booked cluster FQDNs with an install attempt that
        recorded no infrastructure ID and was not deleted since.
    :ivar subnet: Our Prism subnet UUID, from PRISM_SUBNET_VARIABLE.
    :ivar directories: Every directory under the retained volume's clusters/;
        None when the volume was not read, as in plan mode.
    :ivar tags: Every cluster ownership tag of our manager in NetBox, read
        with the pairs.
    :raises PlanError: Prism reported an entity without a name.
    """

    pairs: tuple[HeldPair, ...]
    leases: tuple[PoolLease, ...]
    entities: tuple[PrismEntity, ...]
    active: frozenset[str]
    retained: Mapping[str, str | None]
    booked: Mapping[str, tuple[str, ...]]
    deployed: frozenset[str]
    unrecorded: frozenset[str]
    subnet: str
    directories: tuple[InstallerDirectory, ...] | None = None
    tags: tuple[ClusterTag, ...] = ()

    def __post_init__(self) -> None:
        """Refuse an inventory that cannot attribute every entity."""
        if any(entity.name is None for entity in self.entities):
            raise PlanError("Prism inventory contains an unnamed entity")

    def of(self, kind: PrismKind) -> tuple[PrismEntity, ...]:
        """Return the entities of one Prism inventory.

        :param kind: VM or image.
        :returns: Entities of that kind in inventory order.
        """
        return tuple(entity for entity in self.entities if entity.kind is kind)


@dataclass(frozen=True, slots=True)
class ClusterObjects:
    """Every object the workflow names after one cluster.

    :ivar cluster: Cluster FQDN, the key of every object below.
    :ivar infrastructure_ids: Installer IDs attributed to the cluster.
    :ivar vms: The cluster's Prism VMs.
    :ivar images: The cluster's Prism images.
    :ivar leases: The cluster's DHCP leases.
    :ivar pair: The cluster's assigned NetBox pair, if any.
    :ivar state: Whether clusters/<FQDN>/ exists.
    :ivar id_sources: Each infrastructure ID with what bound it, sorted.
    :ivar directories: The cluster's installer directories on the volume.
    """

    cluster: str
    infrastructure_ids: tuple[str, ...]
    vms: tuple[PrismEntity, ...]
    images: tuple[PrismEntity, ...]
    leases: tuple[PoolLease, ...]
    pair: HeldPair | None
    state: bool
    id_sources: tuple[tuple[str, IdSource], ...] = ()
    directories: tuple[InstallerDirectory, ...] = ()

    def source_of(self, infrastructure_id: str) -> IdSource:
        """Return what bound one of the cluster's infrastructure IDs.

        :param infrastructure_id: One of infrastructure_ids.
        :returns: The IdSource that bound it.
        """
        return dict(self.id_sources)[infrastructure_id]

    def unproven(self, subnet: str) -> tuple[PrismEntity, ...]:
        """Return the VMs and images this pass may not delete.

        :param subnet: Our Prism subnet UUID.
        :returns: Entities whose owning ID is not PROVEN, and VMs with a NIC
            off subnet.
        """
        return tuple(
            entity
            for entity in self.vms + self.images
            if self.source_of(self.owner_of(entity)) not in PROVEN
            or (entity.kind is PrismKind.VM and not entity.on_subnet(subnet))
        )

    def empty(self) -> bool:
        """Return whether no source holds any object of the cluster.

        :returns: True with no VM, image, lease, pair, retained state or
            installer directory.
        """
        return not (
            self.vms
            or self.images
            or self.leases
            or self.pair
            or self.state
            or self.directories
        )

    def claimed_ids(self) -> frozenset[str]:
        """Return every infrastructure ID the cluster or its directories name.

        :returns: The attributed IDs and each ID a directory's metadata records.
        """
        return frozenset(self.infrastructure_ids).union(
            directory.infrastructure_id
            for directory in self.directories
            if directory.infrastructure_id
        )

    def owner_of(self, entity: PrismEntity) -> str:
        """Return the cluster's infrastructure ID that claims an entity.

        :param entity: One of the cluster's VMs or images.
        :returns: The attributed ID the entity names, or else the one its name
            starts with; a recorded ID before an installer-base one.
        """
        claimed = sorted(
            entity.owner_ids().intersection(self.infrastructure_ids), key=self._rank
        )
        if claimed:
            return claimed[0]
        return next(
            infra
            for infra in sorted(self.infrastructure_ids, key=self._rank)
            if str(entity.name).startswith(infra + "-")
        )

    def _rank(self, infrastructure_id: str) -> tuple[bool, str]:
        """Order recorded infrastructure IDs first, then by ID.

        :param infrastructure_id: One of infrastructure_ids.
        :returns: Sort key.
        """
        return self.source_of(infrastructure_id) not in RECORDED, infrastructure_id


@dataclass(frozen=True, slots=True)
class ClusterPlan:
    """One cluster's objects and the decision taken for them.

    :ivar objects: Every object keyed by the cluster.
    :ivar verdict: Why the cluster is kept, or DANGLING.
    :ivar running: Whether a running lifecycle request names the cluster.
    :ivar deployed: Whether the cluster book shows the cluster deployed.
    :ivar vip_holders: Names of VMs outside the cluster that carry its VIPs.
    """

    objects: ClusterObjects
    verdict: Verdict
    running: bool = False
    deployed: bool = False
    vip_holders: tuple[str, ...] = ()

    @property
    def dangling(self) -> bool:
        """Return whether the pass deletes this cluster's objects."""
        return self.verdict is Verdict.DANGLING


@dataclass(frozen=True, slots=True)
class Plan:
    """Every cluster's decision plus objects that match no cluster.

    :ivar clusters: One plan per cluster with any object or an undecided
        verdict, by FQDN.
    :ivar subnet: Our Prism subnet UUID every deleted VM sits on.
    :ivar unattributed_ids: Installer IDs that match no single cluster.
    :ivar unattributed_leases: Pool leases that match no cluster.
    :ivar unattributed_directories: Installer directories that match no
        cluster; None when the volume was not read.
    :ivar unused_tags: Cluster tags no object carries and no running request
        names; the pass deletes them.
    """

    clusters: tuple[ClusterPlan, ...]
    subnet: str
    unattributed_ids: tuple[str, ...] = ()
    unattributed_leases: tuple[PoolLease, ...] = ()
    unattributed_directories: tuple[InstallerDirectory, ...] | None = ()
    unused_tags: tuple[ClusterTag, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Return the plan document the job publishes before the first write.

        :returns: Our subnet, per-cluster decision, evidence and objects, the
            unused cluster tags, and what is left unattributed; installer
            directories are None when the volume was not read.
        """
        directories = self.unattributed_directories
        return {
            ReportField.SUBNET: self.subnet,
            ReportField.CLUSTERS: [_plan_entry(plan) for plan in self.clusters],
            ObjectKind.TAG: [_tag_fields(tag) for tag in self.unused_tags],
            ReportField.UNATTRIBUTED: {
                ReportField.EVIDENCE_IDS: list(self.unattributed_ids),
                ObjectKind.LEASE: [
                    _lease_fields(lease) for lease in self.unattributed_leases
                ],
                ObjectKind.DIRECTORY: None
                if directories is None
                else [_directory_fields(directory) for directory in directories],
            },
        }


@dataclass(frozen=True, slots=True)
class DnsDispatch:
    """One pair's DNS start: already proven absent, or deletes dispatched.

    :ivar proof: Completed resolver proof when nothing had to be deleted.
    :ivar pending: Dispatched provider deletion that finish_dns awaits.
    """

    proof: Mapping[str, object] | None = None
    pending: object | None = None


@dataclass(frozen=True, slots=True)
class CleanupActions:
    """Writers supplied by the protected job; each reads back its own result.

    :ivar capture_leases: Capture one cluster's leases before its VMs go.
    :ivar delete_vms: Delete VMs, each with its infrastructure ID, all at once.
    :ivar delete_image: Delete one image, given its infrastructure ID.
    :ivar release_leases: Release a capture's leases and read them back.
    :ivar remove_state: Remove a cluster's retained state and access files.
    :ivar begin_dns: Prove the pair's DNS names absent, or dispatch the
        provider deletes without waiting for them.
    :ivar finish_dns: Await every dispatched deletion in one shared poll and
        return one proof, failure text or read exception per pending deletion,
        in order.
    :ivar release_pair: Return the pair with the absence proof.
    :ivar remove_directory: Delete one of a cluster's installer directories,
        given the cluster FQDN, and read its absence back.
    :ivar delete_tag: Delete one unused cluster tag and read its absence back.
    :ivar failures: Exception types recorded against the affected object only.
    """

    capture_leases: Callable[[ClusterObjects], LeaseCapture]
    delete_vms: Callable[[tuple[tuple[PrismEntity, str], ...]], VmDeletionResult]
    delete_image: Callable[[PrismEntity, str], Mapping[str, object]]
    release_leases: Callable[[LeaseCapture], LeaseCleanup]
    remove_state: Callable[[str], Mapping[str, object]]
    begin_dns: Callable[[HeldPair], DnsDispatch]
    finish_dns: Callable[
        [tuple[object, ...]], Sequence[Mapping[str, object] | str | BaseException]
    ]
    release_pair: Callable[[HeldPair, Mapping[str, object]], Mapping[str, object]]
    remove_directory: Callable[[str, InstallerDirectory], Mapping[str, object]]
    delete_tag: Callable[[ClusterTag], Mapping[str, object]]
    failures: tuple[type[BaseException], ...]


@dataclass(slots=True)
class _Rows:
    """Result rows of one dangling cluster, by object kind.

    :ivar plan: The cluster's plan.
    :ivar rows: Rows per object kind in apply order.
    """

    plan: ClusterPlan
    rows: dict[ObjectKind, list[Row]] = field(default_factory=dict)

    def add(self, kind: ObjectKind, fields: Mapping[str, object] | None = None) -> Row:
        """Start one row for an object of this cluster.

        :param kind: Object kind.
        :param fields: Identifying fields keyed by ReportField.
        :returns: The new row.
        """
        row: Row = {
            ReportField.KIND: kind.value,
            ReportField.CLUSTER: self.plan.objects.cluster,
            **(fields or {}),
        }
        self.rows.setdefault(kind, []).append(row)
        return row

    def gone(self, *kinds: ObjectKind) -> bool:
        """Return whether every row of the given kinds is gone.

        :param kinds: Object kinds to check.
        :returns: True when each such row's outcome is in GONE.
        """
        return all(
            row[ReportField.OUTCOME] in GONE
            for kind in kinds
            for row in self.rows.get(kind, ())
        )


def held_pairs(report: Mapping[str, object]) -> tuple[HeldPair, ...]:
    """Select every assigned pair from an inspected NetBox pool report.

    :param report: inspect_snapshot(...).to_dict() for the configured blocks.
    :returns: Assigned pairs in report order.
    :raises PlanError: An assigned pair lacks a network or a full owner.
    """
    selected = []
    for block in report["blocks"]:
        for pair in block["pairs"]:
            if pair["state"] != PairState.ASSIGNED.value:
                continue
            network = block["prefix"]["prefix"]
            owner = pair["clusterFqdn"]
            if not network or not isinstance(owner, str) or "." not in owner:
                raise PlanError("assigned pair has no verified network or owner")
            api, ingress = (
                str(IPv4Interface(pair[role]["address"]).ip) for role in ROLES
            )
            selected.append(
                HeldPair(
                    block["name"],
                    pair["slot"],
                    network,
                    owner,
                    api,
                    ingress,
                    {role: pair[role]["objectId"] for role in ROLES},
                )
            )
    return tuple(selected)


def installer_base(name: str) -> str:
    """Return the infrastructure name prefix the installer derives from a cluster.

    :param name: Cluster DNS label.
    :returns: The installer's sanitized, truncated base without the random part.
    """
    base = re.sub(r"[^A-Za-z0-9-]", "-", name)
    base = re.sub(r"-{2,}", "-", base)
    return base[: INFRA_ID_MAX_LENGTH - INFRA_ID_RANDOM_LENGTH - 1].rstrip("-")


def infrastructure_base(infrastructure_id: str) -> str:
    """Return an infrastructure ID without its random part.

    Example: "lab-a-957ch" returns "lab-a".

    :param infrastructure_id: Installer infrastructure ID.
    :returns: The installer base it was built from.
    """
    return infrastructure_id[: -(INFRA_ID_RANDOM_LENGTH + 1)]


def _label(cluster: str) -> str:
    """Return the first DNS label of a cluster FQDN.

    :param cluster: Cluster FQDN.
    :returns: The cluster name.
    """
    return cluster.split(".", 1)[0]


def _attribute_ids(
    inventory: Inventory,
) -> tuple[dict[str, dict[str, IdSource]], set[str], set[str]]:
    """Assign every installer infrastructure ID to exactly one cluster.

    An infrastructure ID the manifest or the book recorded binds first.
    Otherwise the ID's base must equal the installer base of exactly one
    cluster that may own an unrecorded ID: one whose manifest records none,
    or whose book holds an unrecorded install. Two candidates make both
    ambiguous; none leaves the ID unattributed, since it is someone else's.

    :param inventory: The run's inventory.
    :returns: IDs with their source per cluster, unattributed IDs and
        ambiguous clusters.
    """
    unrecorded_owners = set(inventory.unrecorded)
    unrecorded_owners.update(
        fqdn for fqdn, infra in inventory.retained.items() if infra is None
    )
    recorded = {
        infra: (fqdn, IdSource.BOOK)
        for fqdn, ids in inventory.booked.items()
        for infra in ids
    }
    recorded.update(
        (infra, (fqdn, IdSource.MANIFEST))
        for fqdn, infra in inventory.retained.items()
        if infra
    )
    by_base: dict[str, list[str]] = defaultdict(list)
    for cluster in sorted(unrecorded_owners):
        by_base[installer_base(_label(cluster))].append(cluster)
    ids: dict[str, dict[str, IdSource]] = defaultdict(dict)
    for infra, (fqdn, source) in recorded.items():
        ids[fqdn][infra] = source
    unattributed: set[str] = set()
    ambiguous: set[str] = set()
    for infra in sorted({i for e in inventory.entities for i in e.owner_ids()}):
        if infra in recorded:
            continue
        candidates = by_base.get(infrastructure_base(infra), [])
        if len(candidates) == 1:
            ids[candidates[0]][infra] = IdSource.INSTALLER_BASE
        else:
            unattributed.add(infra)
            ambiguous.update(candidates)
    return ids, unattributed, ambiguous


def _claims(entity: PrismEntity, ids: set[str]) -> bool:
    """Return whether one of a cluster's IDs claims an entity.

    :param entity: Prism VM or image.
    :param ids: The cluster's infrastructure IDs.
    :returns: True by category, image name or "<ID>-" VM name prefix.
    """
    return bool(entity.owner_ids() & ids) or any(
        str(entity.name).startswith(infra + "-") for infra in ids
    )


def _metadata_ids(objects: ClusterObjects) -> frozenset[str]:
    """Return the infrastructure IDs the cluster's own installer directory records.

    Only clusters/<FQDN> whose metadata.json names the FQDN's first label
    counts; a completed-<digest> generation is keyed by its ID, so it never
    proves one.

    :param objects: The cluster's objects with its installer directories.
    :returns: Each ID such a directory's metadata.json records.
    """
    return frozenset(
        directory.infrastructure_id
        for directory in objects.directories
        if directory.infrastructure_id
        and directory.name == objects.cluster
        and directory.cluster_name == _label(objects.cluster)
    )


def _network_proven(objects: ClusterObjects, inventory: Inventory) -> ClusterObjects:
    """Mark each installer-base ID our network proves as ours.

    The ID is ours when it claims a VM and every VM it claims sits only on
    our Prism subnet: NETWORK when each VM holds a pool lease for every MAC,
    else INSTALLER_METADATA when the cluster's own installer directory
    records exactly that ID, else CLUSTER_TAG when every claimed VM names the
    ID through the installer's cluster category. None ever introduces an ID.

    :param objects: The cluster's objects before its leases are keyed.
    :param inventory: The run's inventory.
    :returns: The same objects with proven IDs re-sourced.
    """
    leased = {lease.mac for lease in inventory.leases}
    recorded = _metadata_ids(objects)
    sources = dict(objects.id_sources)
    for infra, source in objects.id_sources:
        if source is not IdSource.INSTALLER_BASE:
            continue
        claimed = [vm for vm in objects.vms if objects.owner_of(vm) == infra]
        if not claimed or not all(
            vm.on_subnet(inventory.subnet) and vm.macs for vm in claimed
        ):
            continue
        if all(leased.issuperset(vm.macs) for vm in claimed):
            sources[infra] = IdSource.NETWORK
        elif infra in recorded:
            sources[infra] = IdSource.INSTALLER_METADATA
        elif all(
            (INSTALLER_CLUSTER_CATEGORY, infra) in vm.categories for vm in claimed
        ):
            # The installer's own cluster category names the ID on every
            # claimed VM; the guard above already proved each sits, with
            # NICs, only on our subnet. A name-prefix claim never suffices.
            sources[infra] = IdSource.CLUSTER_TAG
    return replace(objects, id_sources=tuple(sorted(sources.items())))


def _attribute_directories(
    inventory: Inventory, known: set[str]
) -> tuple[dict[str, list[InstallerDirectory]], tuple[InstallerDirectory, ...] | None]:
    """Key each installer directory on the volume to its cluster FQDN.

    clusters/<FQDN> belongs to FQDN when another source knows that cluster or
    its metadata.json names the FQDN's first label. completed-<digest>
    belongs to the one cluster whose FQDN and the directory's recorded
    infrastructure ID hash to its name; nothing is matched by prefix alone.

    :param inventory: The run's inventory.
    :param known: Cluster FQDNs another source names.
    :returns: Directories per cluster and the unattributed rest; None for the
        rest when the volume was not read.
    """
    if inventory.directories is None:
        return {}, None
    names = known | {
        directory.name
        for directory in inventory.directories
        if not directory.name.startswith(COMPLETED_PREFIX)
    }
    owned: dict[str, list[InstallerDirectory]] = defaultdict(list)
    loose = []
    for directory in inventory.directories:
        infra = directory.infrastructure_id
        if directory.name.startswith(COMPLETED_PREFIX):
            owners = [
                name
                for name in sorted(names)
                if infra and completed_directory_name(name, infra) == directory.name
            ]
        elif directory.name in known or (
            directory.cluster_name is not None
            and _label(directory.name) == directory.cluster_name
            and directory.name != directory.cluster_name
        ):
            owners = [directory.name]
        else:
            owners = []
        if len(owners) == 1:
            owned[owners[0]].append(directory)
        else:
            loose.append(directory)
    return owned, tuple(loose)


def build_plan(inventory: Inventory) -> Plan:
    """Key every object by its cluster and decide each cluster once.

    :param inventory: Every source, read once before any write.
    :returns: One plan per cluster with an object or an undecided verdict,
        and the unattributed rest.
    """
    ids, unattributed, ambiguous = _attribute_ids(inventory)
    pairs = {pair.cluster: pair for pair in inventory.pairs}
    known = (
        set(ids)
        | set(pairs)
        | set(inventory.retained)
        | set(inventory.booked)
        | inventory.active
    )
    directories, loose_directories = _attribute_directories(inventory, known)
    clusters = sorted(
        set(ids) | set(pairs) | set(inventory.retained) | set(directories)
    )
    vms = inventory.of(PrismKind.VM)
    images = inventory.of(PrismKind.IMAGE)
    owned: dict[str, ClusterObjects] = {}
    for cluster in clusters:
        cluster_ids = ids.get(cluster, {})
        owned[cluster] = _network_proven(
            ClusterObjects(
                cluster,
                tuple(sorted(cluster_ids)),
                tuple(vm for vm in vms if _claims(vm, set(cluster_ids))),
                tuple(image for image in images if _claims(image, set(cluster_ids))),
                (),
                pairs.get(cluster),
                cluster in inventory.retained,
                tuple(sorted(cluster_ids.items())),
                tuple(directories.get(cluster, ())),
            ),
            inventory,
        )
    lease_owner = {
        mac: cluster
        for cluster, objects in owned.items()
        for vm in objects.vms
        for mac in vm.macs
    }
    leases: dict[str, list[PoolLease]] = defaultdict(list)
    loose = []
    for lease in inventory.leases:
        owner = lease_owner.get(lease.mac) or next(
            (
                cluster
                for cluster, objects in owned.items()
                if lease.hostname is not None
                and any(
                    lease.hostname.startswith(infra + "-")
                    for infra in objects.infrastructure_ids
                )
            ),
            None,
        )
        if owner is None:
            loose.append(lease)
        else:
            leases[owner].append(lease)
    plans = []
    for cluster, objects in owned.items():
        objects = replace(objects, leases=tuple(leases.get(cluster, ())))
        holders = _vip_holders(objects, vms)
        verdict = _verdict(objects, inventory, ambiguous, holders)
        if objects.empty() and verdict not in UNDECIDED:
            continue
        plans.append(
            ClusterPlan(
                objects,
                verdict,
                cluster in inventory.active,
                cluster in inventory.deployed,
                holders,
            )
        )
    return Plan(
        tuple(plans),
        inventory.subnet,
        tuple(sorted(unattributed)),
        tuple(loose),
        loose_directories,
        tuple(
            tag
            for tag in inventory.tags
            if tag.unused and tag.cluster not in inventory.active
        ),
    )


def _vip_holders(
    objects: ClusterObjects, vms: Sequence[PrismEntity]
) -> tuple[str, ...]:
    """Return VMs outside the cluster that report one of its VIPs.

    :param objects: The cluster's objects.
    :param vms: Complete Prism VM inventory.
    :returns: Sorted names of such VMs.
    """
    if objects.pair is None:
        return ()
    vips = {objects.pair.api, objects.pair.ingress}
    mine = {vm.uuid for vm in objects.vms}
    return tuple(
        sorted(
            str(vm.name)
            for vm in vms
            if vm.uuid not in mine and vips.intersection(vm.addresses)
        )
    )


def _verdict(
    objects: ClusterObjects,
    inventory: Inventory,
    ambiguous: set[str],
    holders: tuple[str, ...],
) -> Verdict:
    """Decide whether a cluster is kept or dangling.

    :param objects: The cluster's objects.
    :param inventory: The run's inventory.
    :param ambiguous: Clusters that share an unattributed installer base.
    :param holders: VMs outside the cluster that carry its VIPs.
    :returns: The first keeping reason, or DANGLING.
    """
    if objects.cluster in inventory.active:
        return Verdict.PIPELINE_ACTIVE
    if objects.cluster in ambiguous:
        return Verdict.AMBIGUOUS
    if holders:
        return Verdict.VIP_IN_USE
    if objects.cluster in inventory.deployed and objects.vms:
        return Verdict.DEPLOYED
    if objects.unproven(inventory.subnet):
        return Verdict.UNPROVEN
    return Verdict.DANGLING


def _entity_fields(objects: ClusterObjects, entity: PrismEntity) -> Row:
    """Return the identifying fields of one VM or image.

    :param objects: The owning cluster's objects.
    :param entity: The VM or image.
    :returns: Name, UUID, the infrastructure ID with what bound it, how the
        entity matched that ID, and a VM's NIC subnets.
    """
    infrastructure_id = objects.owner_of(entity)
    fields: Row = {
        ReportField.NAME: entity.name,
        ReportField.UUID: entity.uuid,
        ReportField.INFRA: infrastructure_id,
        ReportField.ID_SOURCE: objects.source_of(infrastructure_id),
        ReportField.MATCHED_BY: entity.match(infrastructure_id),
    }
    if entity.kind is PrismKind.VM:
        fields[ReportField.SUBNETS] = ",".join(entity.subnets)
    return fields


def _lease_fields(lease: PoolLease) -> Row:
    """Return the identifying fields of one lease.

    :param lease: Pool lease.
    :returns: MAC, address and hostname.
    """
    return {
        ReportField.MAC: lease.mac,
        ReportField.ADDRESS: lease.address,
        ReportField.HOSTNAME: lease.hostname,
    }


def _owned_lease_fields(objects: ClusterObjects, lease: PoolLease) -> Row:
    """Return one of a cluster's leases with how it matched the cluster.

    :param objects: The owning cluster's objects.
    :param lease: One of objects.leases.
    :returns: The lease fields, VM_MAC with the VM's name or HOSTNAME.
    """
    holder = next((vm for vm in objects.vms if lease.mac in vm.macs), None)
    if holder is None:
        return {**_lease_fields(lease), ReportField.MATCHED_BY: Match.HOSTNAME}
    return {
        **_lease_fields(lease),
        ReportField.MATCHED_BY: Match.VM_MAC,
        ReportField.VM: holder.name,
    }


def _pair_fields(pair: HeldPair) -> Row:
    """Return the identifying fields of one pair.

    :param pair: Held NetBox pair.
    :returns: Block, slot and both VIPs.
    """
    return {
        ReportField.BLOCK: pair.block,
        ReportField.SLOT: pair.slot,
        DnsInputField.API_VIP: pair.api,
        DnsInputField.INGRESS_VIP: pair.ingress,
    }


def _directory_fields(directory: InstallerDirectory) -> Row:
    """Return the identifying fields of one installer directory.

    :param directory: Directory under the volume's clusters/.
    :returns: Its name and the infrastructure ID its metadata records.
    """
    return {
        ReportField.NAME: directory.name,
        ReportField.INFRA: directory.infrastructure_id,
    }


def _tag_fields(tag: ClusterTag) -> Row:
    """Return the identifying fields of one cluster ownership tag.

    :param tag: Our manager's cluster tag.
    :returns: The FQDN it hashes, when known, its native ID, slug and count.
    """
    return {
        ReportField.CLUSTER: tag.cluster,
        ReportField.OBJECT_ID: tag.object_id,
        ReportField.NAME: tag.slug,
        ReportField.TAGGED_ITEMS: tag.tagged_items,
    }


def _plan_entry(plan: ClusterPlan) -> Row:
    """Return one cluster's plan entry with the evidence for its verdict.

    :param plan: The cluster's plan.
    :returns: Cluster, verdict, evidence and every object it names.
    """
    objects = plan.objects
    return {
        ReportField.CLUSTER: objects.cluster,
        ReportField.VERDICT: plan.verdict.value,
        ReportField.EVIDENCE: {
            ReportField.EVIDENCE_RUNNING: plan.running,
            ReportField.EVIDENCE_DEPLOYED: plan.deployed,
            ReportField.EVIDENCE_IDS: list(objects.infrastructure_ids),
            ReportField.EVIDENCE_ID_SOURCES: dict(objects.id_sources),
            ReportField.EVIDENCE_VIP_HOLDERS: list(plan.vip_holders),
        },
        ReportField.OBJECTS: {
            ObjectKind.VM: [_entity_fields(objects, vm) for vm in objects.vms],
            ObjectKind.IMAGE: [
                _entity_fields(objects, image) for image in objects.images
            ],
            ObjectKind.LEASE: [
                _owned_lease_fields(objects, lease) for lease in objects.leases
            ],
            ObjectKind.STATE: objects.state,
            ObjectKind.PAIR: None
            if objects.pair is None
            else _pair_fields(objects.pair),
            ObjectKind.DIRECTORY: [
                _directory_fields(directory) for directory in objects.directories
            ],
        },
    }


def _plan_fields(row: Mapping[str, object]) -> str:
    """Return one plan row as key=value words, skipping empty values.

    :param row: One object row of a plan entry.
    :returns: Space-separated fields.
    """
    return " ".join(
        PLAN_FIELD_FORMAT.format(key=key, value=value)
        for key, value in row.items()
        if value is not None
    )


def _plan_rows(cluster: str, kind: str, value: object) -> list[Mapping[str, object]]:
    """Return a plan entry's objects of one kind as rows.

    :param cluster: The entry's cluster FQDN.
    :param kind: An ObjectKind.
    :param value: A list of rows, the pair row or None, or the state flag.
    :returns: One row per object.
    """
    if kind == ObjectKind.STATE:
        return [{ReportField.CLUSTER: cluster}] if value else []
    if kind == ObjectKind.PAIR:
        return [] if value is None else [value]
    return list(value)


def plan_lines(document: Mapping[str, object]) -> tuple[str, ...]:
    """Render a plan document for a terminal, one object per line.

    :param document: Plan.to_dict() output, or the same read back as JSON.
    :returns: Our subnet, a line per cluster with its verdict and ID sources,
        a line per object with how it matched, the unattributed objects, and
        the totals of clusters, of undecided ones and of objects the pass
        deletes.
    """
    lines = [PLAN_SUBNET_LINE.format(subnet=document[ReportField.SUBNET])]
    totals = dict.fromkeys(ObjectKind, 0)
    verdicts = {Verdict.DANGLING: 0, ReportField.KEPT: 0, ReportField.UNDECIDED: 0}
    for entry in document[ReportField.CLUSTERS]:
        cluster = entry[ReportField.CLUSTER]
        dangling = entry[ReportField.VERDICT] == Verdict.DANGLING
        verdicts[Verdict.DANGLING if dangling else ReportField.KEPT] += 1
        verdicts[ReportField.UNDECIDED] += entry[ReportField.VERDICT] in UNDECIDED
        sources = entry[ReportField.EVIDENCE][ReportField.EVIDENCE_ID_SOURCES]
        ids = ",".join(
            PLAN_ID_FORMAT.format(infra=infra, source=source)
            for infra, source in sources.items()
        )
        lines.append(
            PLAN_CLUSTER_LINE.format(
                verdict=entry[ReportField.VERDICT],
                cluster=cluster,
                ids=ids or PLAN_NONE,
            )
        )
        for kind, value in entry[ReportField.OBJECTS].items():
            for row in _plan_rows(cluster, kind, value):
                lines.append(
                    PLAN_OBJECT_LINE.format(kind=kind, fields=_plan_fields(row))
                )
                totals[kind] += dangling
    for row in document[ObjectKind.TAG]:
        lines.append(
            PLAN_UNUSED_LINE.format(kind=ObjectKind.TAG, fields=_plan_fields(row))
        )
        totals[ObjectKind.TAG] += 1
    unattributed = document[ReportField.UNATTRIBUTED]
    for infra in unattributed[ReportField.EVIDENCE_IDS]:
        lines.append(
            PLAN_UNATTRIBUTED_LINE.format(kind=ReportField.INFRA, fields=infra)
        )
    for row in unattributed[ObjectKind.LEASE]:
        lines.append(
            PLAN_UNATTRIBUTED_LINE.format(
                kind=ObjectKind.LEASE, fields=_plan_fields(row)
            )
        )
    directories = unattributed[ObjectKind.DIRECTORY]
    if directories is None:
        lines.append(PLAN_UNREAD_LINE.format(kind=ObjectKind.DIRECTORY))
    for row in directories or ():
        lines.append(
            PLAN_UNATTRIBUTED_LINE.format(
                kind=ObjectKind.DIRECTORY, fields=_plan_fields(row)
            )
        )
    lines.append(
        PLAN_TOTALS_LINE.format(
            totals=" ".join(
                PLAN_FIELD_FORMAT.format(key=key, value=value)
                for key, value in {**verdicts, **totals}.items()
            )
        )
    )
    return tuple(lines)


def absence_proof(
    pair: HeldPair, vm_count: int, image_count: int, dns: Mapping[str, object]
) -> dict[str, object]:
    """Build the proof scripts/lib/ipam/allocation.py accepts for this pair.

    :param pair: Held pair of a dangling cluster whose other objects are gone.
    :param vm_count: VMs in the complete Prism inventory.
    :param image_count: Images in the complete Prism inventory.
    :param dns: Resolver proof from the job's DNS clear step.
    :returns: Absent-cluster proof for absent_cluster_absence.
    """
    return {
        AbsentClusterField.PROOF_TYPE: ABSENT_CLUSTER_PROOF,
        AbsentClusterField.CLUSTER_FQDN: pair.cluster,
        AbsentClusterField.RETAINED_STATE_ABSENT: True,
        AbsentClusterField.ACTIVE_PIPELINE_ABSENT: True,
        AbsentClusterField.COMPLETE_VM_LIST: True,
        AbsentClusterField.COMPLETE_IMAGE_LIST: True,
        AbsentClusterField.VM_COUNT: vm_count,
        AbsentClusterField.IMAGE_COUNT: image_count,
        AbsentClusterField.CANDIDATE_VM_COUNT: 0,
        AbsentClusterField.CANDIDATE_IMAGE_COUNT: 0,
        AbsentClusterField.DNS_RECORDS_ABSENT: True,
        AbsentClusterField.DNS: dict(dns),
    }


def _failure_text(error: BaseException | str) -> str:
    """Return the bounded failure text of an exception or a reason.

    A Prism failure's message names only its category, so its text is the
    library's detail, which adds the attempt count and any HTTP status.

    :param error: The exception an action raised, or a failure reason.
    :returns: The reason, or the exception type and its message or Prism
        detail, truncated.
    """
    from nutanix_prism_common import PrismError, error_detail

    if isinstance(error, str):
        text = error
    else:
        detail = error_detail(error) if isinstance(error, PrismError) else str(error)
        text = FAILURE_TEXT_FORMAT.format(kind=type(error).__name__, detail=detail)
    return text[:FAILURE_TEXT_LIMIT]


def _failed(row: Row, error: BaseException | str) -> None:
    """Record a failure on one row.

    :param row: Result row of the affected object.
    :param error: The exception an action raised, or a failure reason.
    """
    row[ReportField.OUTCOME] = CleanupOutcome.FAILED.value
    row[ReportField.FAILURE] = _failure_text(error)


def _blocked(rows: Sequence[Row], reason: str) -> None:
    """Record that earlier objects of the cluster keep these rows unattempted.

    :param rows: Rows that were not attempted.
    :param reason: Which earlier objects are left.
    """
    for row in rows:
        row[ReportField.OUTCOME] = CleanupOutcome.BLOCKED.value
        row[ReportField.FAILURE] = reason


def _attempt(
    row: Row,
    outcome: CleanupOutcome,
    action: Callable[[], Mapping[str, object]],
    failures: tuple[type[BaseException], ...],
) -> None:
    """Run one delete and record its evidence, or its failure, on the row.

    :param row: Result row of the object.
    :param outcome: Outcome recorded when the action succeeds.
    :param action: The delete, which reads back its own result.
    :param failures: Exception types recorded on this row only.
    """
    try:
        row[ReportField.EVIDENCE] = dict(action())
    except failures as error:
        _failed(row, error)
        return
    row[ReportField.OUTCOME] = outcome.value


def _delete_vms(rows: _Rows, actions: CleanupActions) -> None:
    """Delete every VM of the cluster at once and record each VM's result.

    :param rows: The cluster's rows.
    :param actions: The job's writers.
    """
    objects = rows.plan.objects
    targets, vm_rows = [], []
    for vm in objects.vms:
        row = rows.add(ObjectKind.VM, _entity_fields(objects, vm))
        infra = str(row[ReportField.INFRA])
        if not vm.carries_ownership(infra):
            _failed(row, LACKS_OWNERSHIP)
        elif vm.cluster_uuid is None:
            _failed(row, LACKS_CLUSTER)
        else:
            targets.append((vm, infra))
            vm_rows.append(row)
    if not targets:
        return
    try:
        result = actions.delete_vms(tuple(targets))
    except actions.failures as error:
        for row in vm_rows:
            _failed(row, error)
        return
    items = {item.uuid: item for item in result.items}
    for row in vm_rows:
        item = items.get(str(row[ReportField.UUID]))
        if item is None:
            _failed(row, "VM deletion result omits this VM")
            continue
        row[ReportField.EVIDENCE] = {
            ReportField.OUTCOME: item.outcome.value,
            ReportField.TASK_UUID: item.task_uuid,
            ReportField.ABSENCE_VERIFIED: item.absence_verified,
        }
        if item.gone:
            row[ReportField.OUTCOME] = item.outcome.value
        else:
            _failed(row, "VM deletion " + item.outcome.value)


def _release_leases(
    rows: _Rows, capture: LeaseCapture | None, actions: CleanupActions
) -> None:
    """Release the cluster's captured leases and record each lease's result.

    :param rows: The cluster's rows, with lease rows already added.
    :param capture: The capture taken before the VMs went, or None if it failed.
    :param actions: The job's writers.
    """
    lease_rows = rows.rows.get(ObjectKind.LEASE, [])
    if capture is None or not lease_rows:
        return
    try:
        cleanup = actions.release_leases(capture)
    except actions.failures as error:
        for row in lease_rows:
            _failed(row, error)
        return
    released = {lease.mac for lease in cleanup.released}
    for row in lease_rows:
        mac = row[ReportField.MAC]
        problems = [issue.code for issue in cleanup.issues if issue.mac in (mac, "")]
        if problems or cleanup.after is None:
            _failed(row, ", ".join(problems) or MISSING_READBACK)
        elif mac in released:
            row[ReportField.OUTCOME] = CleanupOutcome.RELEASED.value
        else:
            row[ReportField.OUTCOME] = CleanupOutcome.ALREADY_ABSENT.value


def _finish_pair(
    row: Row,
    pair: HeldPair,
    dns_proof: Mapping[str, object],
    actions: CleanupActions,
    vm_count: int,
    image_count: int,
) -> None:
    """Release one pair with its completed absence proof and record it.

    :param row: The pair's result row.
    :param pair: Held pair to return.
    :param dns_proof: Completed resolver proof for the pair's names.
    :param actions: The job's writers.
    :param vm_count: VMs in the complete Prism inventory, for the pair proof.
    :param image_count: Images in the complete Prism inventory, for the proof.
    """

    def release() -> Mapping[str, object]:
        proof = absence_proof(pair, vm_count, image_count, dns_proof)
        return actions.release_pair(pair, proof)

    _attempt(row, CleanupOutcome.RELEASED, release, actions.failures)


@dataclass(slots=True)
class _DeferredPair:
    """One cluster's pair release awaiting the shared DNS wait.

    :ivar row: The pair's result row, finalized after the shared wait.
    :ivar pair: Held pair to return once its names are absent.
    :ivar pending: Dispatched provider deletion handed to finish_dns.
    """

    row: Row
    pair: HeldPair
    pending: object


def _apply_cluster(
    plan: ClusterPlan,
    actions: CleanupActions,
    vm_count: int,
    image_count: int,
    deferred: list[_DeferredPair],
) -> _Rows:
    """Delete one dangling cluster's objects in dependency order.

    :param plan: A dangling cluster's plan.
    :param actions: The job's writers.
    :param vm_count: VMs in the complete Prism inventory, for the pair proof.
    :param image_count: Images in the complete Prism inventory, for the pair proof.
    :param deferred: Pair releases whose dispatched DNS deletes still await
        the shared DNS wait after every cluster's pass.
    :returns: One row per object.
    """
    rows = _Rows(plan)
    objects = plan.objects
    capture = None
    lease_rows = [
        rows.add(ObjectKind.LEASE, _lease_fields(lease)) for lease in objects.leases
    ]
    if lease_rows:
        try:
            capture = actions.capture_leases(objects)
        except actions.failures as error:
            for row in lease_rows:
                _failed(row, error)
    if lease_rows and capture is None:
        # The VMs carry the MACs that key a nameless lease; keep them for a rerun.
        _blocked(
            [
                rows.add(ObjectKind.VM, _entity_fields(objects, vm))
                for vm in objects.vms
            ],
            BLOCKED_BY_CAPTURE,
        )
    else:
        _delete_vms(rows, actions)
    vms_gone = rows.gone(ObjectKind.VM)
    image_rows = [
        rows.add(ObjectKind.IMAGE, _entity_fields(objects, image))
        for image in objects.images
    ]
    if vms_gone:
        for image, row in zip(objects.images, image_rows, strict=True):
            _attempt(
                row,
                CleanupOutcome.DELETED,
                lambda image=image, row=row: actions.delete_image(
                    image, str(row[ReportField.INFRA])
                ),
                actions.failures,
            )
        _release_leases(rows, capture, actions)
    else:
        _blocked(image_rows, BLOCKED_BY_VMS)
        _blocked(
            [row for row in lease_rows if ReportField.OUTCOME not in row],
            BLOCKED_BY_VMS,
        )
    if objects.state:
        state_row = rows.add(ObjectKind.STATE)
        if rows.gone(ObjectKind.VM, ObjectKind.IMAGE, ObjectKind.LEASE):
            _attempt(
                state_row,
                CleanupOutcome.DELETED,
                lambda: actions.remove_state(objects.cluster),
                actions.failures,
            )
        else:
            _blocked([state_row], BLOCKED_BY_OBJECTS)
    if objects.pair is not None:
        pair = objects.pair
        pair_row = rows.add(ObjectKind.PAIR, _pair_fields(pair))
        if not rows.gone(ObjectKind.VM, ObjectKind.IMAGE, ObjectKind.LEASE):
            _blocked([pair_row], BLOCKED_BY_OBJECTS)
        elif not rows.gone(ObjectKind.STATE):
            _blocked([pair_row], BLOCKED_BY_STATE)
        else:
            dispatch = None
            try:
                dispatch = actions.begin_dns(pair)
            except actions.failures as error:
                _failed(pair_row, error)
            if dispatch is not None:
                if dispatch.pending is not None:
                    deferred.append(_DeferredPair(pair_row, pair, dispatch.pending))
                else:
                    _finish_pair(
                        pair_row, pair, dispatch.proof, actions, vm_count, image_count
                    )
    return rows


def apply(plan: Plan, inventory: Inventory, actions: CleanupActions) -> tuple[Row, ...]:
    """Delete every dangling cluster's objects, one cluster at a time.

    A failure stays on its own object; later objects of the same cluster that
    depend on it are BLOCKED, and every other cluster still runs. Dispatched
    DNS deletes of all clusters run at once and are awaited together after the
    passes, so the DNS step takes the slowest cluster's time, not the sum.

    :param plan: The published plan.
    :param inventory: The inventory the plan was built from.
    :param actions: The job's writers.
    :returns: One row per object of every dangling cluster, in apply order.
    """
    vm_count = len(inventory.of(PrismKind.VM))
    image_count = len(inventory.of(PrismKind.IMAGE))
    result: list[Row] = []
    deferred: list[_DeferredPair] = []
    for cluster in plan.clusters:
        if not cluster.dangling:
            continue
        rows = _apply_cluster(cluster, actions, vm_count, image_count, deferred)
        for kind in ObjectKind:
            result.extend(rows.rows.get(kind, ()))
    if deferred:
        outcomes = actions.finish_dns(tuple(item.pending for item in deferred))
        for item, outcome in zip(deferred, outcomes, strict=True):
            if isinstance(outcome, Mapping):
                _finish_pair(
                    item.row, item.pair, outcome, actions, vm_count, image_count
                )
            else:
                _failed(item.row, outcome)
    for tag in plan.unused_tags:
        row: Row = {ReportField.KIND: ObjectKind.TAG.value, **_tag_fields(tag)}
        result.append(row)
        _attempt(
            row,
            CleanupOutcome.DELETED,
            lambda tag=tag: actions.delete_tag(tag),
            actions.failures,
        )
    return tuple(result)


def remove_directories(
    plan: Plan, rows: Sequence[Row], fresh: Inventory, actions: CleanupActions
) -> tuple[Row, ...]:
    """Delete each dangling cluster's installer directories once it is gone.

    A directory may be the only record of a failed install's infrastructure
    ID, so it goes last, and only when the fresh read shows no retained state
    or pair of the cluster, every apply row of the cluster gone and absent,
    and no VM, image or lease that carries an ID the cluster or one of its
    directories names. Kept clusters' directories are never touched.

    :param plan: The published plan.
    :param rows: Rows from apply.
    :param fresh: Every source read again after apply.
    :param actions: The job's writers.
    :returns: One row per planned directory of every dangling cluster.
    """
    result: list[Row] = []
    for cluster in plan.clusters:
        objects = cluster.objects
        if not cluster.dangling or not objects.directories:
            continue
        name = objects.cluster
        ids = objects.claimed_ids()
        gone = (
            name not in fresh.retained
            and all(pair.cluster != name for pair in fresh.pairs)
            and all(
                row[ReportField.OUTCOME] in GONE and not _present(row, fresh)
                for row in rows
                if row[ReportField.CLUSTER] == name
            )
        )
        claimed = any(_claims(entity, set(ids)) for entity in fresh.entities) or any(
            lease.hostname is not None
            and any(lease.hostname.startswith(infra + "-") for infra in ids)
            for lease in fresh.leases
        )
        for directory in objects.directories:
            row: Row = {
                ReportField.KIND: ObjectKind.DIRECTORY.value,
                ReportField.CLUSTER: name,
                **_directory_fields(directory),
            }
            result.append(row)
            if not gone:
                _blocked([row], BLOCKED_BY_CLUSTER)
            elif claimed:
                _blocked([row], BLOCKED_BY_CLAIM)
            else:
                _attempt(
                    row,
                    CleanupOutcome.DELETED,
                    lambda name=name, directory=directory: actions.remove_directory(
                        name, directory
                    ),
                    actions.failures,
                )
    return tuple(result)


def _present(row: Row, fresh: Inventory) -> bool:
    """Return whether a row's object is still present in a fresh inventory.

    :param row: Result row of one object.
    :param fresh: Inventory read again after the pass.
    :returns: True when the fresh read still shows the object; an installer
        directory counts as present when the volume was not read.
    """
    kind = ObjectKind(row[ReportField.KIND])
    cluster = row[ReportField.CLUSTER]
    if kind in (ObjectKind.VM, ObjectKind.IMAGE):
        return any(entity.uuid == row[ReportField.UUID] for entity in fresh.entities)
    if kind is ObjectKind.LEASE:
        return any(lease.mac == row[ReportField.MAC] for lease in fresh.leases)
    if kind is ObjectKind.STATE:
        return cluster in fresh.retained
    if kind is ObjectKind.DIRECTORY:
        return fresh.directories is None or any(
            directory.name == row[ReportField.NAME] for directory in fresh.directories
        )
    if kind is ObjectKind.TAG:
        return any(tag.object_id == row[ReportField.OBJECT_ID] for tag in fresh.tags)
    return any(pair.cluster == cluster for pair in fresh.pairs)


def verify(plan: Plan, rows: Sequence[Row], fresh: Inventory) -> dict[str, object]:
    """Prove every planned object absent and every kept cluster unchanged.

    Each row gains verifiedAbsent from the fresh read.

    :param plan: The published plan.
    :param rows: Rows from apply.
    :param fresh: Every source read again after apply.
    :returns: Left objects, kept clusters whose objects changed, and whether
        the pass is complete: nothing left, every row gone and no undecided
        cluster.
    """
    left = []
    for row in rows:
        row[ReportField.VERIFIED_ABSENT] = not _present(row, fresh)
        if not row[ReportField.VERIFIED_ABSENT]:
            left.append(
                {
                    key: row.get(key)
                    for key in (
                        ReportField.KIND,
                        ReportField.CLUSTER,
                        ReportField.NAME,
                        ReportField.MAC,
                        ReportField.UUID,
                    )
                }
            )
    after = {
        cluster.objects.cluster: cluster.objects
        for cluster in build_plan(fresh).clusters
    }
    changed = sorted(
        cluster.objects.cluster
        for cluster in plan.clusters
        if not cluster.dangling
        and _identity(after.get(cluster.objects.cluster)) != _identity(cluster.objects)
    )
    return {
        ReportField.LEFT: left,
        ReportField.KEPT: {
            cluster.objects.cluster: cluster.verdict.value
            for cluster in plan.clusters
            if not cluster.dangling
        },
        ReportField.KEPT_CHANGED: changed,
        ReportField.COMPLETE: not left
        and all(row[ReportField.OUTCOME] in GONE for row in rows)
        and not any(cluster.verdict in UNDECIDED for cluster in plan.clusters),
    }


def unverified(error: BaseException) -> dict[str, object]:
    """Return the verification of a pass whose fresh read failed.

    :param error: The exception the fresh read raised.
    :returns: An incomplete verification that names the failure.
    """
    return {ReportField.FAILURE: _failure_text(error), ReportField.COMPLETE: False}


def _identity(objects: ClusterObjects | None) -> tuple[object, ...]:
    """Return the object identities a kept cluster must still show.

    :param objects: The cluster's objects, or None when none are left.
    :returns: VM and image UUIDs, state presence and the pair slot; for None
        the same as for a cluster with no object, which build_plan omits.
    """
    if objects is None:
        return (), (), False, None
    return (
        tuple(sorted(vm.uuid for vm in objects.vms)),
        tuple(sorted(image.uuid for image in objects.images)),
        objects.state,
        None if objects.pair is None else (objects.pair.block, objects.pair.slot),
    )
