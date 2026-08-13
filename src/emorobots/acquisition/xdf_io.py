"""Reading a session back: completeness, and marker-locked epochs.

Refactored from ``prototypes/test_eeg1.py``. Everything here is pure analysis —
it opens a file, it never opens a socket — so it is the one module in this layer
that runs long after the session, on a machine that may have no LSL at all.

Four prototype defects are fixed here rather than documented:

**The completeness figure was inconsistent with the rate beside it.** The
prototype computed ``effective_rate`` from intervals, ``(n-1)/duration``, and
``completeness`` from samples, ``n/(nominal*duration)``. Those disagree by one
sample, so a perfect recording reported slightly over 100% — and a number that
reads 100.4% teaches the researcher that the number is noisy, which is the
opposite of what a completeness check is for. Both now come from intervals, and
``completeness`` is exactly ``effective_rate / nominal_rate``.

**Rate drift was invisible.** Epoch windows are sized from the *nominal* rate
while onsets come from real timestamps, so if the effective rate differs the
epochs quietly cover a different span of time than they claim. Fixed-shape
arrays are needed downstream, so the windows stay nominal — but
:attr:`StreamSummary.rate_mismatch` flags a discrepancy above
:data:`RATE_MISMATCH_TOLERANCE`, :attr:`Epochs.effective_rate` records what was
actually measured, and the epoching call warns. The caveat is now detectable
from the outputs instead of being a comment.

**A second EEG stream was resolved by luck.** ``by_type["EEG"][0]`` returns a
complete, plausible analysis of the wrong subject when two amplifiers were on
the network. More than one candidate raises here, exactly as it does for live
streams.

**Markers were matched with ``startswith``.** ``startswith("STIMULUS_STARTED")``
also matches a future ``STIMULUS_STARTED_LATE``, and it cannot see payload
fields at all. Matching goes through :meth:`MarkerCodec.matches` on decoded
fields.

One property this module must not violate: **markers are never deduplicated or
reordered by timestamp**. A burst delivered in one ``recv()`` shares a stamp —
the first hardware session has 17 such adjacent pairs — and each one is a
separate event. Ordering, where it is needed, is a stable sort.

Dependency constraints: standard library, ``numpy``, ``pyxdf``, and
``emorobots.core.markers``. Imports nothing from ``experiment/``, ``robot/`` or
``ui/``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pyxdf

from emorobots.acquisition.lsl_discovery import (
    AmbiguousStreamError,
    StreamNotFoundError,
)
from emorobots.core.markers import Marker, MarkerCodec, MarkerDecodeError

__all__ = [
    "DEFAULT_EEG_TYPE",
    "DEFAULT_MARKER_TYPE",
    "RATE_MISMATCH_TOLERANCE",
    "Epochs",
    "RecordedMarker",
    "StreamSummary",
    "XdfError",
    "decode_markers",
    "epoch_around_markers",
    "load_streams",
    "select_stream",
    "summarize",
]

logger = logging.getLogger(__name__)

DEFAULT_EEG_TYPE = "EEG"
DEFAULT_MARKER_TYPE = "Markers"

#: How far the effective rate may drift from the nominal one before it is
#: reported. One percent over a ten-minute recording is six seconds of
#: accumulated error at the end of the file, which is enough to move an epoch
#: off its stimulus.
RATE_MISMATCH_TOLERANCE = 0.01


class XdfError(RuntimeError):
    """An XDF file is missing, unreadable, or does not contain what was asked."""


@dataclass(frozen=True)
class StreamSummary:
    """What one stream in the file looks like, as data rather than as printout.

    ``completeness`` is a fraction, not a percentage, and is exactly
    ``effective_rate / nominal_rate``: 1.0 means every sample the nominal rate
    promised for the recorded span is present. ``None`` where the stream has no
    nominal rate, which is normal for markers and must never be reported as
    incomplete.
    """

    name: str
    type: str
    channel_count: int
    sample_count: int
    duration_s: float
    nominal_rate: float
    effective_rate: float | None
    completeness: float | None
    largest_gap_s: float | None
    first_timestamp: float | None
    last_timestamp: float | None

    @property
    def rate_mismatch(self) -> bool:
        """Whether measured and nominal rates disagree beyond the tolerance.

        Never true for an irregular stream: markers have no nominal rate, and a
        stream that never promised a rate cannot have failed to keep it.
        """
        if self.nominal_rate <= 0 or self.effective_rate is None:
            return False
        return (
            abs(self.effective_rate - self.nominal_rate) / self.nominal_rate
            > RATE_MISMATCH_TOLERANCE
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "channel_count": self.channel_count,
            "sample_count": self.sample_count,
            "duration_s": self.duration_s,
            "nominal_rate": self.nominal_rate,
            "effective_rate": self.effective_rate,
            "completeness": self.completeness,
            "rate_mismatch": self.rate_mismatch,
            "largest_gap_s": self.largest_gap_s,
            "first_timestamp": self.first_timestamp,
            "last_timestamp": self.last_timestamp,
        }


@dataclass(frozen=True)
class RecordedMarker:
    """One marker sample as it was recorded: its text, its time, its position.

    ``index`` is the sample's position in the marker stream, and it — never the
    timestamp — is what identifies it. Markers delivered in one chunk share a
    stamp, so two markers with identical times are two markers.

    ``marker`` is ``None`` when the text could not be decoded. Undecodable
    markers are kept rather than dropped: a marker nobody can parse is still
    evidence that something happened at that instant, and silently losing it
    would make the reconciliation against ``events.jsonl`` wrong.
    """

    index: int
    timestamp: float
    text: str
    marker: Marker | None

    @property
    def name(self) -> str | None:
        return None if self.marker is None else self.marker.name


@dataclass(frozen=True)
class Epochs:
    """Fixed-shape epochs, plus the measurements needed to trust them.

    ``data`` has shape ``(n_epochs, n_samples, n_channels)``. Its length comes
    from the **nominal** rate, because downstream analysis needs every epoch to
    have the same shape. ``effective_rate`` is what the recording actually ran
    at, so the discrepancy the fixed shape hides is recorded beside the array
    rather than left to be rediscovered.
    """

    data: np.ndarray
    markers: tuple[RecordedMarker, ...]
    channel_labels: tuple[str, ...]
    tmin: float
    tmax: float
    nominal_rate: float
    effective_rate: float | None
    skipped: tuple[RecordedMarker, ...] = ()

    @property
    def labels(self) -> tuple[str, ...]:
        """The event name behind each epoch, in order."""
        return tuple(m.name or "" for m in self.markers)

    @property
    def rate_mismatch(self) -> bool:
        if self.nominal_rate <= 0 or self.effective_rate is None:
            return False
        return (
            abs(self.effective_rate - self.nominal_rate) / self.nominal_rate
            > RATE_MISMATCH_TOLERANCE
        )

    def __len__(self) -> int:
        return int(self.data.shape[0])


def load_streams(
    path: str | Path,
    *,
    synchronize_clocks: bool = False,
    dejitter_timestamps: bool = False,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Load an XDF file and return its streams, with timestamps **as recorded**.

    Both of pyxdf's rewriting passes are off by default, which is the opposite
    of its own defaults and is a deliberate choice.

    ``synchronize_clocks`` maps each stream onto a common clock using the offset
    measurements LabRecorder took. Across two machines that is essential. Here
    every stream is stamped from one process's ``local_clock`` on one machine,
    so there is nothing to correct — and the correction is not free: measured on
    the first hardware session it moved every marker by 11 to 16 microseconds, which is
    enough to break the exact equality between a marker and its
    ``events.jsonl`` row that the whole timestamp chain is built to guarantee.
    Turning it on to reconcile would mean comparing a rewritten number against
    the original and calling the difference a fault.

    ``dejitter_timestamps`` replaces regular streams' timestamps with a
    regression line. That is a reasonable thing to want for analysis and a bad
    default for verification: it would move epoch onsets away from the instants
    that were actually recorded.

    Pass either explicitly when the setup earns it — a second machine, or an
    analysis that wants smoothed sample times.

    Deliberately not indexed by type. ``by_type[...][0]`` is the shape that
    invites picking the first of two amplifiers; :func:`select_stream` is the
    only way to get a single stream out of here.
    """
    target = Path(path)
    if not target.exists():
        raise XdfError(f"No XDF file at {target}")
    try:
        streams, _header = pyxdf.load_xdf(
            str(target),
            synchronize_clocks=synchronize_clocks,
            dejitter_timestamps=dejitter_timestamps,
            **kwargs,
        )
    except Exception as error:  # pyxdf raises a variety of bare exceptions
        raise XdfError(f"Could not read {target}: {error}") from error
    if not streams:
        raise XdfError(f"{target} contains no streams at all")
    return list(streams)


def select_stream(
    streams: Sequence[Mapping[str, Any]],
    *,
    name: str | None = None,
    stream_type: str | None = None,
) -> dict[str, Any]:
    """Return the one stream matching, or raise. Never picks a first.

    A file with two EEG streams and no ``name`` is an error, not a coin flip:
    the analysis that comes out of the wrong one is complete, plausible, and
    about somebody else.
    """
    candidates = list(streams)
    if stream_type is not None:
        candidates = [s for s in candidates if _stream_type(s) == stream_type]
    if name is not None:
        candidates = [s for s in candidates if _stream_name(s) == name]

    if not candidates:
        wanted = ", ".join(
            part
            for part in (
                None if name is None else f"name {name!r}",
                None if stream_type is None else f"type {stream_type!r}",
            )
            if part
        )
        raise StreamNotFoundError(
            f"No stream in the recording matches {wanted or 'the request'}. It "
            f"contains: {[_stream_name(s) for s in streams]}"
        )
    if len(candidates) > 1:
        raise AmbiguousStreamError(
            f"{len(candidates)} streams match "
            f"{name or stream_type or 'the request'}: "
            f"{[_stream_name(s) for s in candidates]}. Name the one to use; "
            f"taking the first would analyse a plausible file from the wrong "
            f"source."
        )
    return dict(candidates[0])


def summarize(streams: Iterable[Mapping[str, Any]]) -> tuple[StreamSummary, ...]:
    """Measure every stream. Reports; prints nothing.

    ``effective_rate`` and ``completeness`` are both derived from intervals, so
    they agree with each other by construction. The prototype mixed intervals
    and samples and reported slightly over 100% on a perfect recording.
    """
    summaries: list[StreamSummary] = []
    for stream in streams:
        timestamps = np.asarray(stream["time_stamps"], dtype=float)
        count = int(timestamps.size)
        nominal = _nominal_rate(stream)

        duration = 0.0
        effective: float | None = None
        completeness: float | None = None
        largest_gap: float | None = None

        if count >= 2:
            duration = float(timestamps[-1] - timestamps[0])
            if duration > 0:
                # Intervals, not samples: n samples span n-1 intervals, and
                # dividing by samples is what put the prototype over 100%.
                effective = (count - 1) / duration
                if nominal > 0:
                    completeness = effective / nominal
            gaps = np.diff(timestamps)
            largest_gap = float(gaps.max()) if gaps.size else None

        summary = StreamSummary(
            name=_stream_name(stream),
            type=_stream_type(stream),
            channel_count=_channel_count(stream),
            sample_count=count,
            duration_s=duration,
            nominal_rate=nominal,
            effective_rate=effective,
            completeness=completeness,
            largest_gap_s=largest_gap,
            first_timestamp=float(timestamps[0]) if count else None,
            last_timestamp=float(timestamps[-1]) if count else None,
        )
        if summary.rate_mismatch:
            logger.warning(
                "Stream %r ran at %.3f Hz against a nominal %.3f Hz (%.2f%% of "
                "expected). Epoch windows are sized from the nominal rate, so "
                "they cover slightly the wrong span of time; use "
                "Epochs.effective_rate rather than assuming the nominal one.",
                summary.name,
                summary.effective_rate,
                summary.nominal_rate,
                100.0 * (summary.completeness or 0.0),
            )
        summaries.append(summary)
    return tuple(summaries)


def decode_markers(
    stream: Mapping[str, Any], *, codec: MarkerCodec | None = None
) -> tuple[RecordedMarker, ...]:
    """Every marker sample, in recorded order, decoded where possible.

    Order is the stream's own and is never re-sorted; identity is the sample's
    index. Adjacent markers frequently share a timestamp — one ``recv()`` can
    carry several events — and each is its own marker.
    """
    decoder = codec if codec is not None else MarkerCodec()
    timestamps = np.asarray(stream["time_stamps"], dtype=float)
    samples = stream["time_series"]

    recorded: list[RecordedMarker] = []
    for index, (sample, timestamp) in enumerate(
        zip(samples, timestamps, strict=False)
    ):
        # One channel of strings, so a sample is a one-element sequence -- but
        # some writers hand back the bare string.
        if isinstance(sample, (list, tuple, np.ndarray)):
            text = str(sample[0])
        else:
            text = str(sample)
        try:
            marker: Marker | None = decoder.decode(text)
        except MarkerDecodeError:
            logger.warning(
                "Marker %d at %.6f could not be decoded and is kept as text: %r",
                index,
                float(timestamp),
                text,
            )
            marker = None
        recorded.append(
            RecordedMarker(
                index=index, timestamp=float(timestamp), text=text, marker=marker
            )
        )
    return tuple(recorded)


def epoch_around_markers(
    streams: Sequence[Mapping[str, Any]],
    *,
    name: str,
    where: Mapping[str, Any] | None = None,
    tmin: float = -0.5,
    tmax: float = 2.0,
    eeg_stream_name: str | None = None,
    marker_stream_name: str | None = None,
    codec: MarkerCodec | None = None,
) -> Epochs:
    """Cut fixed-length epochs from the EEG around every matching marker.

    ``name`` and ``where`` are matched with :meth:`MarkerCodec.matches` on
    decoded fields — never with ``startswith``, which would also match a future
    ``STIMULUS_STARTED_LATE`` and cannot see a payload field at all. ``where``
    selects on the payload, so ``where={"t": 2}`` epochs one trial.

    Both streams were written by LabRecorder in one clock domain, so aligning
    them is a ``searchsorted`` on the timestamps with no offset correction.
    """
    decoder = codec if codec is not None else MarkerCodec()
    eeg = select_stream(streams, name=eeg_stream_name, stream_type=DEFAULT_EEG_TYPE)
    marker_stream = select_stream(
        streams, name=marker_stream_name, stream_type=DEFAULT_MARKER_TYPE
    )

    data = np.asarray(eeg["time_series"])
    times = np.asarray(eeg["time_stamps"], dtype=float)
    nominal = _nominal_rate(eeg)
    if nominal <= 0:
        raise XdfError(
            f"EEG stream {_stream_name(eeg)!r} declares no nominal rate, so a "
            f"fixed-length epoch has no defined length. Epoch it by time "
            f"instead, or fix the stream's metadata."
        )
    if data.ndim != 2:
        raise XdfError(
            f"EEG stream {_stream_name(eeg)!r} has {data.ndim}-dimensional "
            f"samples; expected (samples, channels)."
        )

    (measured,) = summarize([eeg])
    if measured.rate_mismatch:
        logger.warning(
            "Epoching %r at its nominal %.3f Hz while it measured %.3f Hz. The "
            "epochs have the shape the nominal rate implies and cover slightly "
            "the wrong span; Epochs.effective_rate records the measurement.",
            measured.name,
            nominal,
            measured.effective_rate,
        )

    n_pre = round(abs(tmin) * nominal)
    n_post = round(tmax * nominal)
    length = n_pre + n_post
    if length <= 0:
        raise XdfError(f"An epoch of tmin={tmin} tmax={tmax} contains no samples")

    selected: list[RecordedMarker] = []
    skipped: list[RecordedMarker] = []
    windows: list[np.ndarray] = []

    for recorded in decode_markers(marker_stream, codec=decoder):
        if recorded.marker is None:
            continue
        if not decoder.matches(recorded.marker, name=name, where=where):
            continue
        onset = int(np.searchsorted(times, recorded.timestamp))
        start = onset - n_pre
        stop = onset + n_post
        if start < 0 or stop > times.size:
            # Recorded, not printed and forgotten: an epoch dropped for falling
            # off the end of the file changes the n of whatever comes next.
            skipped.append(recorded)
            continue
        windows.append(data[start:stop, :])
        selected.append(recorded)

    if skipped:
        logger.warning(
            "%d of %d matching markers fall outside the recording and were not "
            "epoched (indices %s).",
            len(skipped),
            len(skipped) + len(selected),
            [m.index for m in skipped],
        )

    stacked = (
        np.stack(windows)
        if windows
        else np.empty((0, length, data.shape[1] if data.ndim == 2 else 0))
    )
    return Epochs(
        data=stacked,
        markers=tuple(selected),
        channel_labels=channel_labels(eeg),
        tmin=tmin,
        tmax=tmax,
        nominal_rate=nominal,
        effective_rate=measured.effective_rate,
        skipped=tuple(skipped),
    )


def channel_labels(stream: Mapping[str, Any]) -> tuple[str, ...]:
    """Channel labels from the stream's XML description, or indices.

    Labels are cosmetic, so a stream that publishes none yields one label per
    channel rather than an error.
    """
    count = _channel_count(stream)
    labels = [f"ch_{index}" for index in range(count)]
    try:
        channels = stream["info"]["desc"][0]["channels"][0]["channel"]
    except (KeyError, IndexError, TypeError):
        return tuple(labels)

    for index, channel in enumerate(channels[:count]):
        try:
            label = channel["label"][0]
        except (KeyError, IndexError, TypeError):
            continue
        if label:
            labels[index] = str(label)
    return tuple(labels)


# -- reading pyxdf's nested single-element lists -----------------------------


def _stream_name(stream: Mapping[str, Any]) -> str:
    return str(stream["info"]["name"][0])


def _stream_type(stream: Mapping[str, Any]) -> str:
    return str(stream["info"]["type"][0])


def _channel_count(stream: Mapping[str, Any]) -> int:
    return int(stream["info"]["channel_count"][0])


def _nominal_rate(stream: Mapping[str, Any]) -> float:
    return float(stream["info"]["nominal_srate"][0])
