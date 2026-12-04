"""Derive pair-scoped later-job restoration without changing unrelated inventory.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import copy
from collections.abc import Mapping

from scripts.lib.smoke.smoke import _assigned_inventory

from .models import IpamError, PairState
from .selection import pair_from_report

BLOCK_DYNAMIC_FIELDS = frozenset(
    ("pairs", "assignedPairs", "unassignedPairs", "inconsistentPairs")
)


def _block(report: Mapping[str, object], name: object) -> dict[str, object]:
    """Return exactly one named block from a validated inventory report."""
    blocks = report.get("blocks")
    if not isinstance(blocks, list):
        raise IpamError("Later recovery inventory blocks are invalid")
    matches = [
        item for item in blocks if isinstance(item, dict) and item.get("name") == name
    ]
    if len(matches) != 1:
        raise IpamError("Later recovery target block is ambiguous")
    return matches[0]


def _static_block(document: Mapping[str, object]) -> dict[str, object]:
    """Exclude only pair contents and their derived counters from comparison."""
    return {
        str(key): copy.deepcopy(value)
        for key, value in document.items()
        if key not in BLOCK_DYNAMIC_FIELDS
    }


def recovery_baseline(
    stage: Mapping[str, object], current: Mapping[str, object]
) -> dict[str, object]:
    """Return current inventory with only the recorded smoke pair restored.

    The original journal supplies immutable placeholder and ownership identity.
    The current report supplies every unrelated mapping, including allocations
    made after the origin failed. The target may be either the exact smoke claim
    or its exact original placeholder; every mixed or foreign state is rejected.
    """
    try:
        baseline = stage["baseline"]
        if (
            not isinstance(baseline, Mapping)
            or not isinstance(current, Mapping)
            or baseline.get("version") != 1
            or type(baseline.get("version")) is not int
            or current.get("version") != baseline.get("version")
            or baseline.get("issues") != []
            or current.get("issues") != []
            or current.get("manager") != baseline.get("manager")
        ):
            raise IpamError("Later recovery inventory authority is invalid")
        block_name = stage["block"]
        slot = stage["slot"]
        original_block = _block(baseline, block_name)
        current_block = _block(current, block_name)
        if _static_block(current_block) != _static_block(original_block):
            raise IpamError("Later recovery target block metadata changed")
        original_pair = pair_from_report(baseline, block_name, slot)
        current_pair = pair_from_report(current, block_name, slot)
        assigned_pair = pair_from_report(_assigned_inventory(stage), block_name, slot)
        if (
            original_pair.get("state") != PairState.UNASSIGNED.value
            or original_pair.get("clusterFqdn")
            or stage.get("api") != original_pair.get("api")
            or stage.get("ingress") != original_pair.get("ingress")
            or current_pair not in (original_pair, assigned_pair)
        ):
            raise IpamError("Later recovery target pair ownership changed")

        expected = copy.deepcopy(dict(current))
        expected_block = _block(expected, block_name)
        expected_pair = pair_from_report(expected, block_name, slot)
        if current_pair == assigned_pair:
            assigned_count = expected_block.get("assignedPairs")
            unassigned_count = expected_block.get("unassignedPairs")
            if (
                type(assigned_count) is not int
                or assigned_count < 1
                or type(unassigned_count) is not int
                or unassigned_count < 0
                or not isinstance(expected_pair, dict)
            ):
                raise IpamError("Later recovery target counters are invalid")
            expected_pair.clear()
            expected_pair.update(copy.deepcopy(dict(original_pair)))
            expected_block["assignedPairs"] = assigned_count - 1
            expected_block["unassignedPairs"] = unassigned_count + 1
        return expected
    except (KeyError, TypeError, ValueError, StopIteration):
        raise IpamError("Later recovery inventory evidence is invalid") from None
