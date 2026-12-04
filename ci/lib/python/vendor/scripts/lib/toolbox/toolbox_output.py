"""Persist bounded, sanitized diagnostics for native toolbox stages.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import argparse
import json
import logging
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from time import monotonic
from typing import Final

from scripts.lib.diagnostics import DiagnosticFormatter

from .toolbox_process import (
    REDACTED,
    RETAINED_TAIL_CHARACTERS,
    TIMEOUT_EXIT,
    NativeCommandError,
    OutputRedactor,
)
from .toolbox_signals import defer_recoverable_signals

NativeRunner = Callable[..., subprocess.CompletedProcess[str]]
LOG_FORMATS: Final = ("text", "json")
LOG_LEVELS: Final = ("debug", "info", "warning", "error")
DEFAULT_LOG_FORMAT: Final = LOG_FORMATS[0]
DEFAULT_LOG_LEVEL: Final = LOG_LEVELS[1]
DEFAULT_RUN_ID: Final = "not-provided"


def emit_json(
    document: Mapping[str, object], *, on_written: Callable[[], None] | None = None
) -> None:
    """Print one final JSON result on stdout while deferring termination signals.

    Keys are sorted and NaN is rejected, so the same result prints the same
    bytes; a SIGINT or SIGTERM arriving during the write is handled after it.

    :param document: JSON-compatible result fields.
    :param on_written: Optional bookkeeping run inside the same deferred block
        right after the write, for example marking the result as emitted.
    """
    text = json.dumps(document, sort_keys=True, allow_nan=False)
    with defer_recoverable_signals():
        print(text, flush=True)
        if on_written is not None:
            on_written()


class SingleJsonOutput:
    """Write at most one final JSON document to stdout per invocation.

    Example: emit({"a": 1}) prints {"a": 1} and sets emitted; a second emit
    prints nothing. emit(document, final=True) also sets final_emitted, which
    finish_after_final_document reads. The flags are set inside emit_json's
    signal-deferred block, so a SIGINT or SIGTERM held during the write sees
    them set.
    """

    def __init__(self) -> None:
        """Start with nothing written."""
        self.emitted = False
        self.final_emitted = False

    def emit(self, document: Mapping[str, object], *, final: bool = False) -> None:
        """Write the document once through emit_json.

        :param document: JSON-compatible preview, result or retained identities.
        :param final: True for the command's complete result; False for a
            refusal, failure evidence or interruption document.
        """
        if self.emitted:
            return
        emit_json(
            document, on_written=self._mark_final if final else self._mark_emitted
        )

    def _mark_emitted(self) -> None:
        """Record the write inside the same signal-deferred block."""
        self.emitted = True

    def _mark_final(self) -> None:
        """Record the write of the complete result inside the deferred block."""
        self.emitted = True
        self.final_emitted = True


@contextmanager
def finish_after_final_document(output: SingleJsonOutput) -> Iterator[None]:
    """End normally when a deferred signal arrives after the final result.

    emit_json holds SIGINT and SIGTERM during the write and raises them right
    after it. Inside this block, KeyboardInterrupt or SystemExit is swallowed
    only when output.final_emitted is True, because that document is the
    command's complete result. After a refusal or failure document the
    signal propagates, so the command exits with the signal's status.

    :param output: The command's single JSON output.
    :raises KeyboardInterrupt: No final document was written.
    :raises SystemExit: No final document was written.
    """
    try:
        yield
    except (KeyboardInterrupt, SystemExit):
        if not output.final_emitted:
            raise


def add_logging_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the four options whose values configure_logging receives.

    Example: --log-format json --log-level debug --run-id job-42.

    :param parser: Command parser that gains --log-format, --log-level,
        --log-file and --run-id.
    """
    parser.add_argument("--log-format", choices=LOG_FORMATS, default=DEFAULT_LOG_FORMAT)
    parser.add_argument("--log-level", choices=LOG_LEVELS, default=DEFAULT_LOG_LEVEL)
    parser.add_argument(
        "--log-file", type=Path, help="optional private diagnostic file"
    )
    parser.add_argument(
        "--run-id", default=DEFAULT_RUN_ID, help="diagnostic correlation ID"
    )


def configure_logging(
    log_format: str,
    log_level: str,
    run_id: str,
    log_file: Path | None,
) -> None:
    """Configure one diagnostic stream and optional owned file sink."""
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file is not None:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    for handler in handlers:
        handler.setFormatter(DiagnosticFormatter(log_format, run_id))
    logging.basicConfig(level=log_level.upper(), handlers=handlers, force=True)


def sanitized_tail(
    output: str, secrets: Sequence[str], *, limit: int = RETAINED_TAIL_CHARACTERS
) -> str:
    """Sanitize the complete capture, clip it, then sanitize the clipped tail.

    Clipping first can cut a secret or a ``password:`` label so masking no
    longer matches: ``password: hunter2`` clipped to ``ssword: hunter2`` kept
    ``hunter2``. Clipping can also expose a label the first pass skipped:
    ``xpassword: hunter2`` clipped to ``password: hunter2``. The second pass
    masks it; the last clip can then remove only part of that label. Text that
    fits after the first pass is returned unchanged by the second.

    :param output: Complete bounded native capture that may contain private values.
    :param secrets: Explicit nonempty values that may not reach evidence.
    :param limit: Positive maximum number of characters to keep.
    :returns: At most ``limit`` characters of sanitized diagnostic text.
    :raises ValueError: ``limit`` is not positive; ``text[-0:]`` keeps everything.
    """
    if limit <= 0:
        raise ValueError("sanitized tail limit must be positive")
    sanitized = sanitize_output(output, secrets)
    if len(sanitized) <= limit:
        return sanitized
    return sanitize_output(sanitized[-limit:], secrets)[-limit:]


def stage_log_path(output: Path, stage: str) -> Path:
    """Name the controlled log file of one native stage.

    :param output: Owned evidence directory for controlled stage logs.
    :param stage: Controlled stage name, for example ``build``.
    :returns: ``<output>/<stage>.log``.
    """
    return output / (stage + ".log")


def sanitize_output(output: str, secrets: Sequence[str]) -> str:
    """Replace explicit secrets and labelled passwords in diagnostic text.

    :param output: Native diagnostic text that may contain private values.
    :param secrets: Explicit nonempty values that may not reach evidence.
    :returns: Diagnostic text with each supplied value removed.
    """
    sanitized = output
    for value in secrets:
        if value:
            sanitized = sanitized.replace(value, REDACTED)
    return re.sub(
        r"(\bpassword:[ \t]*)(\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s]+)",
        lambda match: match.group(1) + REDACTED,
        sanitized,
        flags=re.IGNORECASE,
    )


def sanitize_json(value: object, secrets: Sequence[str]) -> object:
    """Apply sanitize_output to every string inside a decoded JSON value.

    Sanitizing encoded JSON text can break it: the labelled-password rule
    consumes the closing quote and comma after a value. Sanitizing each string
    before encoding keeps the result valid JSON.

    :param value: Decoded JSON value: dict, list, str, number, bool or None.
    :param secrets: Explicit nonempty values that may not reach evidence.
    :returns: The same structure with every string sanitized; keys unchanged.
    """
    if isinstance(value, str):
        return sanitize_output(value, secrets)
    if isinstance(value, dict):
        return {key: sanitize_json(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_json(item, secrets) for item in value]
    return value


@dataclass
class StageOutput:
    """Run native stages against one deadline and retain bounded evidence.

    :param output: Owned evidence directory for controlled stage logs.
    :param secrets: Explicit secret values removed from streamed and final output.
    :param deadline: Monotonic deadline shared by non-cleanup operations.
    :param execute: Injected bounded native command runner.
    :param count_warnings: Project warning counter applied to successful output.
    :param now: Injected monotonic clock for deterministic deadline tests.
    """

    output: Path
    secrets: tuple[str, ...]
    deadline: float
    execute: NativeRunner
    count_warnings: Callable[[str], int]
    now: Callable[[], float] = monotonic
    warnings: int = field(default=0, init=False)

    def run(
        self,
        stage: str,
        arguments: Sequence[str],
        *,
        secret: str | None = None,
        timeout: int = 3600,
        cleaning: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Execute one controlled stage and persist its sanitized diagnostics.

        :param stage: Controlled artifact filename prefix.
        :param arguments: Native argument vector without shell interpolation.
        :param secret: Optional private standard input for registry login.
        :param timeout: Maximum duration for this stage in seconds.
        :param cleaning: Use an independent cleanup bound after the main deadline.
        :returns: Successful native command result.
        :raises NativeCommandError: Execution fails or its deadline has expired.
        """
        remaining = (
            timeout if cleaning else min(timeout, int(self.deadline - self.now()))
        )
        if remaining <= 0:
            raise NativeCommandError(
                "toolbox operation deadline exceeded", TIMEOUT_EXIT
            )
        log = stage_log_path(self.output, stage)
        log.write_text("", encoding="utf-8")

        def retain(sanitized: str) -> None:
            """Append safe streamed output while keeping the artifact bounded."""
            with log.open("a", encoding="utf-8") as destination:
                destination.write(sanitized)
            if log.stat().st_size > 2 * RETAINED_TAIL_CHARACTERS:
                log.write_text(
                    sanitized_tail(log.read_text(encoding="utf-8"), self.secrets),
                    encoding="utf-8",
                )
            if stage == "build":
                print(sanitized.rstrip(), file=sys.stderr, flush=True)

        redactor = OutputRedactor(
            self.secrets,
            retain,
            sanitize_line=lambda text: sanitize_output(text, self.secrets),
        )
        try:
            result = self.execute(
                arguments,
                input_text=secret,
                timeout=remaining,
                on_output=redactor.feed,
            )
        except NativeCommandError as error:
            redactor.finish()
            log.write_text(
                sanitized_tail(error.capture, self.secrets), encoding="utf-8"
            )
            raise
        except BaseException:
            redactor.finish()
            raise
        redactor.finish()
        log.write_text(sanitized_tail(result.stdout, self.secrets), encoding="utf-8")
        self.warnings += self.count_warnings(result.stdout)
        return result


MODE_KEY: Final = "mode"
"""JSON key whose value is an OutputMode in an operator command's document."""


class OutputMode(StrEnum):
    """Name the mode field of an operator command's JSON document.

    PREVIEW marks a read-only result; APPLY marks the result of a mutation.
    """

    PREVIEW = "preview"
    APPLY = "apply"


class Outcome(StrEnum):
    """Name the outcome field of an operator command's JSON document.

    VERIFIED: the result was read back. UNVERIFIED: the operation failed after
    it may have changed Prism; read back the printed identities. INTERRUPTED:
    a signal stopped it. REFUSED: a check stopped it before the change.
    """

    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    INTERRUPTED = "interrupted"
    REFUSED = "refused"
