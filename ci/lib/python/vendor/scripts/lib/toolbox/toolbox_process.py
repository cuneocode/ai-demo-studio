"""Run native tools with bounded time, output and process cleanup.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import codecs
import ctypes
import errno
import os
import pty
import signal
import subprocess
import sys
import termios
from collections.abc import Callable, Sequence
from threading import Thread
from time import monotonic
from typing import Final

if __package__:
    from .toolbox_signals import RECOVERABLE_SIGNALS, signal_exit_status
else:
    # The Bash observer starts this file directly from its installed directory.
    from toolbox_signals import RECOVERABLE_SIGNALS, signal_exit_status

MAX_CAPTURE_CHARACTERS: Final = 8 * 1024 * 1024
RETAINED_TAIL_CHARACTERS: Final = 100_000
# Characters kept by the evidence note writers WorkspaceSession.note
# (cluster_workspace/lifecycle.py) and PodRecoverySession.note (ipam/pod_recovery.py).
RETAINED_NOTE_CHARACTERS: Final = 200_000
CAPTURE_FAILED_EXIT: Final = os.EX_IOERR
# Exit status of a command stopped at its deadline, as timeout(1) reports it.
TIMEOUT_EXIT: Final = 124
REDACTED: Final = "[REDACTED]"
# Linux prctl option that makes a process the reaper of its orphaned descendants.
PR_SET_CHILD_SUBREAPER: Final = 36
# Exit status of a command that could not be executed, as a shell reports it.
GROUP_LEADER_EXEC_FAILED: Final = 127


class OutputRedactor:
    """Delay a short suffix so secrets split across output chunks stay private."""

    def __init__(
        self,
        secrets: Sequence[str],
        sink: Callable[[str], None],
        *,
        sanitize_line: Callable[[str], str],
    ) -> None:
        """Bind explicit private values and a controlled diagnostic sink.

        :param secrets: Nonempty secret strings that must never reach the sink.
        :param sink: Consumer of sanitized output lines.
        :param sanitize_line: Sanitizer applied to each line before the sink.
        """
        self.secrets = tuple(
            sorted({value for value in secrets if value}, key=len, reverse=True)
        )
        self.sink = sink
        self.pending = ""
        self.sanitize_line = sanitize_line
        self.line_pending = ""

    def _emit(self, text: str) -> None:
        """Sanitize complete bounded lines before handing them to the sink.

        :param text: Output with explicit secret values already removed.
        :raises NativeCommandError: An incomplete line exceeds the capture bound.
        """
        for part in text.splitlines(keepends=True):
            if len(self.line_pending) + len(part) > MAX_CAPTURE_CHARACTERS:
                self.line_pending = ""
                raise NativeCommandError(
                    "native diagnostic line exceeded bounded capture",
                    CAPTURE_FAILED_EXIT,
                )
            self.line_pending += part
            if part.endswith(("\n", "\r")):
                self.sink(self.sanitize_line(self.line_pending))
                self.line_pending = ""

    def feed(self, chunk: str) -> None:
        """Emit only text whose suffix cannot still become part of a secret.

        :param chunk: Next native output fragment in process order.
        """
        text = self.pending + chunk
        for value in self.secrets:
            text = text.replace(value, REDACTED)
        retained = max(
            (
                size
                for value in self.secrets
                for size in range(1, len(value))
                if text.endswith(value[:size])
            ),
            default=0,
        )
        cut = len(text) - retained
        if cut:
            self._emit(text[:cut])
        self.pending = text[cut:]

    def finish(self) -> None:
        """Flush the held suffix and any unterminated line after output ends.

        Does not apply the line bound, so it cannot raise over an interrupt or
        the original native error; the held suffix is shorter than one secret.
        """
        line = self.line_pending + self.pending
        self.pending = ""
        self.line_pending = ""
        if line:
            self.sink(self.sanitize_line(line))


class NativeCommandError(RuntimeError):
    """Retain bounded native diagnostics without recording secret arguments.

    ``output`` keeps the last RETAINED_TAIL_CHARACTERS of the capture for
    callers that inspect it. ``capture`` keeps the complete capture so a caller
    can sanitize it before clipping; see toolbox_output.sanitized_tail.

    :param output: Captured command output for the caller's sanitized report.
    :param returncode: Observed native exit code.
    """

    def __init__(self, output: str, returncode: int) -> None:
        """Bind controlled failure diagnostics to one failed command.

        :param output: Captured command output, bounded by the producer.
        :param returncode: Actual process exit code.
        """
        super().__init__("native toolbox command failed")
        self.capture = output
        self.output = output[-RETAINED_TAIL_CHARACTERS:]
        self.returncode = returncode


def run_command(
    arguments: Sequence[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    input_text: str | None = None,
    timeout: int = 3600,
    on_output: Callable[[str], None] | None = None,
    pass_fds: Sequence[int] = (),
    terminal_reply: tuple[str, str] | None = None,
    retain_output: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute one bounded native command without exposing its input secret.

    :param arguments: Argument vector without shell interpolation.
    :param cwd: Optional working directory for this subprocess only.
    :param input_text: Optional standard input, used for registry authentication.
    :param timeout: Maximum command duration in seconds.
    :param on_output: Optional caller-owned incremental diagnostic sink.
    :param terminal_reply: Exact prompt marker and single-line reply for a PTY call.
    :param pass_fds: Explicit descriptors retained by this native operation.
    :param retain_output: False hands the output only to on_output: the result
        and a NativeCommandError carry no output, and its size cannot fail the
        command, so the exit code is the process's own.
    :returns: Captured native command result.
    :raises RuntimeError: The command fails or exceeds its deadline.
    """
    if not retain_output and on_output is None:
        raise ValueError("unretained native output needs an on_output sink")
    master = slave = None
    if terminal_reply is not None:
        marker, reply = terminal_reply
        if input_text is not None or not marker or "\n" in reply or "\r" in reply:
            raise ValueError("invalid native terminal reply")
        master, slave = pty.openpty()
    try:
        if slave is not None:
            settings = termios.tcgetattr(slave)
            settings[3] &= ~termios.ECHO
            termios.tcsetattr(slave, termios.TCSANOW, settings)
        process = subprocess.Popen(
            list(arguments),
            cwd=cwd,
            stdin=subprocess.PIPE if slave is None else slave,
            stdout=subprocess.PIPE if slave is None else slave,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
            pass_fds=pass_fds,
        )
    except BaseException:
        if master is not None:
            os.close(master)
        raise
    finally:
        if slave is not None:
            os.close(slave)
    chunks: list[str] = []
    captured = 0
    capture_overflow = False
    reader_errors: list[str] = []
    prompt_answered = False

    def retain(chunk: str) -> None:
        """Apply the shared capture ceiling before returning diagnostics."""
        nonlocal captured, capture_overflow
        if not retain_output:
            if on_output is not None:
                on_output(chunk)
            return
        remaining = MAX_CAPTURE_CHARACTERS - captured
        if remaining > 0:
            retained = chunk[:remaining]
            chunks.append(retained)
            captured += len(retained)
        if len(chunk) > remaining:
            capture_overflow = True
        if on_output is not None:
            on_output(chunk)

    def collect_terminal(descriptor: int, marker: str, reply: str) -> None:
        """Drain a bounded terminal stream and answer the exact prompt once."""
        nonlocal prompt_answered
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        suffix = ""
        while True:
            try:
                data = os.read(descriptor, 8192)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                data = b""
            if not data:
                retain(decoder.decode(b"", final=True))
                return
            chunk = decoder.decode(data)
            retain(chunk)
            if not prompt_answered:
                observed = suffix + chunk
                if marker in observed:
                    response = (reply + "\n").encode()
                    if os.write(descriptor, response) != len(response):
                        raise OSError("native terminal reply was truncated")
                    prompt_answered = True
                else:
                    suffix = observed[-len(marker) :]

    def collect() -> None:
        """Drain bounded output chunks while the caller waits for completion."""
        try:
            if master is not None and terminal_reply is not None:
                collect_terminal(master, *terminal_reply)
                return
            if process.stdout is None:
                raise RuntimeError("native output pipe is unavailable")
            with process.stdout:
                while chunk := process.stdout.readline(8192):
                    retain(chunk)
        except (OSError, RuntimeError, ValueError) as error:
            reader_errors.append(type(error).__name__)

    reader = Thread(target=collect, daemon=True)
    reader.start()
    started = monotonic()
    try:
        if process.stdin is not None:
            with process.stdin:
                if input_text is not None:
                    process.stdin.write(input_text)
        while True:
            if reader_errors:
                raise NativeCommandError(
                    "native diagnostic collection failed", CAPTURE_FAILED_EXIT
                )
            remaining = timeout - (monotonic() - started)
            try:
                process.wait(timeout=max(0.01, min(30, remaining)))
                break
            except subprocess.TimeoutExpired as error:
                if monotonic() - started >= timeout:
                    raise NativeCommandError("".join(chunks), TIMEOUT_EXIT) from error
                print(
                    "toolbox command active; elapsed "
                    + str(int(monotonic() - started))
                    + "s",
                    file=sys.stderr,
                    flush=True,
                )
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=15)
        reader.join(timeout=15)
        if master is not None:
            os.close(master)
    if reader.is_alive() or reader_errors:
        raise NativeCommandError(
            "native diagnostic collection failed", CAPTURE_FAILED_EXIT
        )
    output = "".join(chunks)
    if capture_overflow:
        raise NativeCommandError(
            "native output exceeded bounded capture", CAPTURE_FAILED_EXIT
        )
    result = subprocess.CompletedProcess(arguments, process.returncode, output)
    if result.returncode:
        raise NativeCommandError(output, result.returncode)
    if terminal_reply is not None and not prompt_answered:
        raise NativeCommandError("native terminal prompt was not observed", 69)
    return result


def lead_process_group(command: Sequence[str]) -> int:
    """Run one command in a new process group that this process leads and reaps.

    The leader is the group's child subreaper: a descendant whose parent exits
    first is re-parented to it, not to a process outside the group, and it is
    reaped here. So once the group's other members are stopped, the group is
    empty, and stopping it never leaves a zombie that only an outside process
    could reap. HUP, INT and TERM are passed to the command while it runs; once
    the command is reaped, the leader exits after every child is reaped, or at
    the first of those signals, so a descendant that left the group cannot hold
    the leader.

    :param command: Argument vector of the command, without shell interpolation.
    :returns: The command's exit status, or 128 plus the number of the signal
        that ended it; 127 when it could not be executed.
    :raises OSError: Linux refuses the subreaper or the process group.
    """
    if not command:
        raise ValueError("lead-group needs a command")
    os.setpgid(0, 0)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "cannot become the group's subreaper")
    reaped: int | None = None
    stop_after_reap = False

    def forward(signum: int, _frame: object) -> None:
        """Pass a stop signal to the command, or exit once it is reaped."""
        nonlocal stop_after_reap
        if reaped is not None:
            os._exit(reaped)
        # Leave the status for the wait loop. If it already consumed the
        # child, its numeric PID can be reused before Python publishes reaped.
        try:
            if os.waitid(os.P_PID, child, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                os.kill(child, signum)
                return
        except ChildProcessError:
            pass
        stop_after_reap = True

    # Hold stop signals until the command's PID is known, so one sent during
    # the fork is forwarded, not dropped.
    signal.pthread_sigmask(signal.SIG_BLOCK, RECOVERABLE_SIGNALS)
    for stop in RECOVERABLE_SIGNALS:
        signal.signal(stop, forward)
    child = os.fork()
    if child == 0:
        for stop in RECOVERABLE_SIGNALS:
            signal.signal(stop, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, RECOVERABLE_SIGNALS)
        try:
            os.execvp(command[0], list(command))
        finally:
            os._exit(GROUP_LEADER_EXEC_FAILED)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, RECOVERABLE_SIGNALS)
    while True:
        try:
            pid, raw = os.wait()
        except ChildProcessError:
            break
        if pid == child:
            code = os.waitstatus_to_exitcode(raw)
            reaped = signal_exit_status(-code) if code < 0 else code
            if stop_after_reap:
                return reaped
    return GROUP_LEADER_EXEC_FAILED if reaped is None else reaped


def main(arguments: Sequence[str]) -> int:
    """Run ``lead-group -- COMMAND...``; see lead_process_group.

    :param arguments: Command-line arguments after the program name.
    :returns: The exit status of lead_process_group, or 64 for bad usage.
    """
    if len(arguments) < 3 or list(arguments[:2]) != ["lead-group", "--"]:
        print("usage: toolbox_process lead-group -- COMMAND...", file=sys.stderr)
        return os.EX_USAGE
    return lead_process_group(arguments[2:])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
