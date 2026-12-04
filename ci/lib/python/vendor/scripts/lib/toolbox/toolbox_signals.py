"""Recover interrupted toolbox operations through ordinary exception cleanup.

Copied and adapted from CI Skills' shared ``sys/signals.py`` implementation.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType
from typing import Final

RECOVERABLE_SIGNALS: Final = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class SignalInterruption(KeyboardInterrupt):
    """Carry cancellation to the command boundary after cleanup."""

    def __init__(self, signum: int) -> None:
        super().__init__()
        self.signum = signum


def signal_exit_status(signum: int) -> int:
    """Return the conventional process status for the received signal."""
    return 128 + signum


@contextmanager
def defer_recoverable_signals() -> Iterator[None]:
    """Defer termination while ownership or cleanup bookkeeping is incomplete.

    :yields: Control with recoverable signals blocked on the main thread.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, RECOVERABLE_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


@contextmanager
def recoverable_signals(*, native: bool = False) -> Iterator[None]:
    """Convert termination into cleanup-safe exits and restore prior handlers.

    :param native: Raise a cancellation exception for the caller to handle.
    :yields: Control while the main thread owns temporary signal handlers.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {number: signal.getsignal(number) for number in RECOVERABLE_SIGNALS}

    def interrupt(number: int, _frame: FrameType | None) -> None:
        """Ignore repeated termination while the normal cleanup path runs.

        :param number: Received signal number.
        :param _frame: Frame supplied by Python.
        :raises SignalInterruption: Cleanup can finish before the caller exits.
        :raises SystemExit: Exit with the conventional signal-derived status.
        """
        for recoverable in previous:
            signal.signal(recoverable, signal.SIG_IGN)
        if native:
            raise SignalInterruption(number)
        raise SystemExit(signal_exit_status(number))

    try:
        for number in previous:
            signal.signal(number, interrupt)
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
