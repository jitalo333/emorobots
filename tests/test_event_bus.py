"""The bus must move arrivals without touching their timestamps or their order."""

from __future__ import annotations

import queue

import pytest

from emorobots.core.event_bus import Arrival, ArrivalKind, EventBus
from emorobots.core.messages import EventName, MessageFactory
from emorobots.core.transport.base import MessageReceiver, Stamped
from helpers import FakeClock


def test_publishing_a_message_keeps_its_arrival_stamp(robot_factory, fake_clock):
    """The bus is a conveyor, not a clock. Routing must not move a timestamp."""
    message = robot_factory.event(EventName.STIMULUS_STARTED, {"trial_index": 0})
    stamped = Stamped(message=message, received_at=1234.5)
    bus = EventBus()

    bus.publish_message(stamped)
    fake_clock()  # time passes before the FSM gets round to draining
    fake_clock()
    (arrival,) = bus.drain()

    assert arrival.received_at == 1234.5
    assert arrival.name == "STIMULUS_STARTED"
    assert arrival.kind is ArrivalKind.MESSAGE
    assert arrival.origin_time == message.sender_time
    assert arrival.message_id == message.id


def test_a_signal_needs_an_explicit_timestamp():
    """No default for `at`: a stamp must be read where the input happened."""
    bus = EventBus()

    with pytest.raises(TypeError):
        bus.publish_signal("ADVANCE", source="researcher")  # type: ignore[call-arg]


def test_signals_and_messages_come_out_the_same_shape(robot_factory):
    bus = EventBus()
    bus.publish_signal("ADVANCE", at=10.0, source="researcher")
    bus.publish_message(
        Stamped(message=robot_factory.event(EventName.PONG), received_at=11.0)
    )

    advance, pong = bus.drain()

    assert (advance.name, advance.kind) == ("ADVANCE", ArrivalKind.SIGNAL)
    assert advance.origin_time is None
    assert (pong.name, pong.kind) == ("PONG", ArrivalKind.MESSAGE)


def test_one_chunk_of_several_lines_yields_several_arrivals_sharing_one_stamp():
    """A burst is N events at one timestamp. Never one event, never re-timed.

    This is the property requirement 6 exists to protect: nothing downstream
    may deduplicate on the timestamp, because identical stamps are ordinary
    traffic rather than a duplicate.
    """
    clock = FakeClock(start=500.0, step=0.25)
    factory = MessageFactory(sender="robot", now=clock)
    sink: queue.Queue[Stamped] = queue.Queue()
    receiver = MessageReceiver(sink, clock, peer="robot")
    chunk = b"".join(
        factory.event(
            EventName.STIMULUS_MILESTONE, {"trial_index": 1, "milestone_name": name}
        ).to_line()
        for name in ("gaze_shift", "head_tilt", "torso_lean")
    )

    receiver.feed(chunk)
    bus = EventBus()
    while not sink.empty():
        bus.publish_message(sink.get_nowait())
    arrivals = bus.drain()

    assert len(arrivals) == 3
    assert len({arrival.received_at for arrival in arrivals}) == 1
    assert [arrival.payload["milestone_name"] for arrival in arrivals] == [
        "gaze_shift",
        "head_tilt",
        "torso_lean",
    ]


def test_drain_preserves_publication_order_under_equal_stamps():
    bus = EventBus()
    for index in range(5):
        bus.publish_signal(f"S{index}", at=7.0, source="test")

    assert [arrival.name for arrival in bus.drain()] == ["S0", "S1", "S2", "S3", "S4"]


def test_pump_moves_everything_a_transport_has_received(pc_factory, robot_factory):
    from emorobots.core.transport.loopback import loopback_pair

    clock = FakeClock()
    pc, robot = loopback_pair(now=clock)
    robot.send(robot_factory.event(EventName.READY, {"protocol_version": 1}))
    robot.send(robot_factory.event(EventName.PONG, {"ping_id": "p1"}))

    bus = EventBus()
    moved = bus.pump(pc)

    assert moved == 2
    assert [arrival.name for arrival in bus.drain()] == ["READY", "PONG"]


def test_a_full_bus_drops_and_counts_rather_than_raising():
    bus = EventBus(maxsize=1)

    assert bus.publish_signal("A", at=1.0, source="test") is not None
    bus.publish_signal("B", at=2.0, source="test")

    assert bus.dropped_count == 1
    assert [arrival.name for arrival in bus.drain()] == ["A"]


def test_a_non_finite_timestamp_is_refused():
    with pytest.raises(ValueError, match="finite"):
        Arrival(
            name="X",
            kind=ArrivalKind.SIGNAL,
            source="test",
            received_at=float("inf"),
        )
