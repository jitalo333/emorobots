"""Round trips and framing over the in-process backend."""

from __future__ import annotations

import pytest

from emorobots.core.messages import (
    Command,
    CommandName,
    Event,
    EventName,
    MessageFactory,
    UnknownMessage,
)
from emorobots.core.transport.base import NotConnectedError, TransportClosedError
from emorobots.core.transport.loopback import LoopbackTransport, loopback_pair
from helpers import FakeClock


def test_command_reaches_the_robot_end(
    fake_clock: FakeClock, pc_factory: MessageFactory
):
    pc, robot = loopback_pair(now=fake_clock)

    sent = pc_factory.command(CommandName.START_STIMULUS, {"trial_index": 4})
    pc.send(sent)

    received = robot.poll()
    assert len(received) == 1
    assert isinstance(received[0].message, Command)
    assert received[0].message == sent
    assert pc.poll() == []  # a transport never echoes to its own sender


def test_event_reaches_the_pc_end(
    fake_clock: FakeClock, pc_factory: MessageFactory, robot_factory: MessageFactory
):
    pc, robot = loopback_pair(now=fake_clock)

    command = pc_factory.command(CommandName.SHOW_INSTRUCTION, {"instruction_id": "i1"})
    pc.send(command)
    incoming = robot.poll()[0].message
    robot.send(
        robot_factory.reply_to(
            incoming, EventName.INSTRUCTION_SHOWN, {"instruction_id": "i1"}
        )
    )

    reply = pc.poll()[0].message
    assert isinstance(reply, Event)
    assert reply.in_reply_to == command.id


def test_full_trial_sequence_preserves_order(
    fake_clock: FakeClock, robot_factory: MessageFactory
):
    pc, robot = loopback_pair(now=fake_clock)

    outgoing = [
        robot_factory.event(EventName.STIMULUS_STARTED, {"trial_index": 0}),
        robot_factory.event(
            EventName.STIMULUS_MILESTONE, {"trial_index": 0, "milestone_name": "a"}
        ),
        robot_factory.event(
            EventName.STIMULUS_MILESTONE, {"trial_index": 0, "milestone_name": "b"}
        ),
        robot_factory.event(
            EventName.STIMULUS_ENDED, {"trial_index": 0, "is_last": False}
        ),
    ]
    for event in outgoing:
        robot.send(event)

    received = pc.poll()

    assert [item.message.name for item in received] == [
        "STIMULUS_STARTED",
        "STIMULUS_MILESTONE",
        "STIMULUS_MILESTONE",
        "STIMULUS_ENDED",
    ]
    stamps = [item.received_at for item in received]
    assert stamps == sorted(stamps)


def test_stamps_come_from_the_injected_clock(
    fake_clock: FakeClock, robot_factory: MessageFactory
):
    pc, robot = loopback_pair(now=fake_clock)
    event = robot_factory.event(EventName.BLANK_SHOWN)
    expected = fake_clock.value

    robot.send(event)

    assert pc.poll()[0].received_at == expected


def test_partial_line_reassembly_on_this_backend(
    fake_clock: FakeClock, robot_factory: MessageFactory
):
    pc, _robot = loopback_pair(now=fake_clock)
    line = robot_factory.event(
        EventName.STIMULUS_ENDED, {"trial_index": 1, "is_last": True}
    ).to_line()

    assert pc.feed_bytes(line[:12]) == 0
    assert pc.poll() == []
    assert pc.feed_bytes(line[12:]) == 1
    assert pc.poll()[0].message.payload["is_last"] is True


def test_malformed_bytes_are_dropped_without_breaking_the_stream(
    fake_clock: FakeClock, robot_factory: MessageFactory
):
    pc, robot = loopback_pair(now=fake_clock)

    pc.feed_bytes(b"garbage not json\n")
    robot.send(robot_factory.event(EventName.BLANK_SHOWN))

    received = pc.poll()
    assert len(received) == 1
    assert received[0].message.name == "BLANK_SHOWN"


def test_unknown_message_survives_the_round_trip(fake_clock: FakeClock):
    pc, _robot = loopback_pair(now=fake_clock)

    pc.feed_bytes(
        b'{"v":1,"id":"u1","kind":"event","name":"NEW_ROBOT_EVENT",'
        b'"sender":"robot","sender_time":5.0,"payload":{"x":1}}\n'
    )

    message = pc.poll()[0].message
    assert isinstance(message, UnknownMessage)
    assert message.name == "NEW_ROBOT_EVENT"


def test_send_without_a_peer_raises(fake_clock: FakeClock, pc_factory: MessageFactory):
    solo = LoopbackTransport("solo", now=fake_clock)

    with pytest.raises(NotConnectedError):
        solo.send(pc_factory.command(CommandName.PING, {"ping_id": "p"}))


def test_send_after_close_raises(fake_clock: FakeClock, pc_factory: MessageFactory):
    pc, _robot = loopback_pair(now=fake_clock)
    pc.close()

    with pytest.raises(TransportClosedError):
        pc.send(pc_factory.command(CommandName.SHOW_BLANK))


def test_close_detaches_both_ends(fake_clock: FakeClock, robot_factory: MessageFactory):
    pc, robot = loopback_pair(now=fake_clock)
    pc.close()

    assert robot.is_connected is False
    with pytest.raises(NotConnectedError):
        robot.send(robot_factory.event(EventName.BLANK_SHOWN))


def test_messages_received_before_close_stay_pollable(
    fake_clock: FakeClock, robot_factory: MessageFactory
):
    pc, robot = loopback_pair(now=fake_clock)
    robot.send(robot_factory.event(EventName.STIMULUS_STARTED, {"trial_index": 0}))

    pc.close()

    assert [item.message.name for item in pc.poll()] == ["STIMULUS_STARTED"]


def test_close_is_idempotent(fake_clock: FakeClock):
    pc, _robot = loopback_pair(now=fake_clock)
    pc.close()
    pc.close()
