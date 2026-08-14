"""The jitter counter, asserted by saying what time it is.

``IntervalMeter`` is what the concurrency model's "instrument the drain loop
with a jitter counter" turns into, and it is also the viewer's frame meter. A
counter that reported a healthy loop when the loop was stalling would hide the
one thing it exists to reveal, so its arithmetic is checked here rather than
being trusted because the numbers on screen looked plausible.
"""

from __future__ import annotations

import pytest

from emorobots.ui.metrics import IntervalMeter


def feed(meter: IntervalMeter, periods: list[float], start: float = 100.0) -> float:
    now = start
    meter.tick(now)
    for period in periods:
        now += period
        meter.tick(now)
    return now


def test_the_first_tick_establishes_an_origin_and_is_not_an_interval():
    """Otherwise every run would report a stall at startup."""
    meter = IntervalMeter("drain", 0.005)

    assert meter.tick(100.0) is None
    assert meter.ticks == 0


def test_an_interval_is_the_gap_between_ticks():
    meter = IntervalMeter("drain", 0.005)
    meter.tick(100.0)

    assert meter.tick(100.006) == pytest.approx(0.006)
    assert meter.ticks == 1


def test_a_healthy_loop_reports_no_late_ticks():
    meter = IntervalMeter("drain", 0.005)

    feed(meter, [0.005] * 100)

    assert meter.late_ticks == 0
    assert meter.mean_period_s == pytest.approx(0.005)
    assert meter.hz == pytest.approx(200.0)


def test_a_tick_that_missed_its_slot_is_counted_late():
    meter = IntervalMeter("drain", 0.005)

    feed(meter, [0.005, 0.005, 0.050, 0.005])

    assert meter.late_ticks == 1
    assert meter.max_period_s == pytest.approx(0.050)


def test_a_slightly_long_tick_is_not_late():
    """A 5 ms timer firing at 6 ms has not gone wrong, and saying so would
    train the researcher to ignore the counter."""
    meter = IntervalMeter("drain", 0.005)

    feed(meter, [0.006] * 50)

    assert meter.late_ticks == 0


def test_equal_readings_are_not_recorded_as_an_infinitely_fast_loop():
    """The session clock is non-decreasing, not strictly increasing.

    Two equal readings mean the timer fired twice inside the clock's
    resolution. Recording a zero interval would put an infinite rate into the
    mean and a false 'fastest ever' into the display.
    """
    meter = IntervalMeter("drain", 0.005)
    meter.tick(100.0)

    assert meter.tick(100.0) is None
    assert meter.ticks == 0


def test_time_going_backwards_is_ignored_rather_than_negative():
    meter = IntervalMeter("drain", 0.005)
    meter.tick(100.0)

    assert meter.tick(99.0) is None
    assert meter.ticks == 0


def test_percentiles_describe_the_bulk_and_the_maximum_keeps_the_outlier():
    """Both numbers are on the panel because neither alone is enough.

    Nearest-rank p99 over a hundred intervals is the 99th of them, so a single
    200 ms stall does not move it. That is right for "is the loop healthy" and
    wrong for "did anything go badly", which is what the maximum answers.
    """
    meter = IntervalMeter("drain", 0.005)

    feed(meter, [0.005] * 98 + [0.100, 0.200])

    assert meter.percentile(0.50) == pytest.approx(0.005)
    assert meter.percentile(0.99) == pytest.approx(0.100)
    assert meter.max_period_s == pytest.approx(0.200)


def test_percentiles_of_an_empty_meter_are_zero_and_not_an_error():
    assert IntervalMeter("drain", 0.005).percentile(0.95) == 0.0


def test_the_histogram_accounts_for_every_tick():
    """A lifetime distribution is what a thirty-minute soak needs, and it must
    add up: a bucket that quietly dropped its outliers would report a stable
    loop no matter what happened."""
    meter = IntervalMeter("drain", 0.005)

    feed(meter, [0.005] * 10 + [0.008] * 3 + [0.030] * 2 + [1.000])

    buckets = meter.buckets()
    assert sum(buckets.values()) == meter.ticks == 16
    assert buckets[">250ms"] == 1


def test_a_deliberate_pause_is_not_recorded_as_jitter():
    meter = IntervalMeter("drain", 0.005)
    feed(meter, [0.005] * 10)

    meter.reset()
    meter.tick(1000.0)
    meter.tick(1000.005)

    assert meter.max_period_s == pytest.approx(0.005)
    assert meter.ticks == 11


def test_the_summary_is_json_serialisable_and_complete():
    meter = IntervalMeter("eeg_frames", 0.030)
    feed(meter, [0.030] * 20 + [0.090])

    report = meter.summary().to_dict()

    assert report["name"] == "eeg_frames"
    assert report["ticks"] == 21
    assert report["late_ticks"] == 1
    assert report["achieved_hz"] == pytest.approx(1 / meter.mean_period_s, rel=1e-3)
    assert sum(report["buckets"].values()) == 21


def test_a_meter_needs_a_positive_target_period():
    with pytest.raises(ValueError, match="target_period_s"):
        IntervalMeter("drain", 0.0)
