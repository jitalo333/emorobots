"""The single time domain shared by EEG samples, LSL markers and the event log.

``pylsl.local_clock()`` is what makes those three alignable. This module is the
only place allowed to decide which function provides "now", and it records that
decision as a string so ``session_metadata.json`` can state it explicitly. A
session must never be able to silently claim an alignment it does not have.

Rules (CLAUDE.md, "Clock source"):

* Use ``pylsl.local_clock()`` whenever ``pylsl`` is importable — **including
  under ``--no-lsl``**, which disables outlets and recording, not the clock.
* Fall back to ``time.perf_counter()`` only when ``pylsl`` is genuinely
  unavailable. Data recorded on the fallback clock is not alignable with EEG.
* There is deliberately no "disable LSL" switch here. Callers that want the
  fallback for testing purposes make ``pylsl`` unimportable (see
  ``tests/test_clock.py``), which is the same condition the production code
  reacts to.

Dependency constraints: standard library only, plus an *optional* runtime
import of ``pylsl``. Importing this module never fails because ``pylsl`` is
missing.
"""

from __future__ import annotations

import importlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

__all__ = [
    "CLOCK_SOURCE_FALLBACK",
    "CLOCK_SOURCE_LSL",
    "Clock",
    "clock_source",
    "get_clock",
    "now",
    "reset_clock",
    "resolve_clock",
    "set_clock",
]

logger = logging.getLogger(__name__)

CLOCK_SOURCE_LSL = "pylsl.local_clock"
CLOCK_SOURCE_FALLBACK = "time.perf_counter"


@dataclass(frozen=True)
class Clock:
    """A time source plus the name of where it came from.

    ``source`` is written verbatim into ``session_metadata.json``. It is part of
    the data, not a debugging aid: it is the only record of whether a session's
    markers can be aligned with the EEG at all.
    """

    now: Callable[[], float]
    source: str

    @property
    def is_lsl(self) -> bool:
        """True when this clock shares the LSL time domain."""
        return self.source == CLOCK_SOURCE_LSL


def resolve_clock() -> Clock:
    """Return the best available clock, preferring ``pylsl.local_clock``.

    This performs a fresh import attempt on every call and caches nothing;
    ``get_clock`` is the cached entry point.
    """
    try:
        pylsl = importlib.import_module("pylsl")
        local_clock: Callable[[], float] = pylsl.local_clock
    except Exception:  # any import or attribute failure means "no usable pylsl"
        logger.warning(
            "pylsl is not importable; falling back to %s. Timestamps will NOT "
            "be in the LSL time domain and cannot be aligned with EEG data.",
            CLOCK_SOURCE_FALLBACK,
        )
        return Clock(now=time.perf_counter, source=CLOCK_SOURCE_FALLBACK)

    logger.debug("Clock source: %s", CLOCK_SOURCE_LSL)
    return Clock(now=local_clock, source=CLOCK_SOURCE_LSL)


_clock: Clock | None = None


def get_clock() -> Clock:
    """Return the process-wide clock, resolving it once on first use."""
    global _clock
    if _clock is None:
        _clock = resolve_clock()
    return _clock


def set_clock(clock: Clock) -> None:
    """Override the process-wide clock.

    Intended for tests and for deterministic replay. Production code injects a
    ``Clock`` explicitly instead of reaching for this.
    """
    global _clock
    _clock = clock


def reset_clock() -> None:
    """Forget the cached clock so the next ``get_clock()`` re-resolves it."""
    global _clock
    _clock = None


def now() -> float:
    """Current time on the process-wide clock."""
    return get_clock().now()


def clock_source() -> str:
    """Name of the function backing :func:`now`, for session metadata."""
    return get_clock().source
