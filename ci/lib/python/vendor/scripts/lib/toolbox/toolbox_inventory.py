"""Compare declared and observed toolbox executable projections.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import hashlib
import json
from collections.abc import Sequence


def _names(values: object, field: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    """Require duplicate-free executable names and an explicit empty policy."""
    if (
        not isinstance(values, (list, tuple))
        or (not values and not allow_empty)
        or any(not isinstance(value, str) or not value for value in values)
        or len(set(values)) != len(values)
    ):
        raise ValueError(f"{field} must contain unique executable names")
    return tuple(value for value in values if isinstance(value, str))


def tool_inventory_hash(
    values: Sequence[str], field: str = "tools", *, allow_empty: bool = False
) -> str:
    """Hash a validated executable array independently of its order."""
    names = sorted(_names(values, field, allow_empty=allow_empty))
    return hashlib.sha256(json.dumps(names, separators=(",", ":")).encode()).hexdigest()


def compare_tool_sets(expected: Sequence[str], observed: Sequence[str]) -> bool:
    """Compare hashes of the required and observed executable arrays."""
    return tool_inventory_hash(expected, "expected tools") == tool_inventory_hash(
        observed, "observed tools", allow_empty=True
    )
