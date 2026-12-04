"""Define toolbox-specific execution identity and controlled gate failures."""

import re
from dataclasses import dataclass
from typing import Final

SHA256: Final = re.compile(r"sha256:[0-9a-f]{64}")


class GateBlocked(RuntimeError):
    """Report a missing toolbox prerequisite without exposing input values."""


@dataclass(frozen=True, slots=True)
class RunIdentity:
    """Bind toolbox evidence to its source, pipeline, runner and image."""

    commit: str
    standards_revision: str
    pipeline_id: str
    runner_id: str
    runner_digest: str
