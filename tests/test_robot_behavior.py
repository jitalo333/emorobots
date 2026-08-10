"""The robot state machine, driven directly with explicit clock readings.

Because behaviour.py holds no socket and no timer, "abort 2.5 seconds into a
6 second stimulus" is an ordinary function call with an assertion on the
result, rather than a race against wall-clock time.
"""

from __future__ import annotations

import pytest

from emorobots.core.messages import (
    PROTOCOL_VERSION,
    CommandName,
    EventName,
    MessageFactory,
    decode,
)
from emorobots.robot.behavior import ErrorCode, RobotBehavior, RobotState
from emorobots.robot.playlist import Milestone, Playlist, TrialPlan


def _playlist(*, instruction_delay_s: float = 0.5) -> Playlist:
    return Playlist(
        robot_id="sim-test",
        instruction_delay_s=instruction_delay_s,
        seed=1,
        trials=(
            TrialPlan(
                index=0,
                stimulus_id="joy_01",
                duration_s=6.0,
                milestones=(
                    Milestone(offset_s=1.0, name="gaze_shift"),
                    Milestone(offset_s=3.0, name="left_arm_raise"),
                ),
            ),
            TrialPlan(
                index=1,
                stimulus_id="sadness_01",
                duration_s=5.0,
                milestones=(),
            ),
        ),
    )


@pytest.fixture
def behavior() -> RobotBehavior:
    return RobotBehavior(_playlist())


@pytest.fixture
def pc() -> MessageFactory:
    counter = iter(range(10_000))
    return MessageFactory(
        sender="pc", now=lambda: 0.0, new_id=lambda: f"c{next(counter):03d}"
    )


def _names(events) -> list[str]:
    return [event.name.value for event in events]


# -- handshake ---------------------------------------------------------------


def test_hello_is_answered_with_ready(behavior: RobotBehavior, pc: MessageFactory):
    command = pc.command(CommandName.HELLO, {"protocol_version": PROTOCOL_VERSION})

    events = behavior.on_message(command, now=10.0)

    assert _names(events) == ["READY"]
    assert events[0].payload["protocol_version"] == PROTOCOL_VERSION
    assert events[0].payload["robot_id"] == "sim-test"
    assert events[0].in_reply_to == command.id
    assert events[0].due_at == 10.0


def test_hello_with_a_foreign_version_still_gets_ready(
    behavior: RobotBehavior, pc: MessageFactory, caplog
):
    """The robot answers; the PC's handshake check is what fails the session.

    Refusing to reply would leave the runner waiting on a timeout with nothing
    to report, instead of a clear version-mismatch message.
    """
    command = pc.command(CommandName.HELLO, {"protocol_version": 7})

    with caplog.at_level("WARNING", logger="emorobots.robot.behavior"):
        events = behavior.on_message(command, now=1.0)

    assert _names(events) == ["READY"]
    assert events[0].payload["protocol_version"] == PROTOCOL_VERSION
    assert any("announced protocol_version" in r.message for r in caplog.records)


def test_ping_is_answered_with_pong(behavior: RobotBehavior, pc: MessageFactory):
    events = behavior.on_message(pc.command(CommandName.PING, {"ping_id": "p9"}), 2.0)

    assert _names(events) == ["PONG"]
    assert events[0].payload["ping_id"] == "p9"


# -- instruction and blank ---------------------------------------------------


def test_instruction_is_delayed_by_the_configured_amount(
    behavior: RobotBehavior, pc: MessageFactory
):
    command = pc.command(CommandName.SHOW_INSTRUCTION, {"instruction_id": "intro"})

    events = behavior.on_message(command, now=100.0)

    assert _names(events) == ["INSTRUCTION_SHOWN"]
    assert events[0].due_at == pytest.approx(100.5)
    assert events[0].payload["instruction_id"] == "intro"


def test_instruction_without_an_id_is_an_error(
    behavior: RobotBehavior, pc: MessageFactory
):
    events = behavior.on_message(pc.command(CommandName.SHOW_INSTRUCTION, {}), 1.0)

    assert _names(events) == ["ERROR"]
    assert events[0].payload["code"] == ErrorCode.BAD_PAYLOAD.value


def test_blank_is_immediate(behavior: RobotBehavior, pc: MessageFactory):
    events = behavior.on_message(pc.command(CommandName.SHOW_BLANK), 5.0)

    assert _names(events) == ["BLANK_SHOWN"]
    assert events[0].due_at == 5.0


# -- playback ----------------------------------------------------------------


def test_start_stimulus_enters_playing(behavior: RobotBehavior, pc: MessageFactory):
    command = pc.command(CommandName.START_STIMULUS, {"trial_index": 0})

    events = behavior.on_message(command, now=0.0)

    assert _names(events) == ["STIMULUS_STARTED"]
    assert events[0].payload["trial_index"] == 0
    assert behavior.state is RobotState.PLAYING


def test_milestones_fire_at_their_offsets(behavior: RobotBehavior, pc: MessageFactory):
    behavior.on_message(pc.command(CommandName.START_STIMULUS, {"trial_index": 0}), 0.0)

    assert behavior.tick(0.5) == []
    first = behavior.tick(1.2)
    assert _names(first) == ["STIMULUS_MILESTONE"]
    assert first[0].payload["milestone_name"] == "gaze_shift"

    assert behavior.tick(2.0) == []
    second = behavior.tick(3.1)
    assert _names(second) == ["STIMULUS_MILESTONE"]
    assert second[0].payload["milestone_name"] == "left_arm_raise"


def test_a_late_tick_catches_up_rather_than_skipping(
    behavior: RobotBehavior, pc: MessageFactory
):
    """A stalled loop must not silently swallow milestones it slept through."""
    behavior.on_message(pc.command(CommandName.START_STIMULUS, {"trial_index": 0}), 0.0)

    events = behavior.tick(4.0)  # both offsets elapsed while we were away

    assert _names(events) == ["STIMULUS_MILESTONE", "STIMULUS_MILESTONE"]
    assert [event.payload["milestone_name"] for event in events] == [
        "gaze_shift",
        "left_arm_raise",
    ]


def test_stimulus_ends_and_returns_to_listening(
    behavior: RobotBehavior, pc: MessageFactory
):
    behavior.on_message(pc.command(CommandName.START_STIMULUS, {"trial_index": 0}), 0.0)
    behavior.tick(5.0)

    events = behavior.tick(6.0)

    assert _names(events)[-1] == "STIMULUS_ENDED"
    assert events[-1].payload == {"trial_index": 0, "is_last": False}
    assert behavior.state is RobotState.LISTENING


def test_is_last_is_true_on_the_final_trial(
    behavior: RobotBehavior, pc: MessageFactory
):
    behavior.on_message(pc.command(CommandName.START_STIMULUS, {"trial_index": 1}), 0.0)

    events = behavior.tick(5.0)

    assert events[-1].payload["is_last"] is True


def test_a_trial_with_no_milestones_emits_none(
    behavior: RobotBehavior, pc: MessageFactory
):
    behavior.on_message(pc.command(CommandName.START_STIMULUS, {"trial_index": 1}), 0.0)

    assert behavior.tick(1.0) == []
    assert behavior.tick(4.9) == []
    assert _names(behavior.tick(5.0)) == ["STIMULUS_ENDED"]


def test_tick_does_nothing_while_listening(behavior: RobotBehavior):
    assert behavior.tick(1000.0) == []


def test_unknown_trial_index_is_an_error(behavior: RobotBehavior, pc: MessageFactory):
    events = behavior.on_message(
        pc.command(CommandName.START_STIMULUS, {"trial_index": 9}), 0.0
    )

    assert _names(events) == ["ERROR"]
    assert events[0].payload["code"] == ErrorCode.UNKNOWN_TRIAL.value
    assert behavior.state is RobotState.LISTENING


def test_non_integer_trial_index_is_an_error(
    behavior: RobotBehavior, pc: MessageFactory
):
    events = behavior.on_message(
        pc.command(CommandName.START_STIMULUS, {"trial_index": "0"}), 0.0
    )

    assert events[0].payload["code"] == ErrorCode.BAD_PAYLOAD.value


def test_commands_invalid_while_playing_are_rejected_without_disturbing_playback(
    behavior: RobotBehavior, pc: MessageFactory
):
    behavior.on_message(pc.command(CommandName.START_STIMULUS, {"trial_index": 0}), 0.0)

    for command in (
        pc.command(CommandName.START_STIMULUS, {"trial_index": 1}),
        pc.command(CommandName.SHOW_BLANK),
        pc.command(CommandName.SHOW_INSTRUCTION, {"instruction_id": "x"}),
    ):
        events = behavior.on_message(command, 1.0)
        assert _names(events) == ["ERROR"]
        assert events[0].payload["code"] == ErrorCode.INVALID_STATE.value

    assert behavior.state is RobotState.PLAYING
    assert behavior.current_trial is not None
    assert behavior.current_trial.index == 0


# -- abort -------------------------------------------------------------------


def test_abort_mid_stimulus_stops_playback_immediately(
    behavior: RobotBehavior, pc: MessageFactory
):
    behavior.on_message(pc.command(CommandName.START_STIMULUS, {"trial_index": 0}), 0.0)
    behavior.tick(1.5)  # first milestone has fired

    events = behavior.on_message(
        pc.command(CommandName.ABORT, {"reason": "researcher"}), 2.5
    )

    assert _names(events) == ["ABORTED"]
    assert events[0].payload["reason"] == "researcher"
    assert behavior.state is RobotState.LISTENING


def test_no_milestone_or_end_arrives_after_an_abort(
    behavior: RobotBehavior, pc: MessageFactory
):
    """The remaining schedule must be discarded, not merely paused.

    A STIMULUS_ENDED arriving after ABORTED would tell the PC a trial completed
    that the researcher actually stopped.
    """
    behavior.on_message(pc.command(CommandName.START_STIMULUS, {"trial_index": 0}), 0.0)
    behavior.on_message(pc.command(CommandName.ABORT, {"reason": "stop"}), 2.5)

    assert behavior.tick(3.5) == []
    assert behavior.tick(6.0) == []
    assert behavior.tick(60.0) == []


def test_abort_while_listening_is_still_acknowledged(
    behavior: RobotBehavior, pc: MessageFactory
):
    events = behavior.on_message(
        pc.command(CommandName.ABORT, {"reason": "why not"}), 1.0
    )

    assert _names(events) == ["ABORTED"]
    assert behavior.state is RobotState.LISTENING


def test_the_robot_can_play_again_after_an_abort(
    behavior: RobotBehavior, pc: MessageFactory
):
    behavior.on_message(pc.command(CommandName.START_STIMULUS, {"trial_index": 0}), 0.0)
    behavior.on_message(pc.command(CommandName.ABORT, {"reason": "stop"}), 2.5)

    events = behavior.on_message(
        pc.command(CommandName.START_STIMULUS, {"trial_index": 1}), 3.0
    )

    assert _names(events) == ["STIMULUS_STARTED"]
    assert behavior.state is RobotState.PLAYING


# -- forward compatibility ---------------------------------------------------


def test_an_unknown_command_gets_an_error_and_does_not_raise(
    behavior: RobotBehavior,
):
    unknown = decode(
        '{"v":1,"id":"z1","kind":"command","name":"DANCE","sender":"pc",'
        '"sender_time":1.0,"payload":{}}'
    )

    events = behavior.on_message(unknown, 1.0)

    assert _names(events) == ["ERROR"]
    assert events[0].payload["code"] == ErrorCode.UNKNOWN_COMMAND.value
    assert events[0].in_reply_to == "z1"


def test_an_inbound_event_is_rejected_as_the_wrong_kind(behavior: RobotBehavior):
    robot = MessageFactory(sender="pc", now=lambda: 0.0, new_id=lambda: "e1")

    events = behavior.on_message(robot.event(EventName.BLANK_SHOWN), 1.0)

    assert _names(events) == ["ERROR"]
    assert events[0].payload["code"] == ErrorCode.UNEXPECTED_KIND.value
