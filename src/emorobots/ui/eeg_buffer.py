"""The scrolling window behind the viewer: buffering, statistics, scaling.

No Qt. This is where every decision the EEG viewer makes about *numbers* lives,
so all of it can be asserted in CI while the widget that draws them cannot be.

Two properties are the reason this module exists rather than being folded into
the widget.

**A stream with no nominal rate must still be viewable.** The prototype sized
its buffer as ``int(WINDOW_SECONDS * sampling_rate)``, which for an irregular
stream — ``nominal_srate`` is ``0.0``, which is what LSL means by irregular —
is a buffer of length zero that silently displays nothing. Here that case
selects :attr:`BufferMode.TIMESTAMP_DRIVEN`: the buffer is sized from a
configured estimate, the x-axis comes from the samples' own timestamps instead
of from ``linspace``, and the fallback is logged once as a warning rather than
being invisible.

**Fixed gain is the default and normalization is the exception.** The viewer's
job is to reveal railing, DC drift and dead channels, and per-window z-scoring
destroys precisely those: it amplifies a dead channel until it looks healthy
and throws absolute amplitude away. :func:`fixed_gain_traces` preserves
microvolts; :func:`normalized_traces` is what the explicit toggle reaches for.
:class:`ChannelStats` is computed regardless of mode, because a number is more
diagnostic than a trace and it survives whatever the display is doing.

Dependency constraints: standard library plus ``numpy``. Imports nothing else
from ``emorobots``.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

import numpy as np
import numpy.typing as npt

__all__ = [
    "MIN_CAPACITY",
    "BufferMode",
    "ChannelStats",
    "ScrollingBuffer",
    "fixed_gain_traces",
    "normalized_traces",
]

logger = logging.getLogger(__name__)

#: A window shorter than this many samples cannot be drawn as a line. Any
#: configuration that computes fewer is raised to it, so an absurdly short
#: window degrades to a flat two-point trace instead of an empty array.
MIN_CAPACITY = 2

FloatArray = npt.NDArray[np.float64]


class BufferMode(StrEnum):
    """How the buffer decided to size itself and where its x-axis comes from."""

    #: The stream declared a nominal rate; the axis is evenly spaced.
    FIXED_RATE = "fixed_rate"
    #: The stream declared no rate (``nominal_srate == 0``) or an unusable one.
    #: Capacity comes from a configured estimate and the axis from the samples'
    #: own timestamps.
    TIMESTAMP_DRIVEN = "timestamp_driven"


@dataclass(frozen=True)
class ChannelStats:
    """Per-channel amplitude readout, in the stream's own units (microvolts).

    ``rms_uv`` is taken about the window mean, so it measures the signal rather
    than the electrode's DC offset; ``offset_uv`` reports that offset
    separately, because drift in it is one of the things the researcher is
    watching for. ``peak_uv`` is the largest absolute excursion in the window,
    which is what catches a railing channel that RMS alone would understate.
    """

    labels: tuple[str, ...]
    rms_uv: FloatArray
    offset_uv: FloatArray
    peak_uv: FloatArray
    samples: int

    def dead(self, threshold_uv: float) -> tuple[int, ...]:
        """Channels whose RMS is below ``threshold_uv``. Probably disconnected."""
        return tuple(int(index) for index in np.flatnonzero(self.rms_uv < threshold_uv))

    def railed(self, threshold_uv: float) -> tuple[int, ...]:
        """Channels whose peak exceeds ``threshold_uv``. Probably saturated."""
        return tuple(
            int(index) for index in np.flatnonzero(self.peak_uv > threshold_uv)
        )


class ScrollingBuffer:
    """A fixed-length rolling window of samples, newest last.

    Timestamps are stored alongside the samples in both modes. In
    :attr:`BufferMode.FIXED_RATE` they are not used for the axis — an evenly
    spaced one is correct there and cheaper — but they are what makes the
    timestamp-driven fallback possible without a second code path for pushing.
    """

    def __init__(
        self,
        n_channels: int,
        *,
        window_s: float,
        nominal_srate: float,
        fallback_rate_hz: float = 256.0,
    ) -> None:
        if n_channels < 1:
            raise ValueError(f"a buffer needs at least one channel, got {n_channels}")
        if window_s <= 0:
            raise ValueError(f"window_s must be positive, got {window_s}")
        if fallback_rate_hz <= 0:
            raise ValueError(
                f"fallback_rate_hz must be positive, got {fallback_rate_hz}"
            )

        self.n_channels = n_channels
        self.window_s = float(window_s)
        self.nominal_srate = float(nominal_srate)

        usable = math.isfinite(nominal_srate) and nominal_srate > 0
        if usable:
            self.mode = BufferMode.FIXED_RATE
            rate = float(nominal_srate)
        else:
            self.mode = BufferMode.TIMESTAMP_DRIVEN
            rate = float(fallback_rate_hz)
            logger.warning(
                "Stream reports nominal_srate=%r, which LSL uses for an "
                "irregular-rate stream. Sizing the %.1fs window from the "
                "configured estimate of %.1f Hz and taking the time axis from "
                "the sample timestamps instead. Amplitudes are unaffected; the "
                "visible span is approximate.",
                nominal_srate,
                self.window_s,
                rate,
            )

        self.effective_rate_hz = rate
        self.capacity = max(MIN_CAPACITY, round(self.window_s * rate))

        self._data: FloatArray = np.zeros((self.capacity, n_channels), dtype=np.float64)
        self._stamps: FloatArray = np.zeros(self.capacity, dtype=np.float64)
        self._filled = 0
        self._pushed = 0
        # Evenly spaced axis, used in FIXED_RATE mode. Precomputed once: it is
        # the same array every frame and redrawing is on a 30 ms timer.
        self._even_axis: FloatArray = np.linspace(
            -self.window_s, 0.0, self.capacity, dtype=np.float64
        )

    # -- inspection ----------------------------------------------------------

    @property
    def filled(self) -> int:
        """How many of the buffer's rows hold real samples, not warm-up zeros."""
        return self._filled

    @property
    def pushed(self) -> int:
        """Total samples ever pushed. For throughput checks, not for display."""
        return self._pushed

    @property
    def is_warm(self) -> bool:
        return self._filled >= self.capacity

    # -- writing -------------------------------------------------------------

    def push(
        self,
        samples: Sequence[Sequence[float]] | FloatArray,
        timestamps: Sequence[float] | None = None,
    ) -> int:
        """Append a chunk, discarding whatever scrolled off the front.

        A chunk longer than the whole window keeps only its tail: the window is
        what it is, and pretending otherwise would mean rolling the buffer
        several times over for samples nobody will ever see.
        """
        block = np.asarray(samples, dtype=np.float64)
        if block.size == 0:
            return 0
        if block.ndim != 2 or block.shape[1] != self.n_channels:
            raise ValueError(
                f"expected a chunk of shape (n, {self.n_channels}), got "
                f"{block.shape}"
            )

        count = int(block.shape[0])
        if timestamps is None:
            stamps = np.full(count, np.nan, dtype=np.float64)
        else:
            stamps = np.asarray(timestamps, dtype=np.float64)
            if stamps.shape != (count,):
                raise ValueError(
                    f"got {stamps.shape[0] if stamps.ndim else 0} timestamps for "
                    f"{count} samples"
                )

        self._pushed += count
        if count >= self.capacity:
            self._data[:] = block[-self.capacity :, :]
            self._stamps[:] = stamps[-self.capacity :]
            self._filled = self.capacity
            return count

        self._data = np.roll(self._data, -count, axis=0)
        self._stamps = np.roll(self._stamps, -count)
        self._data[-count:, :] = block
        self._stamps[-count:] = stamps
        self._filled = min(self._filled + count, self.capacity)
        return count

    def clear(self) -> None:
        """Forget everything. Used when a stream is reopened."""
        self._data[:] = 0.0
        self._stamps[:] = 0.0
        self._filled = 0

    # -- reading -------------------------------------------------------------

    @property
    def valid(self) -> FloatArray:
        """The rows that hold real samples, oldest first.

        Statistics and normalization read this rather than the whole buffer, so
        the zeros a cold buffer is padded with cannot drag a mean towards zero
        or make a live channel look half as loud as it is.
        """
        if self._filled == 0:
            return self._data[:0]
        return self._data[-self._filled :, :]

    def time_axis(self) -> FloatArray:
        """Seconds relative to the newest sample, one per valid row.

        Evenly spaced when the stream declared a rate. Derived from the
        samples' own timestamps when it did not, which is the only honest axis
        for a stream that may deliver at any cadence it likes.
        """
        if self._filled == 0:
            return self._even_axis[:0]
        if self.mode is BufferMode.FIXED_RATE:
            return self._even_axis[-self._filled :]

        stamps = self._stamps[-self._filled :]
        newest = stamps[-1]
        if not math.isfinite(newest):
            # An irregular stream whose consumer pushed no timestamps. Nothing
            # better is available, so fall back to the even axis and say so
            # only in debug: this is a caller error, not a stream property.
            logger.debug("Timestamp-driven buffer has no usable stamps")
            return self._even_axis[-self._filled :]
        relative: FloatArray = stamps - newest
        return relative

    def channel_stats(self, labels: Sequence[str]) -> ChannelStats:
        """RMS, DC offset and peak per channel over the valid window."""
        if len(labels) != self.n_channels:
            raise ValueError(
                f"got {len(labels)} labels for {self.n_channels} channels"
            )
        window = self.valid
        if window.shape[0] == 0:
            zeros = np.zeros(self.n_channels, dtype=np.float64)
            return ChannelStats(
                labels=tuple(labels),
                rms_uv=zeros,
                offset_uv=zeros.copy(),
                peak_uv=zeros.copy(),
                samples=0,
            )

        offset = window.mean(axis=0)
        centred = window - offset
        rms = np.sqrt(np.mean(np.square(centred), axis=0))
        peak = np.max(np.abs(window), axis=0)
        return ChannelStats(
            labels=tuple(labels),
            rms_uv=rms,
            offset_uv=offset,
            peak_uv=peak,
            samples=window.shape[0],
        )


def fixed_gain_traces(
    window: FloatArray,
    scales_uv: FloatArray,
    *,
    spacing: float = 1.0,
) -> FloatArray:
    """Scale microvolts to channel slots, preserving amplitude.

    ``scales_uv[i]`` is the peak-to-peak span in microvolts that fills channel
    ``i``'s slot, so two channels drawn at the same scale are directly
    comparable by eye and a flat one stays flat. Values are clipped to half a
    slot so a railing channel cannot overwrite its neighbours — the clipping is
    visible as a trace pinned against its bounds, which is the correct reading.
    """
    if window.shape[0] == 0:
        return window
    safe = np.where(scales_uv > 0, scales_uv, 1.0)
    scaled = window / safe * spacing
    limit = spacing / 2.0
    return np.clip(scaled, -limit, limit)


def normalized_traces(window: FloatArray, *, spacing: float = 1.0) -> FloatArray:
    """Z-score each channel over the window. The explicit, non-default mode.

    Useful for reading morphology, and actively misleading for judging signal
    quality: it rescales a dead channel up to the same visual amplitude as a
    healthy one and discards the absolute microvolts entirely. The RMS readout
    is what remains trustworthy while this is on.
    """
    if window.shape[0] < 2:
        return np.zeros_like(window)
    mean = window.mean(axis=0, keepdims=True)
    std = window.std(axis=0, keepdims=True)
    std = np.where(std < 1e-9, 1.0, std)
    limit = spacing / 2.0
    # A z-score of 2.5 fills the slot, matching the prototype's spacing of 5
    # standard deviations between channel centres.
    scaled: FloatArray = np.clip(
        (window - mean) / std * (spacing / 5.0), -limit, limit
    )
    return scaled
