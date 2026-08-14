"""The viewer's numbers, asserted without a screen.

The buffer, the ``nominal_srate == 0`` fallback, the per-channel statistics and
both display transforms are the parts of the EEG viewer that can be wrong in a
way nobody would notice by looking — a dead channel drawn as a healthy one is
exactly the failure that looks fine. So they live outside the widget and are
tested here.
"""

from __future__ import annotations

import numpy as np
import pytest

from emorobots.ui.eeg_buffer import (
    MIN_CAPACITY,
    BufferMode,
    ScrollingBuffer,
    fixed_gain_traces,
    normalized_traces,
)

LABELS = ("a", "b")


def ramp(count: int, channels: int = 2, start: float = 0.0) -> np.ndarray:
    """``count`` rows of distinguishable values, so ordering is checkable."""
    base = np.arange(start, start + count, dtype=float).reshape(-1, 1)
    return np.hstack([base + channel * 1000.0 for channel in range(channels)])


# -- sizing and the irregular-rate fallback -----------------------------------


def test_a_regular_stream_sizes_its_window_from_the_nominal_rate():
    buffer = ScrollingBuffer(2, window_s=5.0, nominal_srate=250.0)

    assert buffer.mode is BufferMode.FIXED_RATE
    assert buffer.capacity == 1250


@pytest.mark.parametrize("srate", [0.0, -1.0, float("nan"), float("inf")])
def test_an_unusable_rate_falls_back_to_a_timestamp_driven_buffer(srate):
    """The prototype's ``int(WINDOW_SECONDS * 0)`` is a buffer of length zero.

    LSL uses ``nominal_srate == 0`` for an irregular stream, so this is not a
    hypothetical. The failure it produced was a viewer that displayed nothing
    and said nothing about why.
    """
    buffer = ScrollingBuffer(
        2, window_s=5.0, nominal_srate=srate, fallback_rate_hz=200.0
    )

    assert buffer.mode is BufferMode.TIMESTAMP_DRIVEN
    assert buffer.capacity == 1000


def test_the_fallback_warns_rather_than_failing_silently(caplog):
    with caplog.at_level("WARNING"):
        ScrollingBuffer(1, window_s=1.0, nominal_srate=0.0)

    assert "irregular-rate" in caplog.text


def test_an_absurdly_short_window_still_yields_a_drawable_buffer():
    buffer = ScrollingBuffer(1, window_s=0.001, nominal_srate=1.0)

    assert buffer.capacity == MIN_CAPACITY


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"n_channels": 0}, "at least one channel"),
        ({"window_s": 0.0}, "window_s"),
        ({"fallback_rate_hz": 0.0}, "fallback_rate_hz"),
    ],
)
def test_a_buffer_that_cannot_work_is_refused(kwargs, match):
    defaults = {
        "n_channels": 2,
        "window_s": 5.0,
        "nominal_srate": 250.0,
        "fallback_rate_hz": 256.0,
    }
    defaults.update(kwargs)
    n_channels = defaults.pop("n_channels")

    with pytest.raises(ValueError, match=match):
        ScrollingBuffer(n_channels, **defaults)


# -- pushing ------------------------------------------------------------------


def test_the_newest_sample_is_always_last():
    buffer = ScrollingBuffer(2, window_s=1.0, nominal_srate=10.0)

    buffer.push(ramp(4))

    assert buffer.valid[-1, 0] == 3.0
    assert buffer.valid[0, 0] == 0.0


def test_only_real_samples_count_as_valid():
    """Warm-up zeros must not reach a mean, a standard deviation or an RMS."""
    buffer = ScrollingBuffer(2, window_s=1.0, nominal_srate=10.0)

    buffer.push(ramp(3))

    assert buffer.filled == 3
    assert buffer.valid.shape == (3, 2)
    assert not buffer.is_warm


def test_the_window_scrolls_once_it_is_full():
    buffer = ScrollingBuffer(1, window_s=1.0, nominal_srate=4.0)

    buffer.push(ramp(4, channels=1))
    buffer.push(ramp(2, channels=1, start=100.0))

    assert buffer.is_warm
    assert list(buffer.valid[:, 0]) == [2.0, 3.0, 100.0, 101.0]


def test_a_chunk_longer_than_the_window_keeps_its_tail():
    buffer = ScrollingBuffer(1, window_s=1.0, nominal_srate=4.0)

    buffer.push(ramp(10, channels=1))

    assert list(buffer.valid[:, 0]) == [6.0, 7.0, 8.0, 9.0]
    assert buffer.pushed == 10


def test_an_empty_chunk_changes_nothing():
    buffer = ScrollingBuffer(2, window_s=1.0, nominal_srate=10.0)

    assert buffer.push([]) == 0
    assert buffer.filled == 0


def test_a_chunk_of_the_wrong_width_is_refused():
    buffer = ScrollingBuffer(2, window_s=1.0, nominal_srate=10.0)

    with pytest.raises(ValueError, match="shape"):
        buffer.push([[1.0, 2.0, 3.0]])


def test_timestamps_must_match_the_samples_they_describe():
    buffer = ScrollingBuffer(1, window_s=1.0, nominal_srate=10.0)

    with pytest.raises(ValueError, match="timestamps"):
        buffer.push([[1.0], [2.0]], [0.1])


# -- the time axis ------------------------------------------------------------


def test_a_regular_stream_gets_an_evenly_spaced_axis():
    buffer = ScrollingBuffer(1, window_s=1.0, nominal_srate=4.0)
    buffer.push(ramp(4, channels=1))

    axis = buffer.time_axis()

    assert axis[-1] == pytest.approx(0.0)
    assert axis[0] == pytest.approx(-1.0)


def test_an_irregular_stream_takes_its_axis_from_the_sample_timestamps():
    """Unevenly delivered samples must be drawn where they actually landed."""
    buffer = ScrollingBuffer(1, window_s=1.0, nominal_srate=0.0)

    buffer.push([[1.0], [2.0], [3.0]], [10.0, 10.5, 12.0])

    assert list(buffer.time_axis()) == pytest.approx([-2.0, -1.5, 0.0])


def test_the_axis_is_empty_before_the_first_sample():
    buffer = ScrollingBuffer(1, window_s=1.0, nominal_srate=4.0)

    assert buffer.time_axis().size == 0


# -- the quality readout ------------------------------------------------------


def test_rms_is_taken_about_the_window_mean():
    """A large DC offset must not be reported as signal amplitude.

    An electrode sitting at 500 µV with a 10 µV oscillation on it is a drifting
    electrode carrying a normal signal, and the two numbers say so separately.
    """
    buffer = ScrollingBuffer(1, window_s=1.0, nominal_srate=4.0)
    buffer.push([[500.0], [510.0], [500.0], [490.0]])

    stats = buffer.channel_stats(("x",))

    assert stats.offset_uv[0] == pytest.approx(500.0)
    assert stats.rms_uv[0] == pytest.approx(np.sqrt(50.0))
    assert stats.peak_uv[0] == pytest.approx(510.0)


def test_a_dead_channel_reads_as_dead():
    buffer = ScrollingBuffer(2, window_s=1.0, nominal_srate=4.0)
    buffer.push([[0.0, 30.0], [0.0, -30.0], [0.0, 30.0], [0.0, -30.0]])

    stats = buffer.channel_stats(LABELS)

    assert stats.dead(threshold_uv=0.5) == (0,)


def test_a_railing_channel_reads_as_railed():
    buffer = ScrollingBuffer(2, window_s=1.0, nominal_srate=4.0)
    buffer.push([[5.0, 900.0], [-5.0, -900.0], [5.0, 900.0], [-5.0, -900.0]])

    stats = buffer.channel_stats(LABELS)

    assert stats.railed(threshold_uv=500.0) == (1,)


def test_statistics_before_the_first_sample_are_zero_and_not_an_error():
    buffer = ScrollingBuffer(2, window_s=1.0, nominal_srate=4.0)

    stats = buffer.channel_stats(LABELS)

    assert stats.samples == 0
    assert list(stats.rms_uv) == [0.0, 0.0]


def test_labels_must_match_the_channel_count():
    buffer = ScrollingBuffer(2, window_s=1.0, nominal_srate=4.0)

    with pytest.raises(ValueError, match="labels"):
        buffer.channel_stats(("only-one",))


# -- the two display modes ----------------------------------------------------


def test_fixed_gain_keeps_two_channels_comparable():
    """The default mode, and the reason it is the default.

    At one scale, a channel with half the amplitude is drawn at half the
    height. That is what makes a dead channel visible as a flat line.
    """
    window = np.array([[100.0, 50.0], [-100.0, -50.0]])
    scales = np.array([200.0, 200.0])

    traces = fixed_gain_traces(window, scales, spacing=1.0)

    assert traces[0, 0] == pytest.approx(0.5)
    assert traces[0, 1] == pytest.approx(0.25)


def test_fixed_gain_clips_at_half_a_slot_so_channels_cannot_overlap():
    window = np.array([[10_000.0], [-10_000.0]])

    traces = fixed_gain_traces(window, np.array([200.0]), spacing=1.0)

    assert traces.max() == pytest.approx(0.5)
    assert traces.min() == pytest.approx(-0.5)


def test_a_scale_of_zero_does_not_divide_by_zero():
    window = np.array([[1.0], [-1.0]])

    traces = fixed_gain_traces(window, np.array([0.0]), spacing=1.0)

    assert np.isfinite(traces).all()


def test_normalizing_makes_a_quiet_channel_look_like_a_loud_one():
    """The property that makes this mode wrong as a default, asserted.

    Two channels an order of magnitude apart in amplitude come out drawn at the
    same height. Useful for reading morphology, and a quality monitor that did
    this by default would be actively misleading.
    """
    window = np.array([[100.0, 10.0], [-100.0, -10.0], [100.0, 10.0]])

    traces = normalized_traces(window, spacing=1.0)

    assert traces[:, 0] == pytest.approx(traces[:, 1])


def test_normalizing_a_flat_channel_does_not_divide_by_zero():
    window = np.zeros((8, 2))

    traces = normalized_traces(window, spacing=1.0)

    assert np.isfinite(traces).all()
    assert traces.max() == 0.0


def test_normalizing_too_few_samples_yields_a_flat_trace():
    assert normalized_traces(np.array([[1.0]]), spacing=1.0).tolist() == [[0.0]]
