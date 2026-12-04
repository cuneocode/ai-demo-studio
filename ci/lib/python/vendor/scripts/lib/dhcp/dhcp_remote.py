"""Run bounded root commands on the DHCP host over the dhcp.access login.

dhcp_identity() copies the dedicated private key from DhcpAccess (read by
scripts/lib/dhcp/dhcp_access.py from the K8S_DEPLOYER_DHCP_SSH_* CI variables) to
a mode 0600 file in a temporary directory and removes it on exit.
with_identity() runs one operation with that copy and returns the operation's
result with a CleanupStatus, so a removal failure fails the caller's result
instead of discarding it. remote_output() runs one argument vector through
dhcp_access.run_ssh within the caller's deadline and accepts only a zero exit
with no warning line. read_only_output() retries one SSH transport failure of
a read-only call once (pinned standards automation.md, Retry Classification).
read_root_file() is `sudo -n cat -- PATH` through remote_output(), or through
read_only_output() when the caller passes a pause function.
Callers are scripts/lib/dhcp/dhcp_cleanup.py and scripts/lib/k8s/cluster_network.py.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import logging
import shlex
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import Final, TypeVar

from scripts.lib.diagnostics import warning_count
from scripts.lib.http_api import backoff_delay
from scripts.lib.provider_timing import ACTIVE_PHASE, CALL_SECONDS
from scripts.lib.toolbox.toolbox_output import NativeRunner
from scripts.lib.toolbox.toolbox_process import NativeCommandError
from scripts.lib.toolbox.toolbox_signals import recoverable_signals

from .dhcp_access import (
    SSH_AUTH_FAILURE_EXIT,
    SSH_AUTH_FAILURE_TEXT,
    DhcpAccess,
    private_copy,
    run_ssh,
)

LOGGER: Final = logging.getLogger(__name__)
ROOT_PREFIX: Final = ("sudo", "-n")
IDENTITY_NAME: Final = "identity"
# remote_output() sends a call only with at least this many whole seconds left.
MIN_CALL_SECONDS: Final = 1
# ssh(1) exits with SSH_AUTH_FAILURE_EXIT (255) when ssh itself fails:
# connection, host identity or authentication. These texts in its output make
# that exit terminal; the pinned automation contract does not retry
# authentication, and a host key mismatch is not a transport failure.
TERMINAL_SSH_TEXTS: Final = (SSH_AUTH_FAILURE_TEXT, "Host key verification failed")
# read_only_output() retries once; its pause is backoff_delay(READ_RETRY_ATTEMPT)
# from scripts/lib/http_api.py.
READ_RETRY_ATTEMPT: Final = 1

Pause = Callable[[float], None]
T = TypeVar("T")


class DhcpRemoteError(RuntimeError):
    """Report an expired deadline or a warning from a DHCP host command.

    :param message: What stopped the command.
    :param capture: Output of the command, empty when nothing was sent.
    """

    def __init__(self, message: str, capture: str = "") -> None:
        """Keep the output, as NativeCommandError.capture does."""
        super().__init__(message)
        self.capture = capture


class CleanupStatus(StrEnum):
    """Name whether the temporary key copy was removed (JSON cleanupStatus)."""

    REMOVED = "removed"
    FAILED = "failed"


@contextmanager
def dhcp_identity(access: DhcpAccess, prefix: str) -> Iterator[Path]:
    """Yield a private copy of the dedicated key for one operation.

    :param access: dhcp.access SSH settings.
    :param prefix: Temporary directory name prefix, e.g. "dhcp-capture-".
    :yields: Path of the mode 0600 key copy; the directory is removed on exit.
    :raises OSError: The key copy cannot be written or removed.
    """
    with (
        recoverable_signals(),
        tempfile.TemporaryDirectory(prefix=prefix) as temporary,
    ):
        yield private_copy(access.private_key, Path(temporary), IDENTITY_NAME)


def with_identity(
    access: DhcpAccess, prefix: str, operation: Callable[[Path], T]
) -> tuple[T, CleanupStatus]:
    """Run one operation with a key copy and report whether the copy was removed.

    Example: with_identity(access, "cluster-network-", read) returns
    (text, CleanupStatus.REMOVED), or (text, CleanupStatus.FAILED) when the
    temporary directory could not be removed after read returned.

    :param access: dhcp.access SSH settings.
    :param prefix: Temporary directory name prefix.
    :param operation: Called once with the key copy path.
    :returns: The operation's result and the removal status.
    :raises OSError: The key copy cannot be written, or it cannot be removed
        after the operation raised; the operation's error is the context.
    """
    results: list[T] = []
    try:
        with dhcp_identity(access, prefix) as identity:
            results.append(operation(identity))
    except OSError as error:
        if not results:
            raise
        LOGGER.error("DHCP key copy was not removed: %s", type(error).__name__)
        return results[0], CleanupStatus.FAILED
    LOGGER.debug("DHCP key copy removed")
    return results[0], CleanupStatus.REMOVED


def remote_output(
    access: DhcpAccess,
    identity: Path,
    arguments: Sequence[str],
    execute: NativeRunner,
    deadline: float,
) -> str:
    """Run one remote argument vector within the remaining deadline.

    :param access: dhcp.access SSH settings with the trusted host binding.
    :param identity: Key copy from dhcp_identity().
    :param arguments: Remote argument vector, quoted once for SSH.
    :param execute: Bounded native runner.
    :param deadline: Absolute monotonic deadline for the whole operation.
    :returns: Standard output of a zero exit with no warning line.
    :raises DhcpRemoteError: The deadline expired before sending, or the
        output has a warning line; its capture keeps the output.
    :raises NativeCommandError: The command exited nonzero or timed out; its
        capture keeps the output.
    """
    remaining = int(deadline - time.monotonic())
    if remaining < MIN_CALL_SECONDS:
        raise DhcpRemoteError("DHCP host command deadline expired")

    def bounded(
        arguments: Sequence[str], *, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        """Keep the remaining total bound through the SSH helper."""
        return execute(arguments, timeout=min(timeout, remaining))

    result = run_ssh(bounded, access, identity, shlex.join(arguments))
    capture = result.stdout + (result.stderr or "")
    if result.returncode:
        raise NativeCommandError(capture, result.returncode)
    if warning_count(result.stdout) or warning_count(result.stderr or ""):
        raise DhcpRemoteError("DHCP host command emitted a warning", capture)
    return result.stdout


def transport_failure(error: BaseException) -> bool:
    """Return whether a failed call is an SSH transport failure.

    Example: exit 255 with "Connection timed out" is; exit 255 with
    "Permission denied (publickey)", exit 1 from cat, and exit 124 from the
    runner's timeout are not.

    :param error: Exception raised by remote_output().
    """
    return (
        isinstance(error, NativeCommandError)
        and error.returncode == SSH_AUTH_FAILURE_EXIT
        and not any(text in error.capture for text in TERMINAL_SSH_TEXTS)
    )


def read_only_output(
    access: DhcpAccess,
    identity: Path,
    arguments: Sequence[str],
    execute: NativeRunner,
    deadline: float,
    pause: Pause,
) -> str:
    """Run one read-only remote call; retry it once after a transport failure.

    The retry is sent only when the pause leaves MIN_CALL_SECONDS before the
    deadline. Only read-only calls may use this; a call that changes the host
    must go through remote_output() and is never retried.

    :param access: dhcp.access SSH settings.
    :param identity: Key copy from dhcp_identity().
    :param arguments: Read-only remote argument vector.
    :param execute: Bounded native runner.
    :param deadline: Absolute monotonic deadline.
    :param pause: Called once with the delay in seconds, e.g. time.sleep.
    :returns: Output of the first successful attempt.
    :raises DhcpRemoteError: As remote_output().
    :raises NativeCommandError: As remote_output(), from the last attempt.
    """
    phase = ACTIVE_PHASE.get()
    if phase is not None:
        deadline = min(deadline, phase.deadline, time.monotonic() + CALL_SECONDS)
    try:
        return remote_output(access, identity, arguments, execute, deadline)
    except NativeCommandError as error:
        if not transport_failure(error):
            raise
        delay = backoff_delay(READ_RETRY_ATTEMPT)
        if deadline - time.monotonic() - delay < MIN_CALL_SECONDS:
            raise
        LOGGER.info(
            "DHCP host read failed in SSH transport (exit %d); retrying once in %.2fs",
            error.returncode,
            delay,
        )
        pause(delay)
    return remote_output(access, identity, arguments, execute, deadline)


def read_root_file(
    access: DhcpAccess,
    identity: Path,
    path: str,
    execute: NativeRunner,
    deadline: float,
    *,
    pause: Pause | None = None,
) -> str:
    """Return one file's text read as root on the DHCP host.

    :param access: dhcp.access SSH settings.
    :param identity: Key copy from dhcp_identity().
    :param path: Absolute file path on the DHCP host.
    :param execute: Bounded native runner.
    :param deadline: Absolute monotonic deadline.
    :param pause: With a pause function, one transport failure is retried
        through read_only_output(); without one, nothing is retried.
    :returns: The file text.
    :raises DhcpRemoteError: Deadline or warning, as remote_output().
    :raises NativeCommandError: The read failed.
    """
    arguments = (*ROOT_PREFIX, "cat", "--", path)
    if pause is None:
        return remote_output(access, identity, arguments, execute, deadline)
    return read_only_output(access, identity, arguments, execute, deadline, pause)
