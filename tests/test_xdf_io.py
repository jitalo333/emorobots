"""Reading a session back: the four prototype defects, pinned.

The streams here are built by hand rather than loaded from a file. pyxdf's
output is plain dicts of lists, so fabricating them costs nothing and buys
exact control over the cases that matter — a recording that is perfect to the
sample, one that drifted, two amplifiers, and a burst of markers sharing one
timestamp.
"""

from __future__ import annotations

import numpy as np
import pytest

from emorobots.acquisition.lsl_discovery import (
    AmbiguousStreamError,
    StreamNotFoundError,
)
from emorobots.acquisition.xdf_io import (
    XdfError,
    channel_labels,
    decode_markers,
    epoch_around_markers,
    select_stream,
    summarize,
)
from emorobots.core.markers import Marker, MarkerCodec

CODEC = MarkerCodec()


def eeg_stream(
    *,
    name: str = "CAP_A",
    rate: float = 100.0,
    samples: int = 1000,
    actual_rate: float | None = None,
    start: float = 1000.0,
    channels: int = 4,
    labels: list[str] | None = None,
):
    """A regular EEG stream. ``actual_rate`` makes it drift from its nominal."""
    step = 1.0 / (actual_rate if actual_rate is not None else rate)
    timestamps = start + np.arange(samples) * step
    data = np.tile(np.arange(samples, dtype=float).reshape(-1, 1), (1, channels))
    info = {
        "name": [name],
        "type": ["EEG"],
        "channel_count": [str(channels)],
        "nominal_srate": [str(rate)],
    }
    if labels is not None:
        info["desc"] = [
            {"channels": [{"channel": [{"label": [text]} for text in labels]}]}
        ]
    return {"info": info, "time_stamps": timestamps, "time_series": data}


def marker_stream(pairs, *, name: str = "Markers"):
    """``pairs`` is a sequence of (text, timestamp)."""
    return {
        "info": {
            "name": [name],
            "type": ["Markers"],
            "channel_count": ["1"],
            "nominal_srate": ["0.0"],
        },
        "time_stamps": np.asarray([t for _, t in pairs], dtype=float),
        "time_series": [[text] for text, _ in pairs],
    }


def encoded(name: str, **fields) -> str:
    return CODEC.encode(Marker(name=name, fields=fields))


# -- completeness ------------------------------------------------------------


def test_a_perfect_recording_reads_exactly_one_hundred_percent():
    """The prototype's off-by-one, pinned.

    It measured the rate from intervals and completeness from samples, so this
    case reported slightly over 100% — and a completeness figure that overshoots
    on a perfect file teaches the reader that the number is noise.
    """
    (summary,) = summarize([eeg_stream(rate=100.0, samples=1000)])

    assert summary.sample_count == 1000
    assert summary.effective_rate == pytest.approx(100.0)
    assert summary.completeness == pytest.approx(1.0)
    assert not summary.rate_mismatch


def test_a_drifting_recording_is_flagged():
    (summary,) = summarize(
        [eeg_stream(rate=100.0, actual_rate=95.0, samples=1000)]
    )

    assert summary.effective_rate == pytest.approx(95.0)
    assert summary.completeness == pytest.approx(0.95)
    assert summary.rate_mismatch


def test_drift_inside_the_tolerance_is_not_flagged():
    (summary,) = summarize(
        [eeg_stream(rate=100.0, actual_rate=99.5, samples=1000)]
    )

    assert not summary.rate_mismatch


def test_an_irregular_stream_is_never_incomplete():
    """Markers have no nominal rate and cannot have failed to keep one."""
    (summary,) = summarize(
        [marker_stream([(encoded("A"), 1.0), (encoded("B"), 2.0)])]
    )

    assert summary.nominal_rate == 0.0
    assert summary.completeness is None
    assert not summary.rate_mismatch


def test_a_gap_is_measured():
    stream = eeg_stream(samples=10)
    stream["time_stamps"] = np.asarray(
        [0.0, 0.01, 0.02, 0.5, 0.51, 0.52, 0.53, 0.54, 0.55, 0.56]
    )
    (summary,) = summarize([stream])

    assert summary.largest_gap_s == pytest.approx(0.48)


def test_an_empty_stream_summarizes_without_dividing_by_zero():
    stream = eeg_stream(samples=0)
    (summary,) = summarize([stream])

    assert summary.sample_count == 0
    assert summary.effective_rate is None
    assert summary.completeness is None
    assert summary.first_timestamp is None


# -- selecting a stream ------------------------------------------------------


def test_two_eeg_streams_is_an_error_not_a_choice():
    """``by_type["EEG"][0]``, refused.

    The analysis that comes out of the wrong amplifier is complete, plausible,
    and about somebody else.
    """
    streams = [eeg_stream(name="CAP_A"), eeg_stream(name="CAP_B")]

    with pytest.raises(AmbiguousStreamError, match="Name the one"):
        select_stream(streams, stream_type="EEG")

    assert select_stream(streams, name="CAP_B")["info"]["name"][0] == "CAP_B"


def test_a_missing_stream_lists_what_the_file_does_contain():
    streams = [eeg_stream(name="CAP_A")]

    with pytest.raises(StreamNotFoundError, match="CAP_A"):
        select_stream(streams, name="CAP_MISSING")


# -- markers -----------------------------------------------------------------


def test_markers_sharing_a_timestamp_are_separate_markers():
    """The burst. Three events in one chunk share one stamp.

    The first hardware session contains 17 such adjacent pairs. Anything that
    collapsed them by time would silently lose two thirds of this stream.
    """
    stream = marker_stream(
        [
            (encoded("RECORDING_CONFIRMED"), 500.0),
            (encoded("START_STIMULUS"), 500.0),
            (encoded("STATE_CHANGED"), 500.0),
            (encoded("STIMULUS_STARTED"), 500.5),
        ]
    )

    recorded = decode_markers(stream)

    assert len(recorded) == 4
    assert [m.index for m in recorded] == [0, 1, 2, 3]
    assert [m.timestamp for m in recorded[:3]] == [500.0, 500.0, 500.0]
    assert [m.name for m in recorded] == [
        "RECORDING_CONFIRMED",
        "START_STIMULUS",
        "STATE_CHANGED",
        "STIMULUS_STARTED",
    ]


def test_an_undecodable_marker_is_kept_rather_than_dropped():
    stream = marker_stream([(encoded("A"), 1.0), ("not json at all", 2.0)])

    recorded = decode_markers(stream)

    assert len(recorded) == 2
    assert recorded[1].marker is None
    assert recorded[1].name is None
    assert recorded[1].text == "not json at all"


# -- epoching ----------------------------------------------------------------


def build_session(*, rate: float = 100.0, actual_rate: float | None = None):
    eeg = eeg_stream(rate=rate, actual_rate=actual_rate, samples=1000, start=1000.0)
    markers = marker_stream(
        [
            (encoded("STIMULUS_STARTED", t=0), 1002.0),
            (encoded("STIMULUS_STARTED_LATE", t=0), 1003.0),
            (encoded("STIMULUS_STARTED", t=1), 1005.0),
            (encoded("STATE_CHANGED"), 1006.0),
        ]
    )
    return [eeg, markers]


def test_matching_is_on_the_decoded_name_not_a_prefix():
    """``startswith`` would also take STIMULUS_STARTED_LATE."""
    epochs = epoch_around_markers(
        build_session(), name="STIMULUS_STARTED", tmin=-0.5, tmax=1.0
    )

    assert len(epochs) == 2
    assert set(epochs.labels) == {"STIMULUS_STARTED"}
    assert epochs.data.shape == (2, 150, 4)


def test_a_payload_field_selects_one_trial():
    epochs = epoch_around_markers(
        build_session(), name="STIMULUS_STARTED", where={"t": 1}, tmin=0.0, tmax=1.0
    )

    assert len(epochs) == 1
    assert epochs.markers[0].marker.get("t") == 1


def test_the_measured_rate_travels_with_the_epochs():
    """The fixed-shape window hides drift, so the measurement is recorded."""
    epochs = epoch_around_markers(
        build_session(rate=100.0, actual_rate=95.0),
        name="STIMULUS_STARTED",
        tmin=0.0,
        tmax=1.0,
    )

    assert epochs.nominal_rate == 100.0
    assert epochs.effective_rate == pytest.approx(95.0)
    assert epochs.rate_mismatch
    # The window is still the shape the nominal rate implies: downstream needs
    # every epoch to have one shape.
    assert epochs.data.shape[1] == 100


def test_an_epoch_off_the_end_is_skipped_and_counted():
    streams = build_session()
    streams[1] = marker_stream(
        [
            (encoded("STIMULUS_STARTED"), 1000.05),  # too close to the start
            (encoded("STIMULUS_STARTED"), 1005.0),
            (encoded("STIMULUS_STARTED"), 1009.95),  # too close to the end
        ]
    )

    epochs = epoch_around_markers(streams, name="STIMULUS_STARTED", tmin=-0.5, tmax=1.0)

    assert len(epochs) == 1
    assert [m.index for m in epochs.skipped] == [0, 2]


def test_no_matching_marker_gives_an_empty_but_shaped_result():
    epochs = epoch_around_markers(build_session(), name="NOTHING_LIKE_THIS")

    assert len(epochs) == 0
    assert epochs.data.shape[0] == 0
    assert epochs.labels == ()


def test_an_eeg_stream_without_a_rate_cannot_be_epoched():
    streams = build_session()
    streams[0]["info"]["nominal_srate"] = ["0.0"]

    with pytest.raises(XdfError, match="no nominal rate"):
        epoch_around_markers(streams, name="STIMULUS_STARTED")


def test_epoching_refuses_to_choose_between_two_amplifiers():
    streams = build_session()
    streams.append(eeg_stream(name="CAP_B"))

    with pytest.raises(AmbiguousStreamError):
        epoch_around_markers(streams, name="STIMULUS_STARTED")

    epochs = epoch_around_markers(
        streams, name="STIMULUS_STARTED", eeg_stream_name="CAP_A"
    )
    assert len(epochs) == 2


# -- channel labels ----------------------------------------------------------


def test_channel_labels_come_from_the_metadata_when_it_is_there():
    stream = eeg_stream(channels=3, labels=["Fz", "Cz", "Pz"])

    assert channel_labels(stream) == ("Fz", "Cz", "Pz")


def test_channel_labels_fall_back_to_indices():
    assert channel_labels(eeg_stream(channels=3)) == ("ch_0", "ch_1", "ch_2")
