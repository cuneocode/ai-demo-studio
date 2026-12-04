"""Bound deployment provider work and emit secret-free per-call wall times."""

import math
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import Final

CALL_SECONDS: Final = 5
PHASE_SECONDS: Final = 30
MIN_TIMER_SECONDS: Final = 0.000001


class ProviderTimeout(TimeoutError):
    """Stop the current provider operation without replaying its writes."""


@dataclass
class CallTiming:
    """Pass a shrinking timeout to one I/O attempt and record its native outcome."""

    seconds: float
    outcome: str = "ok"


@dataclass
class ProviderPhase:
    """Share one monotonic expiry and call count across the phase's workers."""

    name: str
    started: float = field(default_factory=time.monotonic)
    calls: int = 0
    lock: Lock = field(default_factory=Lock)
    operation_deadline: float = math.inf

    @property
    def deadline(self) -> float:
        """Return the absolute expiry for this phase."""
        return min(self.started + PHASE_SECONDS, self.operation_deadline)

    @contextmanager
    def call(self, operation: str, deadline: float) -> Iterator[CallTiming]:
        """Log a single transport attempt and yield its remaining wall seconds."""
        start = time.monotonic()
        remaining = min(self.deadline, deadline) - start
        if remaining <= 0:
            raise ProviderTimeout("provider budget exhausted before send")
        with self.lock:
            self.calls += 1
            sequence = self.calls
        measurement = CallTiming(remaining)
        outcome = "interrupted"
        try:
            yield measurement
            if time.monotonic() >= min(self.deadline, deadline):
                raise ProviderTimeout("provider call exceeded its budget")
            outcome = measurement.outcome
        except subprocess.TimeoutExpired:
            outcome = "timeout"
            raise ProviderTimeout(f"{operation} command deadline expired") from None
        except TimeoutError:
            outcome = "timeout"
            raise
        except Exception as error:
            status = getattr(error, "status", None)
            outcome = f"http_{status}" if type(status) is int else type(error).__name__
            raise
        finally:
            elapsed = (time.monotonic() - start) * 1000
            sys.stderr.write(
                f"provider_call phase={self.name} operation={operation} "
                f"sequence={sequence} elapsed_ms={elapsed:.1f} outcome={outcome}\n"
            )


ACTIVE_PHASE: Final = ContextVar[ProviderPhase | None]("provider_phase", default=None)


@contextmanager
def provider_phase(name: str, *, deadline: float = math.inf) -> Iterator[ProviderPhase]:
    """Run one CI entrypoint's provider work under a hard process wall timer."""
    phase = ProviderPhase(name, operation_deadline=deadline)
    if phase.deadline <= phase.started:
        raise ProviderTimeout(f"{name} provider deadline expired before start")
    token = ACTIVE_PHASE.set(phase)
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_delay, previous_interval = signal.getitimer(signal.ITIMER_REAL)
    previous_deadline = phase.started + previous_delay if previous_delay else math.inf

    def arm_timer() -> None:
        """Schedule the earlier native alarm without restarting either budget."""
        remaining = min(previous_deadline, phase.deadline) - time.monotonic()
        signal.setitimer(signal.ITIMER_REAL, max(MIN_TIMER_SECONDS, remaining))

    def expired(number, frame):
        """Dispatch a prior alarm or interrupt the phase at its absolute deadline."""
        nonlocal previous_deadline
        if phase.deadline <= previous_deadline or time.monotonic() >= phase.deadline:
            if phase.operation_deadline < phase.started + PHASE_SECONDS:
                raise ProviderTimeout(f"{name} provider reached the caller deadline")
            raise ProviderTimeout(f"{name} provider phase exceeded {PHASE_SECONDS}s")
        previous_deadline = (
            previous_deadline + previous_interval if previous_interval else math.inf
        )
        arm_timer()
        if callable(previous_handler):
            previous_handler(number, frame)
        elif previous_handler == signal.SIG_DFL:
            signal.signal(number, signal.SIG_DFL)
            signal.raise_signal(number)

    outcome = "failed"
    try:
        signal.signal(signal.SIGALRM, expired)
        arm_timer()
        yield phase
        outcome = "ok"
    except (TimeoutError, subprocess.TimeoutExpired):
        outcome = "timeout"
        raise
    finally:
        elapsed = time.monotonic() - phase.started
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if math.isfinite(previous_deadline):
            signal.setitimer(
                signal.ITIMER_REAL,
                max(MIN_TIMER_SECONDS, previous_deadline - time.monotonic()),
                previous_interval,
            )
        ACTIVE_PHASE.reset(token)
        sys.stderr.write(
            f"provider_phase phase={name} calls={phase.calls} "
            f"elapsed_ms={elapsed * 1000:.1f} outcome={outcome}\n"
        )
