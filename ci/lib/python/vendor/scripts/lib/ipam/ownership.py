"""Describe address ownership independently of transport and executable adapters.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import hashlib
import re
from collections.abc import Mapping
from typing import Final, TypeGuard

from . import client
from .configuration import dns_label, positive_integer
from .models import NETBOX_RESERVED_STATUS, Block, IpamError, PairState

ROLES: Final = ("api", "ingress")
DNS_PREFIX: Final = {"api": "api.", "ingress": "apps."}
RANGES: Final = "/ipam/ip-ranges/"
ADDRESSES: Final = client.ADDRESSES
TAGS: Final = "/extras/tags/"
TAGGED_ITEMS: Final = "tagged_items"
PREFIXES: Final = "/ipam/prefixes/"
# A cluster tag is <manager>-cluster-<leading hex digits of sha256(FQDN)>.
CLUSTER_TAG_INFIX: Final = "-cluster-"
CLUSTER_TAG_DIGEST_LENGTH: Final = 20
SLOT_TAG_INFIX: Final = "-slot-"


def valid_fqdn(value: object) -> TypeGuard[str]:
    """Require canonical full cluster ownership, including a base domain."""
    return (
        isinstance(value, str)
        and len(value) <= 253
        and len(value.split(".")) >= 3
        and all(dns_label(label) for label in value.split("."))
    )


def reference_id(value: object) -> int | None:
    """Read an optional existing native foreign key without inventing scope."""
    if value is None:
        return None
    if not isinstance(value, Mapping) or not positive_integer(value.get("id")):
        raise IpamError("NetBox returned invalid scope metadata")
    return value["id"]


def slugs(record: Mapping[str, object]) -> frozenset[str]:
    """Require unambiguous native tag references before evaluating ownership."""
    values = record.get("tags")
    if not isinstance(values, list) or any(
        not isinstance(tag, Mapping)
        or not positive_integer(tag.get("id"))
        or not isinstance(tag.get("slug"), str)
        for tag in values
    ):
        raise IpamError("NetBox returned invalid ownership tags")
    result = frozenset(tag["slug"] for tag in values)
    if len(result) != len(values):
        raise IpamError("NetBox returned duplicate ownership tags")
    return result


def block_tag(manager: str, block: Block) -> str:
    """Derive the fixed tag identifying one configured block."""
    return named_block_tag(manager, block.name)


def named_block_tag(manager: str, name: str) -> str:
    """Return the canonical ownership tag for a discovered block name.

    :param manager: Existing pool manager identity.
    :param name: Observed or derived block name; empty selects the tag prefix.
    :returns: The same tag used by configured block writers.
    """
    return manager + "-block-" + name


def state_tag(manager: str, state: PairState) -> str:
    """Return the canonical assignment-state tag.

    :param manager: Existing pool manager identity.
    :param state: Validated pair assignment state.
    :returns: Ownership state used by address writers and readers.
    """
    return manager + "-state-" + state.value


def range_tags(manager: str, block: Block, *, ready: bool) -> frozenset[str]:
    """Express range readiness separately from pair assignment."""
    return frozenset(
        (
            manager,
            block_tag(manager, block),
            manager + "-pool-" + ("ready" if ready else "preparing"),
        )
    )


def cluster_tag(manager: str, cluster: str) -> str:
    """Derive one stable ownership tag from the complete canonical cluster FQDN."""
    return (
        manager
        + CLUSTER_TAG_INFIX
        + hashlib.sha256(cluster.encode()).hexdigest()[:CLUSTER_TAG_DIGEST_LENGTH]
    )


def is_cluster_tag(manager: str, tag: Mapping[str, object]) -> bool:
    """Recognize one cluster's ownership tag as _claim creates it.

    :param manager: Configured pool manager prefixing every tag it creates.
    :param tag: Native NetBox tag record.
    :returns: Whether the slug is a cluster_tag of this manager and the name
        equals the slug.
    """
    slug = tag.get("slug")
    return (
        isinstance(slug, str)
        and tag.get("name") == slug
        and re.fullmatch(
            re.escape(manager + CLUSTER_TAG_INFIX)
            + "[0-9a-f]{"
            + str(CLUSTER_TAG_DIGEST_LENGTH)
            + "}",
            slug,
        )
        is not None
    )


def address_tags(
    manager: str, block: Block, slot: int, role: str, cluster: str = ""
) -> frozenset[str]:
    """Build the stable manager, block, slot, role, state, and full-owner tags."""
    result = {
        manager,
        block_tag(manager, block),
        slot_tag(manager, slot),
        manager + "-role-" + role,
        state_tag(manager, PairState.ASSIGNED if cluster else PairState.UNASSIGNED),
    }
    if cluster:
        result.add(cluster_tag(manager, cluster))
    return frozenset(result)


def slot_tag(manager: str, slot: int) -> str:
    """Keep the historical slot-tag bytes shared by writers and discovery.

    :param manager: Existing pool manager identity.
    :param slot: Stable slot number.
    :returns: The canonical tag, including its original two-digit minimum width.
    """
    return f"{manager}{SLOT_TAG_INFIX}{slot:02d}"


def address_slot(manager: str, record: Mapping[str, object]) -> int:
    """Read exactly one canonical positive slot from an observed address.

    :param manager: Existing pool manager identity.
    :param record: Native address with complete ownership tags.
    :returns: The stable slot written by address_tags.
    :raises IpamError: Slot ownership is missing, ambiguous or malformed.
    """
    prefix = manager + SLOT_TAG_INFIX
    values = [tag for tag in slugs(record) if tag.startswith(prefix)]
    if len(values) != 1:
        raise IpamError("Managed address must identify exactly one stable slot")
    value = values[0][len(prefix) :]
    if not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise IpamError("Managed address slot is invalid")
    slot = int(value)
    if values[0] != slot_tag(manager, slot):
        raise IpamError("Managed address slot encoding differs from its writer")
    return slot


def description(manager: str, slot: int, role: str, cluster: str = "") -> str:
    """Communicate creator, cluster or reservation, and endpoint purpose."""
    owner = cluster.split(".", 1)[0] if cluster else f"reserved{slot:02d}"
    return f"{manager}-{owner}-{role}"


def record_cluster(record: Mapping[str, object], role: str) -> str:
    """Decode full ownership from metadata; reject ambiguous DNS-name values."""
    name = record.get("dns_name")
    if name == "":
        return ""
    prefix = DNS_PREFIX[role]
    if not isinstance(name, str) or not name.startswith(prefix):
        raise IpamError("VIP ownership metadata has an invalid full cluster name")
    cluster = name[len(prefix) :]
    if not valid_fqdn(cluster):
        raise IpamError("VIP ownership metadata has an invalid full cluster name")
    return cluster


def address_document(
    manager: str,
    block: Block,
    offset: int,
    vrf: int | None,
    tag_ids: Mapping[str, int],
    cluster: str = "",
) -> dict[str, object]:
    """Render one reviewed reservation; native role and interface stay unset."""
    slot, role = block.first_slot + offset // 2, ROLES[offset % 2]
    return {
        "address": str(block.start_address + offset) + "/32",
        "status": NETBOX_RESERVED_STATUS,
        "role": None,
        "vrf": vrf,
        "assigned_object_type": None,
        "assigned_object_id": None,
        "description": description(manager, slot, role, cluster),
        "dns_name": DNS_PREFIX[role] + cluster if cluster else "",
        "tags": [
            tag_ids[tag]
            for tag in sorted(address_tags(manager, block, slot, role, cluster))
        ],
    }


def pair_documents(
    manager: str,
    block: Block,
    pair: Mapping[str, object],
    vrf: int | None,
    tag_ids: Mapping[str, int],
    cluster: str = "",
) -> list[dict[str, object]]:
    """Render both stable-slot endpoints in role order using their existing IDs."""
    documents = []
    for index, role in enumerate(ROLES):
        document = address_document(
            manager,
            block,
            (pair["slot"] - block.first_slot) * 2 + index,
            vrf,
            tag_ids,
            cluster,
        )
        document["id"] = pair[role]["objectId"]
        documents.append(document)
    return documents


def range_document(
    manager: str,
    block: Block,
    vrf: int | None,
    tag_ids: Mapping[str, int],
    *,
    ready: bool,
) -> dict[str, object]:
    """Render one managed range without altering enclosing unrelated ranges."""
    return {
        "start_address": str(block.start_address) + "/32",
        "end_address": str(block.end_address) + "/32",
        "vrf": vrf,
        "status": NETBOX_RESERVED_STATUS,
        "description": manager + "-reserved-" + block.name,
        "tags": [
            tag_ids[tag] for tag in sorted(range_tags(manager, block, ready=ready))
        ],
    }
