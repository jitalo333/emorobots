"""Measuring the two loops the GUI runs, and reporting what they actually did.

The concurrency model asks for a jitter counter on the drain loop and surfaces
it in the status panel. The same shape answers the other question a GUI has to
answer for itself — whether the viewer is holding its frame rate — so both use
:class:`IntervalMeter`.

Lifetime and recent statistics are kept separately, on purpose. A bounded
window of recent intervals is what the status panel should show: a stall that
happened twenty minutes ago is not what the researcher is looking at. A soak
run needs the opposite, so the lifetime side keeps a count, a mean, a maximum
and a coarse histogram — enough to say how a thirty-minute session was
distributed without storing 360,000 floats.

Time is always passed in. Nothing here reads a clock, so a test crosses a
threshold by saying so.

Dependency constraints: standard library only.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

__all__ = ["DEFAULT_BUCKET_MULTIPLES", "IntervalMeter", "LATE_MULTIPLE"]

logger = logging.getLogger(__name__)

#: Histogram edges, as multiples of the target period. Chosen so the first
#: bucket is "on time", the last is "something blocked", and the ones between
#: distinguish a busy frame from a stall.
DEFAULT_BUCKET_MULTIPLES: tuple[float, ...] = (1.5, 2.0, 4.0, 10.0, 50.0)

#: An interval longer than this many target periods counts as late. 2.0 means
#: a tick that missed its slot entirely, which is the thing worth counting; a
#: 5 ms timer that fires at 6 ms has not gone wrong.
LATE_MULTIPLE = 2.0


@dataclass(frozen=True)
class IntervalSummary:
    """What one loop did, for the status panel and for a soak report."""

    name: str
    target_period_s: float
    ticks: int
    late_ticks: int
    mean_period_s: float
    max_period_s: float
    recent_p50_s: float
    recent_p95_s: float
    recent_p99_s: float
    buckets: dict[str, int]

    @property
    def hz(self) -> float:
        """Achieved rate over the whole run. Zero before the second tick."""
        return 1.0 / self.mean_period_s if self.mean_period_s > 0 else 0.0

    @property
    def late_fraction(self) -> float:
        return self.late_ticks / self.ticks if self.ticks else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "target_period_s": self.target_period_s,
            "ticks": self.ticks,
            "late_ticks": self.late_ticks,
            "late_fraction": round(self.late_fraction, 6),
            "achieved_hz": round(self.hz, 3),
            "mean_period_s": round(self.mean_period_s, 6),
            "max_period_s": round(self.max_period_s, 6),
            "recent_p50_s": round(self.recent_p50_s, 6),
            "recent_p95_s": round(self.recent_p95_s, 6),
            "recent_p99_s": round(self.recent_p99_s, 6),
            "buckets": dict(self.buckets),
        }


class IntervalMeter:
    """Records the gap between successive ticks of a periodic loop.

    The first tick establishes an origin and is not counted as an interval:
    there is nothing to measure it against, and counting it would report a
    spurious stall at startup on every single run.
    """

    def __init__(
        self,
        name: str,
        target_period_s: float,
        *,
        recent: int = 4096,
        bucket_multiples: Sequence[float] = DEFAULT_BUCKET_MULTIPLES,
        late_multiple: float = LATE_MULTIPLE,
    ) -> None:
        if target_period_s <= 0:
            raise ValueError(f"target_period_s must be positive, got {target_period_s}")
        self.name = name
        self.target_period_s = float(target_period_s)
        self.late_threshold_s = self.target_period_s * late_multiple

        self._edges = tuple(
            self.target_period_s * multiple for multiple in sorted(bucket_multiples)
        )
        self._bucket_counts = [0] * (len(self._edges) + 1)
        self._recent: deque[float] = deque(maxlen=recent)

        self._last: float | None = None
        self.ticks = 0
        self.late_ticks = 0
        self.total_s = 0.0
        self.max_period_s = 0.0
        self.last_period_s = 0.0

    # -- driving -------------------------------------------------------------

    def tick(self, now: float) -> float | None:
        """Record a tick at ``now``. Returns the interval, or None on the first.

        A non-increasing ``now`` is ignored rather than recorded as a zero
        interval: the clock behind this is the session clock, whose readings
        are non-decreasing, and a pair of equal readings says the timer fired
        twice inside its resolution, not that the loop ran infinitely fast.
        """
        previous = self._last
        self._last = now
        if previous is None:
            return None
        period = now - previous
        if period <= 0:
            return None

        self.ticks += 1
        self.total_s += period
        self.last_period_s = period
        self.max_period_s = max(self.max_period_s, period)
        self._recent.append(period)
        if period > self.late_threshold_s:
            self.late_ticks += 1
        self._bucket_counts[self._bucket_of(period)] += 1
        return period

    def reset(self) -> None:
        """Forget the origin without discarding the statistics.

        Used when the loop is deliberately paused — the gap across a pause is
        not jitter, and recording it would put a several-second outlier into
        the maximum of an otherwise healthy run.
        """
        self._last = None

    # -- reading -------------------------------------------------------------

    @property
    def mean_period_s(self) -> float:
        return self.total_s / self.ticks if self.ticks else 0.0

    @property
    def hz(self) -> float:
        """Achieved rate over the recent window, which is what to display."""
        if not self._recent:
            return 0.0
        mean = sum(self._recent) / len(self._recent)
        return 1.0 / mean if mean > 0 else 0.0

    def percentile(self, fraction: float) -> float:
        """Nearest-rank percentile of the recent window. 0.0 when empty."""
        if not self._recent:
            return 0.0
        ordered = sorted(self._recent)
        index = min(
            len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1))))
        )
        return ordered[index]

    def summary(self) -> IntervalSummary:
        return IntervalSummary(
            name=self.name,
            target_period_s=self.target_period_s,
            ticks=self.ticks,
            late_ticks=self.late_ticks,
            mean_period_s=self.mean_period_s,
            max_period_s=self.max_period_s,
            recent_p50_s=self.percentile(0.50),
            recent_p95_s=self.percentile(0.95),
            recent_p99_s=self.percentile(0.99),
            buckets=self.buckets(),
        )

    def buckets(self) -> dict[str, int]:
        """The lifetime histogram, labelled in milliseconds."""
        labels: list[str] = []
        previous = 0.0
        for edge in self._edges:
            labels.append(f"{previous * 1000:.0f}-{edge * 1000:.0f}ms")
            previous = edge
        labels.append(f">{previous * 1000:.0f}ms")
        return dict(zip(labels, self._bucket_counts, strict=True))

    def _bucket_of(self, period: float) -> int:
        for index, edge in enumerate(self._edges):
            if period <= edge:
                return index
        return len(self._edges)
