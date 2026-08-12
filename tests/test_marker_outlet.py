"""The live marker sink: it passes timestamps through and it closes cleanly.

Two properties, both of which have already gone wrong somewhere:

* the timestamp reaches ``push_sample`` exactly as given, and no clock is read
  on the way — a marker stamped at push time is tens of milliseconds late,
  jittered by the drain loop, and disagrees with ``events.jsonl`` for the same
  event, which no analysis can detect;
* ``close()`` leaves an object that explains itself instead of raising
  ``AttributeError`` from a ``None`` outlet, which is what the prototype did.
"""

from __future__ import annotations

import pytest

from emorobots.acquisition.marker_outlet import (
    LslMarkerOutlet,
    MarkerStreamSpec,
    OutletClosedError,
)
from emorobots.core.event_log import EventRecorder
from emorobots.core.markers import MarkerCodec


class FakeOutlet:
    def __init__(self, *, consumer: bool = True) -> None:
        self.pushed: list[tuple[list[str], float]] = []
        self.consumer = consumer

    def push_sample(self, sample: list[str], timestamp: float) -> None:
        self.pushed.append((sample, timestamp))

    def wait_for_consumers(self, timeout: float) -> bool:
        return self.consumer

    def have_consumers(self) -> bool:
        return self.consumer


def build(**kwargs) -> tuple[LslMarkerOutlet, FakeOutlet]:
    fake = FakeOutlet(**kwargs)
    return LslMarkerOutlet(MarkerStreamSpec(name="TestMarkers"), outlet=fake), fake


def test_emit_passes_the_timestamp_through_untouched():
    outlet, fake = build()
    outlet.emit('{"e":"STIMULUS_STARTED","t":3}', timestamp=12345.678901)

    assert fake.pushed == [(['{"e":"STIMULUS_STARTED","t":3}'], 12345.678901)]
    assert outlet.pushed_count == 1


def test_emit_requires_a_timestamp():
    """No default, so forgetting it is a TypeError and not a silent bias."""
    outlet, _ = build()
    with pytest.raises(TypeError):
        outlet.emit("x")  # type: ignore[call-arg]


def test_the_event_recorder_and_the_marker_carry_one_instant(tmp_path):
    """The property the whole timestamp chain exists for, end to end."""
    outlet, fake = build()
    recorder = EventRecorder(tmp_path, sink=outlet)
    try:
        event = recorder.record(
            "STIMULUS_STARTED",
            at=999.5,
            kind="message",
            source="robot",
            state="AWAITING_STIMULUS_START",
            payload={"trial_index": 0},
        )
    finally:
        recorder.close()

    (sample, timestamp) = fake.pushed[0]
    assert timestamp == event.at == 999.5
    assert MarkerCodec().decode(sample[0]).name == "STIMULUS_STARTED"


def test_close_leaves_a_usable_object_that_says_it_is_closed():
    outlet, _ = build()
    outlet.close()

    assert outlet.is_closed
    with pytest.raises(OutletClosedError, match="closed"):
        outlet.emit("x", timestamp=1.0)
    with pytest.raises(OutletClosedError):
        outlet.wait_for_consumer(0.0)
    outlet.close()  # idempotent


def test_wait_for_consumer_reports_whether_anything_attached():
    attached, _ = build(consumer=True)
    assert attached.wait_for_consumer(0.0) is True
    assert attached.has_consumer() is True

    alone, _ = build(consumer=False)
    assert alone.wait_for_consumer(0.0) is False


def test_is_resolvable_uses_the_injected_resolver():
    class FakeInfo:
        def name(self) -> str:
            return "TestMarkers"

        def source_id(self) -> str:
            return "src"

        def type(self) -> str:
            return "Markers"

    found = LslMarkerOutlet(
        MarkerStreamSpec(name="TestMarkers"),
        outlet=FakeOutlet(),
        resolve=lambda prop, value, timeout: [FakeInfo()],
    )
    assert found.is_resolvable(0.01) is True

    absent = LslMarkerOutlet(
        MarkerStreamSpec(name="TestMarkers"),
        outlet=FakeOutlet(),
        resolve=lambda prop, value, timeout: [],
    )
    assert absent.is_resolvable(0.01) is False
