"""Complete original caller input only from independently verified VIP ownership.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import copy
import re
from collections.abc import Mapping
from ipaddress import IPv4Interface

from .allocation import complete_request, fingerprint, verify_pair
from .configuration import dns_label, positive_integer
from .models import (
    AllocationOutcome,
    AllocationPhase,
    AllocationReceipt,
    Client,
    IpamError,
    PoolConfig,
)
from .ownership import ROLES, valid_fqdn
from .selection import parse_request


def accepted_allocation_receipt(
    document: object, config: PoolConfig
) -> AllocationReceipt:
    """Bind a stored successful receipt to separately trusted pool configuration.

    :param document: Decoded allocation evidence, never a source of configuration.
    :param config: Reviewed block configuration loaded independently by the caller.
    :returns: Detached successful evidence ready for fresh ownership verification.
    :raises IpamError: Receipt structure or completion evidence is invalid.
    """
    if not isinstance(document, Mapping) or not isinstance(config, PoolConfig):
        raise IpamError("Stored allocation requires a receipt and trusted inventory")
    patterns = {
        "sourceCommit": r"[0-9a-f]{40}",
        "pipelineId": r"[1-9][0-9]*",
        "jobId": r"[1-9][0-9]*",
        "submittedInputSha256": r"[0-9a-f]{64}",
        "resolvedInputSha256": r"[0-9a-f]{64}",
    }
    writes = document.get("writes")
    if (
        type(document.get("version")) is not int
        or document["version"] != 1
        or document.get("operation") != "allocate"
        or document.get("outcome")
        not in (AllocationOutcome.ASSIGNED.value, AllocationOutcome.NO_OP.value)
        or document.get("phase") != AllocationPhase.COMPLETE.value
        or document.get("observationPhase") != AllocationPhase.FINAL_READBACK.value
        or document.get("issues") != []
        or not valid_fqdn(document.get("clusterFqdn"))
        or not dns_label(document.get("block"))
        or not positive_integer(document.get("slot"))
        or type(writes) is not int
        or writes < 0
        or (document.get("outcome") == AllocationOutcome.NO_OP.value and writes != 0)
        or any(
            not isinstance(document.get(key), str)
            or re.fullmatch(pattern, document[key]) is None
            for key, pattern in patterns.items()
        )
    ):
        raise IpamError("Stored allocation receipt is incomplete or inconsistent")
    for role in ROLES:
        endpoint = document.get(role)
        if (
            not isinstance(endpoint, Mapping)
            or endpoint.keys() != {"objectId", "address", "description"}
            or not positive_integer(endpoint.get("objectId"))
            or not isinstance(endpoint.get("address"), str)
            or not isinstance(endpoint.get("description"), str)
            or not endpoint["description"]
        ):
            raise IpamError("Stored allocation endpoint is malformed")
        try:
            address = IPv4Interface(endpoint["address"])
            if address.network.prefixlen != 32 or str(address) != endpoint["address"]:
                raise ValueError
        except ValueError:
            raise IpamError("Stored allocation endpoint is malformed") from None
    return AllocationReceipt(copy.deepcopy(dict(document)), config)


def complete_verified_request(
    submitted: Mapping[str, object],
    receipt: AllocationReceipt,
    client: Client,
    *,
    require_assignment: bool = True,
) -> dict[str, object]:
    """Fill only network and VIP values after one fresh ownership observation.

    :param submitted: Original validated caller mapping, before renderer defaults.
    :param receipt: Successful allocation evidence with separately trusted inventory.
    :param client: Provider used only by the existing GET-only pair verifier.
    :param require_assignment: Require the original owner, or prove its absence.
    :returns: Private completed caller input; never persisted or printed here.
    :raises IpamError: Caller, receipt or independently observed mapping disagrees.
    """
    if not isinstance(receipt, AllocationReceipt) or not isinstance(
        receipt.config, PoolConfig
    ):
        raise IpamError("Caller completion requires trusted allocation evidence")
    accepted = accepted_allocation_receipt(receipt.to_dict(), receipt.config)
    document = accepted.to_dict()
    request = parse_request(submitted)
    if (
        request.cluster != document["clusterFqdn"]
        or fingerprint(submitted) != document["submittedInputSha256"]
    ):
        raise IpamError("Original caller differs from the allocation receipt")
    verified = verify_pair(accepted, client, require_assignment=require_assignment)
    pair = verified.to_dict()
    api, ingress = (IPv4Interface(pair[role]["address"]).ip for role in ROLES)
    if (
        request.cluster != pair["clusterFqdn"]
        or (request.network is not None and request.network != verified.network)
        or (request.api is not None and request.api != api)
        or (request.ingress is not None and request.ingress != ingress)
    ):
        raise IpamError("Supplied caller values differ from verified VIP ownership")
    completed = complete_request(submitted, verified.network, api, ingress)
    if fingerprint(completed) != document["resolvedInputSha256"]:
        raise IpamError("Completed caller differs from the allocation receipt")
    return completed
