"""Render shared controlled diagnostics as text or JSON.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import json
import logging
import re
from dataclasses import dataclass
from typing import Final

# [^\S\n]* stays on one line and [A-Za-z] takes one letter (.* absorbs the rest),
# so each line is scanned once; \s* or [A-Za-z]+ here backtracks in O(n^2).
WARNING: Final = re.compile(
    r"^(?:[^\S\n]*WARNING(?:\s|$)|.*(?:"
    r"\bwarning(?:s)?(?::|\s+-)|[A-Za-z]Warning:|\[warning\]|"
    r"[\"']?level[\"']?\s*[:=]\s*[\"']?warning\b))",
    re.IGNORECASE | re.MULTILINE,
)
# --log-format value DiagnosticFormatter renders as JSON; other values use TEXT_FORMAT.
JSON_STYLE: Final = "json"
TEXT_FORMAT: Final = "%(levelname)s %(message)s"
# JSON keys DiagnosticFormatter.format writes.
LEVEL_KEY: Final = "level"
RUN_ID_KEY: Final = "run_id"
MESSAGE_KEY: Final = "message"
# Warning lines written by this repository's own loggers: DiagnosticFormatter
# TEXT_FORMAT ("WARNING <message>") or JSON, and ci_log JSON from
# scripts/lib/bash/core/runtime.bash. test_diagnostics renders real ci_log
# output, so a change to its keys fails the unit tests.
OWNED_TEXT_PREFIX: Final = logging.getLevelName(logging.WARNING) + " "
OWNED_JSON_LEVEL: Final = logging.getLevelName(logging.WARNING).lower()
PYTHON_JSON_KEYS: Final = frozenset({LEVEL_KEY, RUN_ID_KEY, MESSAGE_KEY})
BASH_JSON_KEYS: Final = frozenset(
    {"timestamp", LEVEL_KEY, "runId", "component", "event", MESSAGE_KEY}
)


def warning_count(text: str) -> int:
    """Count actual warning-bearing diagnostic lines.

    :param text: Captured native command diagnostics.
    :returns: Number of observed warning lines.
    """
    return len(WARNING.findall(text))


OTHER_PROGRAM_WARNINGS_NOTE: Final = "other-program-warnings.tsv"
"""Persisted note naming how many warning lines each writer class produced."""


def _owned_warning(line: str) -> bool:
    """Report whether one warning line came from this repository's loggers.

    :param line: One line already matched by WARNING.
    :returns: True for DiagnosticFormatter or ci_log output.
    """
    if line.startswith(OWNED_TEXT_PREFIX):
        return True
    if not line.startswith("{"):
        return False
    try:
        document = json.loads(line)
    except ValueError:
        return False
    return (
        isinstance(document, dict)
        and document.get(LEVEL_KEY) == OWNED_JSON_LEVEL
        and frozenset(document) in (PYTHON_JSON_KEYS, BASH_JSON_KEYS)
    )


def classify_warnings(text: str) -> tuple[int, int]:
    """Split warning lines by writer.

    Each line is matched by WARNING on its own. For single-line diagnostics,
    owned + other equals warning_count; a warning_count match whose ``\\s+-``
    spans a newline is not reproduced.

    :param text: Captured output that can mix our log lines with other programs'.
    :returns: (owned, other): lines our loggers wrote; lines another program wrote.
    """
    owned = other = 0
    for line in text.split("\n"):
        if WARNING.match(line) is None:
            continue
        if _owned_warning(line):
            owned += 1
        else:
            other += 1
    return owned, other


@dataclass(slots=True)
class WarningTally:
    """Accumulate warning lines by writer across several command outputs.

    Pass an instance where a ``Callable[[str], int]`` warning counter is expected:
    it returns only the owned count and keeps the other-program count.

    :param owned: Lines written by this repository's loggers.
    :param other: Lines written by any other program, such as openshift-install.
    """

    owned: int = 0
    other: int = 0

    def __call__(self, text: str) -> int:
        """Classify one output and return its owned warning count.

        :param text: One command's captured output.
        :returns: Owned warning lines in this output.
        """
        owned, other = classify_warnings(text)
        self.owned += owned
        self.other += other
        return owned

    def note_text(self) -> str:
        """Render the persisted note: one header and the owned/other counts."""
        return (
            "source\tlines\nnative-commands-owned\t"
            + str(self.owned)
            + "\nnative-commands-other\t"
            + str(self.other)
            + "\n"
        )


class DiagnosticFormatter(logging.Formatter):
    """Render controlled messages as text or valid JSON diagnostics."""

    def __init__(self, style: str, run_id: str) -> None:
        """Bind explicit formatting inputs.

        :param style: Selected text or JSON format.
        :param run_id: Caller-visible correlation ID.
        """
        super().__init__(TEXT_FORMAT)
        self.style, self.run_id = style, run_id

    def format(self, record: logging.LogRecord) -> str:
        """Render one diagnostic without interpolating untrusted raw exceptions.

        :param record: Controlled library diagnostic.
        :returns: One text or JSON line.
        """
        if self.style == JSON_STYLE:
            return json.dumps(
                {
                    LEVEL_KEY: record.levelname.lower(),
                    RUN_ID_KEY: self.run_id,
                    MESSAGE_KEY: record.getMessage(),
                },
                sort_keys=True,
            )
        return super().format(record)
