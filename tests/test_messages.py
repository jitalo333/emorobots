"""Envelope encoding, decoding, forward compatibility and the handshake check."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError

import pytest

from emorobots.core.messages import (
    PROTOCOL_VERSION,
    Command,
    CommandName,
    Event,
    EventName,
    MessageDecodeError,
    MessageFactory,
    ProtocolVersionError,
    UnknownMessage,
    decode,
    verify_protocol_version,
)


def test_command_round_trips(pc_factory: MessageFactory):
    sent = pc_factory.command(CommandName.START_STIMULUS, {"trial_index": 3})

    received = decode(sent.to_json())

    assert isinstance(received, Command)
    assert received == sent
    assert received.name == "START_STIMULUS"
    assert received.payload["trial_index"] == 3
    assert received.kind == "command"
    assert received.v == PROTOCOL_VERSION


def test_event_round_trips_with_in_reply_to(
    pc_factory: MessageFactory, robot_factory: MessageFactory
):
    command = pc_factory.command(CommandName.SHOW_INSTRUCTION, {"instruction_id": "a"})
    reply = robot_factory.reply_to(
        command, EventName.INSTRUCTION_SHOWN, {"instruction_id": "a"}
    )

    received = decode(reply.to_line())

    assert isinstance(received, Event)
    assert received.in_reply_to == command.id
    assert received == reply


def test_wire_format_matches_the_documented_envelope(pc_factory: MessageFactory):
    line = pc_factory.command(CommandName.PING, {"ping_id": "p1"}).to_line()

    assert line.endswith(b"\n")
    assert b"\n" not in line[:-1]

    parsed = json.loads(line)
    assert list(parsed) == [
        "v",
        "id",
        "kind",
        "name",
        "sender",
        "sender_time",
        "in_reply_to",
        "payload",
    ]
    assert parsed["sender"] == "pc"
    assert parsed["in_reply_to"] is None


def test_payload_is_read_only(pc_factory: MessageFactory):
    command = pc_factory.command(CommandName.START_STIMULUS, {"trial_index": 0})

    with pytest.raises(TypeError):
        command.payload["trial_index"] = 99  # type: ignore[index]


def test_message_is_frozen(pc_factory: MessageFactory):
    command = pc_factory.command(CommandName.SHOW_BLANK)

    with pytest.raises(FrozenInstanceError):
        command.name = "SOMETHING_ELSE"  # type: ignore[misc]


def test_factory_uses_the_injected_clock(pc_factory: MessageFactory):
    first = pc_factory.command(CommandName.HELLO, {"protocol_version": 1})
    second = pc_factory.command(CommandName.SHOW_BLANK)

    assert first.sender_time == 1000.0
    assert second.sender_time == 1000.25
    assert first.id != second.id


# -- forward compatibility ---------------------------------------------------


def test_unknown_event_name_does_not_raise(caplog):
    line = json.dumps(
        {
            "v": 1,
            "id": "x1",
            "kind": "event",
            "name": "SUBJECT_BLINKED",
            "sender": "robot",
            "sender_time": 12.0,
            "in_reply_to": None,
            "payload": {"eye": "left"},
        }
    )

    with caplog.at_level("WARNING", logger="emorobots.core.messages"):
        received = decode(line)

    assert isinstance(received, UnknownMessage)
    assert received.name == "SUBJECT_BLINKED"
    assert received.kind == "event"
    assert received.payload["eye"] == "left"
    assert "unknown event name" in received.reason
    assert caplog.records


def test_unknown_kind_does_not_raise():
    line = json.dumps(
        {
            "v": 1,
            "id": "x2",
            "kind": "telemetry",
            "name": "JOINT_ANGLES",
            "sender": "robot",
            "sender_time": 12.0,
            "payload": {},
        }
    )

    received = decode(line)

    assert isinstance(received, UnknownMessage)
    assert received.kind == "telemetry"
    assert "unknown kind" in received.reason


def test_unknown_envelope_version_does_not_raise():
    line = json.dumps(
        {
            "v": 99,
            "id": "x3",
            "kind": "event",
            "name": "READY",
            "sender": "robot",
            "sender_time": 12.0,
            "payload": {"protocol_version": 99, "robot_id": "r2"},
        }
    )

    received = decode(line)

    assert isinstance(received, UnknownMessage)
    assert received.v == 99
    assert "unsupported envelope version 99" in received.reason


def test_unknown_message_re_encodes_verbatim():
    original = {
        "v": 1,
        "id": "x4",
        "kind": "event",
        "name": "FUTURE_EVENT",
        "sender": "robot",
        "sender_time": 12.5,
        "in_reply_to": "c9",
        "payload": {"a": [1, 2, 3]},
    }

    received = decode(json.dumps(original))

    assert json.loads(received.to_json()) == original


# -- malformed input ---------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "",
        "   ",
        "not json at all",
        "{",
        '{"v": 1, "id": "a"}',  # missing required fields
        "[1, 2, 3]",  # not an object
        '"a string"',
        json.dumps(
            {
                "v": "one",
                "id": "a",
                "kind": "event",
                "name": "READY",
                "sender": "r",
                "sender_time": 1.0,
            }
        ),
        json.dumps(
            {
                "v": 1,
                "id": 7,
                "kind": "event",
                "name": "READY",
                "sender": "r",
                "sender_time": 1.0,
            }
        ),
        json.dumps(
            {
                "v": 1,
                "id": "a",
                "kind": "event",
                "name": "READY",
                "sender": "r",
                "sender_time": "soon",
            }
        ),
        json.dumps(
            {
                "v": 1,
                "id": "a",
                "kind": "event",
                "name": "READY",
                "sender": "r",
                "sender_time": 1.0,
                "payload": [1],
            }
        ),
        json.dumps(
            {
                "v": 1,
                "id": "a",
                "kind": "event",
                "name": "READY",
                "sender": "r",
                "sender_time": 1.0,
                "in_reply_to": 5,
            }
        ),
    ],
)
def test_malformed_lines_raise_decode_error(line: str):
    with pytest.raises(MessageDecodeError):
        decode(line)


def test_booleans_are_not_accepted_as_numbers():
    line = json.dumps(
        {
            "v": True,
            "id": "a",
            "kind": "event",
            "name": "READY",
            "sender": "r",
            "sender_time": 1.0,
        }
    )

    with pytest.raises(MessageDecodeError):
        decode(line)


def test_missing_payload_defaults_to_empty():
    line = json.dumps(
        {
            "v": 1,
            "id": "a",
            "kind": "event",
            "name": "BLANK_SHOWN",
            "sender": "robot",
            "sender_time": 1.0,
        }
    )

    received = decode(line)

    assert isinstance(received, Event)
    assert dict(received.payload) == {}


def test_integer_sender_time_is_widened_to_float():
    line = json.dumps(
        {
            "v": 1,
            "id": "a",
            "kind": "event",
            "name": "BLANK_SHOWN",
            "sender": "robot",
            "sender_time": 12,
        }
    )

    received = decode(line)

    assert isinstance(received.sender_time, float)


def test_non_ascii_payload_survives_the_round_trip(robot_factory: MessageFactory):
    event = robot_factory.event(
        EventName.STIMULUS_MILESTONE,
        {"trial_index": 0, "milestone_name": "gesto_alegría_ñ"},
    )

    received = decode(event.to_line())

    assert received.payload["milestone_name"] == "gesto_alegría_ñ"


# -- handshake ---------------------------------------------------------------


def test_handshake_accepts_a_matching_version(robot_factory: MessageFactory):
    ready = robot_factory.event(
        EventName.READY, {"protocol_version": PROTOCOL_VERSION, "robot_id": "sim"}
    )

    assert verify_protocol_version(ready) == PROTOCOL_VERSION


def test_handshake_rejects_a_mismatched_version(robot_factory: MessageFactory):
    ready = robot_factory.event(
        EventName.READY, {"protocol_version": 2, "robot_id": "sim"}
    )

    with pytest.raises(ProtocolVersionError) as error:
        verify_protocol_version(ready)

    message = str(error.value)
    assert "v1" in message
    assert "v2" in message
    assert "Refusing to start" in message


def test_handshake_rejects_a_missing_version(robot_factory: MessageFactory):
    ready = robot_factory.event(EventName.READY, {"robot_id": "sim"})

    with pytest.raises(ProtocolVersionError, match="no 'protocol_version'"):
        verify_protocol_version(ready)


def test_handshake_rejects_a_non_integer_version(robot_factory: MessageFactory):
    ready = robot_factory.event(EventName.READY, {"protocol_version": "1"})

    with pytest.raises(ProtocolVersionError, match="non-integer"):
        verify_protocol_version(ready)


def test_every_documented_name_decodes_to_its_own_type(
    pc_factory: MessageFactory, robot_factory: MessageFactory
):
    for name in CommandName:
        assert isinstance(decode(pc_factory.command(name).to_json()), Command)
    for name in EventName:
        assert isinstance(decode(robot_factory.event(name).to_json()), Event)


def test_command_and_event_with_the_same_name_are_distinct_types(
    pc_factory: MessageFactory,
):
    command = pc_factory.command(CommandName.ABORT, {"reason": "researcher"})
    as_event = json.loads(command.to_json())
    as_event["kind"] = "event"
    as_event["name"] = "ABORTED"

    received = decode(json.dumps(as_event))

    assert isinstance(received, Event)
    assert not isinstance(received, Command)
