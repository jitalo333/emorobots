"""Test-only helpers, importable from any test module."""

from __future__ import annotations

import time
from collections.abc import Callable


class FakeClock:
    """A deterministic, strictly increasing clock.

    Real clocks make "monotonically ordered" assertions nearly vacuous — they
    pass whether or not the code reads the clock at the right moment. This one
    advances by a known step per reading, so a stamp taken one step too late is
    visible as a wrong *value*, not merely as a wrong ordering.
    """

    def __init__(self, start: float = 1000.0, step: float = 0.25) -> None:
        self.value = start
        self.step = step
        self.reads = 0

    def __call__(self) -> float:
        self.reads += 1
        current = self.value
        self.value += self.step
        return current


class ManualClock:
    """A clock that only moves when a test moves it.

    ``FakeClock`` advances on every read, which is what makes a mis-taken stamp
    visible as a wrong value. That same property makes it useless for testing
    anything measured in elapsed seconds, because the elapsed time then depends
    on how many times unrelated code happened to read the clock. Soft-timeout
    tests use this instead: the threshold is crossed because the test said so,
    and never because the drain loop was chatty.

    Repeated reads return the same value on purpose. Arrival stamps are
    non-decreasing, not strictly increasing, so equal stamps must be a case the
    code under test survives.
    """

    def __init__(self, start: float = 1000.0) -> None:
        self.value = start
        self.reads = 0

    def __call__(self) -> float:
        self.reads += 1
        return self.value

    def advance(self, seconds: float) -> float:
        """Move time forward and return the new reading."""
        self.value += seconds
        return self.value


def wait_until(
    predicate: Callable[[], bool],
    timeout: float = 5.0,
    interval: float = 0.01,
) -> bool:
    """Poll ``predicate`` until it is true or ``timeout`` elapses.

    ``time.sleep`` is banned in library code, not in tests.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()
