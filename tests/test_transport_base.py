"""The arrival-timestamp guarantee, line reassembly and malformed-line handling.

These test :class:`MessageReceiver` directly, because it is the single place in
the codebase that creates a :class:`Stamped`. If the guarantee holds here it
holds for every backend, and the TCP and loopback suites then only have to
prove that they route bytes through it.
"""

from __future__ import annotations

import queue

import pytest

from emorobots.core.messages import EventName, MessageFactory
from emorobots.core.transport.base import (
    MessageReceiver,
    Stamped,
    Transport,
    drain,
)
from emorobots.core.transport.loopback import LoopbackTransport
from emorobots.core.transport.tcp_json import TcpJsonClient, TcpJsonServer
from helpers import FakeClock


@pytest.fixture
def sink() -> queue.Queue[Stamped]:
    return queue.Queue()


@pytest.fixture
def receiver(sink: queue.Queue[Stamped], fake_clock: FakeClock) -> MessageReceiver:
    return MessageReceiver(sink, fake_clock, peer="test")


# -- the guarantee -----------------------------------------------------------


def test_stamped_requires_an_explicit_timestamp(robot_factory: MessageFactory):
    event = robot_factory.event(EventName.BLANK_SHOWN)

    with pytest.raises(TypeError):
        Stamped(message=event)  # type: ignore[call-arg]


def test_stamped_rejects_a_non_finite_timestamp(robot_factory: MessageFactory):
    event = robot_factory.event(EventName.BLANK_SHOWN)

    with pytest.raises(ValueError, match="finite"):
        Stamped(message=event, received_at=float("nan"))


def test_clock_is_read_once_per_chunk_before_parsing(
    receiver: MessageReceiver,
    sink: queue.Queue[Stamped],
    fake_clock: FakeClock,
    robot_factory: MessageFactory,
):
    # The factory consumed three readings building the events below, so the
    # arrival stamp is the fourth. Reading the clock after decoding, or once
    # per message, would produce a different, detectable value.
    events = [
        robot_factory.event(EventName.STIMULUS_MILESTONE, {"trial_index": 0, "n": i})
        for i in range(3)
    ]
    chunk = b"".join(event.to_line() for event in events)
    expected_arrival = fake_clock.value

    assert receiver.feed(chunk) == 3

    stamped = drain(sink)
    assert [item.received_at for item in stamped] == [expected_arrival] * 3
    assert [item.message.payload["n"] for item in stamped] == [0, 1, 2]


def test_stamps_are_monotonically_ordered(
    receiver: MessageReceiver,
    sink: queue.Queue[Stamped],
    robot_factory: MessageFactory,
):
    for index in range(50):
        event = robot_factory.event(
            EventName.STIMULUS_MILESTONE, {"trial_index": 0, "n": index}
        )
        receiver.feed(event.to_line())

    stamps = [item.received_at for item in drain(sink)]

    assert len(stamps) == 50
    assert stamps == sorted(stamps)
    assert stamps == list(dict.fromkeys(stamps))  # one chunk each, so all distinct


def test_stamp_is_taken_at_arrival_not_at_dequeue(
    receiver: MessageReceiver,
    sink: queue.Queue[Stamped],
    fake_clock: FakeClock,
    robot_factory: MessageFactory,
):
    event = robot_factory.event(EventName.STIMULUS_STARTED, {"trial_index": 0})
    arrival = fake_clock.value
    receiver.feed(event.to_line())

    # Time passes: the state machine was busy elsewhere before draining.
    for _ in range(100):
        fake_clock()

    stamped = drain(sink)[0]

    assert stamped.received_at == arrival


# -- line reassembly ---------------------------------------------------------


def test_object_split_across_two_chunks_decodes_once_complete(
    receiver: MessageReceiver,
    sink: queue.Queue[Stamped],
    robot_factory: MessageFactory,
):
    line = robot_factory.event(
        EventName.STIMULUS_ENDED, {"trial_index": 2, "is_last": True}
    ).to_line()
    head, tail = line[:17], line[17:]

    assert receiver.feed(head) == 0
    assert drain(sink) == []
    assert receiver.pending_bytes == len(head)

    assert receiver.feed(tail) == 1
    message = drain(sink)[0].message
    assert message.name == "STIMULUS_ENDED"
    assert message.payload["is_last"] is True
    assert receiver.pending_bytes == 0


def test_object_split_byte_by_byte_decodes(
    receiver: MessageReceiver,
    sink: queue.Queue[Stamped],
    robot_factory: MessageFactory,
):
    line = robot_factory.event(
        EventName.STIMULUS_MILESTONE,
        {"trial_index": 1, "milestone_name": "arm_raise"},
    ).to_line()

    queued = sum(receiver.feed(line[index : index + 1]) for index in range(len(line)))

    assert queued == 1
    assert drain(sink)[0].message.payload["milestone_name"] == "arm_raise"


def test_chunk_containing_several_lines_and_a_partial_tail(
    receiver: MessageReceiver,
    sink: queue.Queue[Stamped],
    robot_factory: MessageFactory,
):
    lines = [
        robot_factory.event(EventName.STIMULUS_MILESTONE, {"n": index}).to_line()
        for index in range(3)
    ]
    blob = b"".join(lines)
    split = len(lines[0]) + len(lines[1]) + 5

    assert receiver.feed(blob[:split]) == 2
    assert receiver.feed(blob[split:]) == 1
    assert [item.message.payload["n"] for item in drain(sink)] == [0, 1, 2]


def test_partial_stamp_belongs_to_the_chunk_that_completed_the_line(
    receiver: MessageReceiver,
    sink: queue.Queue[Stamped],
    fake_clock: FakeClock,
    robot_factory: MessageFactory,
):
    line = robot_factory.event(EventName.BLANK_SHOWN).to_line()

    receiver.feed(line[:10])
    completing_arrival = fake_clock.value
    receiver.feed(line[10:])

    assert drain(sink)[0].received_at == completing_arrival


def test_crlf_line_endings_are_tolerated(
    receiver: MessageReceiver,
    sink: queue.Queue[Stamped],
    robot_factory: MessageFactory,
):
    json_text = robot_factory.event(EventName.BLANK_SHOWN).to_json()

    assert receiver.feed(json_text.encode("utf-8") + b"\r\n") == 1
    assert drain(sink)[0].message.name == "BLANK_SHOWN"


def test_blank_lines_are_ignored_silently(
    receiver: MessageReceiver, sink: queue.Queue[Stamped]
):
    assert receiver.feed(b"\n\n   \n") == 0
    assert drain(sink) == []
    assert receiver.dropped_count == 0


def test_empty_chunk_queues_nothing(
    receiver: MessageReceiver, sink: queue.Queue[Stamped]
):
    # An empty recv() means EOF, not a message.
    assert receiver.feed(b"") == 0
    assert drain(sink) == []


# -- malformed input ---------------------------------------------------------


def test_malformed_line_is_dropped_and_the_stream_continues(
    receiver: MessageReceiver,
    sink: queue.Queue[Stamped],
    robot_factory: MessageFactory,
    caplog,
):
    good = robot_factory.event(EventName.BLANK_SHOWN).to_line()

    with caplog.at_level("WARNING", logger="emorobots.core.transport.base"):
        queued = receiver.feed(b"{not json}\n" + good)

    assert queued == 1
    assert receiver.dropped_count == 1
    assert drain(sink)[0].message.name == "BLANK_SHOWN"
    assert any("malformed line" in record.message for record in caplog.records)


def test_invalid_utf8_is_dropped_not_raised(
    receiver: MessageReceiver, sink: queue.Queue[Stamped]
):
    assert receiver.feed(b"\xff\xfe\x00bad\n") == 0
    assert receiver.dropped_count == 1
    assert drain(sink) == []


def test_unknown_message_is_queued_rather_than_dropped(
    receiver: MessageReceiver, sink: queue.Queue[Stamped]
):
    line = (
        b'{"v":1,"id":"z","kind":"event","name":"FUTURE","sender":"robot",'
        b'"sender_time":1.0,"payload":{}}\n'
    )

    assert receiver.feed(line) == 1
    assert receiver.dropped_count == 0
    assert drain(sink)[0].message.name == "FUTURE"


def test_oversized_line_is_discarded_and_the_stream_resynchronises(
    sink: queue.Queue[Stamped], fake_clock: FakeClock, robot_factory: MessageFactory
):
    receiver = MessageReceiver(sink, fake_clock, peer="flood", max_line_bytes=64)
    good = robot_factory.event(EventName.BLANK_SHOWN).to_line()

    assert receiver.feed(b"x" * 200) == 0
    assert receiver.pending_bytes == 0
    assert receiver.feed(b"more garbage\n" + good) == 1
    assert drain(sink)[0].message.name == "BLANK_SHOWN"


def test_full_queue_drops_rather_than_blocking(
    fake_clock: FakeClock, robot_factory: MessageFactory, caplog
):
    bounded: queue.Queue[Stamped] = queue.Queue(maxsize=1)
    receiver = MessageReceiver(bounded, fake_clock, peer="slow")

    with caplog.at_level("ERROR", logger="emorobots.core.transport.base"):
        for _ in range(3):
            receiver.feed(robot_factory.event(EventName.BLANK_SHOWN).to_line())

    assert bounded.qsize() == 1
    assert receiver.dropped_count == 2
    assert any("queue is full" in record.message for record in caplog.records)


# -- helpers -----------------------------------------------------------------


def test_drain_returns_immediately_when_empty(sink: queue.Queue[Stamped]):
    assert drain(sink) == []


def test_drain_waits_for_the_first_item_then_takes_the_rest(
    sink: queue.Queue[Stamped], robot_factory: MessageFactory, fake_clock: FakeClock
):
    for _ in range(3):
        sink.put(
            Stamped(
                message=robot_factory.event(EventName.BLANK_SHOWN),
                received_at=fake_clock(),
            )
        )

    assert len(drain(sink, timeout=0.5)) == 3


def test_transit_is_the_difference_between_arrival_and_sender_time(
    robot_factory: MessageFactory,
):
    event = robot_factory.event(EventName.BLANK_SHOWN)

    stamped = Stamped(message=event, received_at=event.sender_time + 0.004)

    assert stamped.transit_s == pytest.approx(0.004)


def test_backends_satisfy_the_transport_protocol():
    assert isinstance(LoopbackTransport("x"), Transport)
    assert isinstance(TcpJsonClient(), Transport)
    assert isinstance(TcpJsonServer(), Transport)
