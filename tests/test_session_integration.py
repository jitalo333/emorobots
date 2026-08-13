"""A whole session, end to end, over LoopbackTransport against a fake robot.

The event *sequence* is asserted against a golden file, and the golden file
compares names, order and payloads only. It contains no absolute timestamp and
no duration: those are nondeterministic, a golden file that carried them would
be flaky, and a flaky integration test gets disabled — which is worse than
having no integration test at all.

Timing is asserted separately, as invariants rather than as recorded values:
arrival order, non-decreasing stamps, and the marker timestamp matching the
event timestamp. None of those assertions requires two events to have distinct
timestamps, because arrival stamps are non-decreasing and a burst delivered in
one chunk legitimately shares one.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from emorobots.core.event_log import NullMarkerSink
from emorobots.core.markers import MarkerCodec
from emorobots.core.messages import (
    PROTOCOL_VERSION,
    BaseMessage,
    Command,
    CommandName,
    EventName,
    MessageFactory,
)
from emorobots.core.transport.loopback import LoopbackTransport, loopback_pair
from emorobots.experiment.config import load_experiment_config
from emorobots.experiment.protocol_def import ExperimentState, Signal
from emorobots.experiment.runner import HeadlessRunner
from helpers import FakeClock, ManualClock

GOLDEN = Path(__file__).parent / "golden" / "session_three_trials.json"

#: Milestones per trial. Trial 0 emits none at all and trial 1 emits several,
#: because both are ordinary robot behaviour the PC must handle identically:
#: the count is robot-driven, the PC never assumes one, and zero is normal.
MILESTONE_SCRIPT: Mapping[int, tuple[str, ...]] = {
    0: (),
    1: ("gaze_shift", "left_arm_raise", "expression_peak"),
    2: ("head_tilt",),
}


class ScriptedRobot:
    """A deterministic robot: no threads, no timers, no playlist, no randomness.

    Preferred over the real simulator for this test. The simulator's job is to
    be realistically timed and randomly milestoned; this test's job is to pin
    an exact event sequence, and those two goals are in direct opposition.

    It advances one step per :meth:`pump`, so the whole session is driven by
    the runner's own loop and nothing races.
    """

    def __init__(
        self,
        robot_end: LoopbackTransport,
        pc_end: LoopbackTransport,
        now,
        *,
        milestones: Mapping[int, tuple[str, ...]] = MILESTONE_SCRIPT,
        trial_count: int = 3,
        respond_to_abort: bool = True,
    ) -> None:
        counter = itertools.count()
        self._robot = robot_end
        self._pc = pc_end
        self._factory = MessageFactory(
            sender="robot", now=now, new_id=lambda: f"rb-{next(counter):04d}"
        )
        self._milestones = milestones
        self._trial_count = trial_count
        self._respond_to_abort = respond_to_abort

        self._playing: int | None = None
        self._phase = ""
        self.aborted = False
        self.commands: list[str] = []

    # -- driving -------------------------------------------------------------

    def pump(self) -> None:
        """One step: answer a command, or advance the current stimulus."""
        handled = False
        for stamped in self._robot.poll(0.0):
            self._on_message(stamped.message)
            handled = True
        if not handled:
            self._advance()

    def send_late_aborted(self, reason: str = "researcher abort") -> None:
        """Deliver ABORTED after the fact, as a robot that woke up late would."""
        self._send(EventName.ABORTED, {"reason": reason})

    # -- internals -----------------------------------------------------------

    def _on_message(self, message: BaseMessage) -> None:
        if not isinstance(message, Command):
            return
        self.commands.append(message.name)
        name = CommandName(message.name)

        if name is CommandName.HELLO:
            self._send(
                EventName.READY,
                {"protocol_version": PROTOCOL_VERSION, "robot_id": "fake-01"},
                message,
            )
        elif name is CommandName.PING:
            self._send(
                EventName.PONG, {"ping_id": message.payload.get("ping_id")}, message
            )
        elif name is CommandName.SHOW_INSTRUCTION:
            self._send(
                EventName.INSTRUCTION_SHOWN,
                {"instruction_id": message.payload["instruction_id"]},
                message,
            )
        elif name is CommandName.SHOW_BLANK:
            self._send(EventName.BLANK_SHOWN, {}, message)
        elif name is CommandName.START_STIMULUS:
            self._playing = int(message.payload["trial_index"])
            self._phase = "milestones"
            self._send(
                EventName.STIMULUS_STARTED, {"trial_index": self._playing}, message
            )
        elif name is CommandName.ABORT:
            # ABORT discards the remaining schedule rather than pausing it, so
            # no STIMULUS_ENDED can follow an ABORTED.
            self._playing = None
            self._phase = ""
            self.aborted = True
            if self._respond_to_abort:
                self._send(
                    EventName.ABORTED,
                    {"reason": message.payload.get("reason", "")},
                    message,
                )

    def _advance(self) -> None:
        if self._playing is None:
            return
        if self._phase == "milestones":
            self._phase = "end"
            self._send_burst(self._milestones.get(self._playing, ()))
        elif self._phase == "end":
            trial, self._playing, self._phase = self._playing, None, ""
            self._send(
                EventName.STIMULUS_ENDED,
                {"trial_index": trial, "is_last": trial == self._trial_count - 1},
            )

    def _send_burst(self, names: Sequence[str]) -> None:
        """Deliver every milestone of a trial in one chunk, as a real recv would.

        One chunk means one arrival stamp shared by all of them. The PC must
        record N events at one timestamp, not one event and not N timestamps.
        """
        if not names:
            return
        lines = b"".join(
            self._factory.event(
                EventName.STIMULUS_MILESTONE,
                {"trial_index": self._playing, "milestone_name": name},
            ).to_line()
            for name in names
        )
        self._pc.feed_bytes(lines)

    def _send(
        self,
        name: EventName,
        payload: Mapping[str, object],
        reply_to: BaseMessage | None = None,
    ) -> None:
        event = self._factory.event(
            name, payload, in_reply_to=None if reply_to is None else reply_to.id
        )
        self._robot.send(event)


# -- fixtures ----------------------------------------------------------------


def make_config(tmp_path: Path):
    """The shipped config, retargeted at a temporary directory.

    Loading the real ``config/experiment.yaml`` is deliberate: it makes this
    test fail if the file the researcher edits stops being loadable.

    ``local=False`` is equally deliberate. The machine-local overlay is
    untracked, so honouring it here would make the suite behave differently on
    a machine that has one — and the failure would appear on somebody else's
    clone, in a test they did not touch.
    """
    config = load_experiment_config(
        Path(__file__).resolve().parents[1] / "config" / "experiment.yaml",
        local=False,
    )
    return dataclasses.replace(
        config,
        output=dataclasses.replace(config.output, root=tmp_path),
        # Zero, so an idle iteration costs no wall-clock time; the fake clock
        # supplies all the time this session experiences.
        loop_tick_s=0.0,
        post_session_drain_s=0.01,
    )


def build_runner(tmp_path: Path, *, clock=None, **robot_kwargs):
    clock = clock if clock is not None else FakeClock(start=1000.0, step=0.001)
    pc, robot_end = loopback_pair(now=clock)
    robot = ScriptedRobot(robot_end, pc, clock, **robot_kwargs)
    sink = NullMarkerSink()
    config = make_config(tmp_path)
    runner = HeadlessRunner(
        config,
        pc,
        now=clock,
        session_id="test-session",
        session_dir=config.output.session_dir("test-session"),
        marker_sink=sink,
        clock_source="test.FakeClock",
    )
    return runner, robot, sink, clock


def read_events(runner: HeadlessRunner) -> list[dict]:
    text = runner.events.jsonl_path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line]


def summarise(events: Sequence[Mapping[str, object]]) -> list[dict]:
    """Names, order and payloads. Never timestamps, never durations."""
    return [
        {
            "name": event["name"],
            "kind": event["kind"],
            "source": event["source"],
            "state": event["state"],
            "payload": event["payload"],
        }
        for event in events
    ]


@pytest.fixture
def session(tmp_path):
    runner, robot, sink, clock = build_runner(tmp_path)
    final_state = runner.run(on_tick=robot.pump, max_iterations=2000)
    return runner, robot, sink, clock, final_state


# -- the golden sequence -----------------------------------------------------


def test_the_full_session_matches_the_golden_sequence(session):
    runner, _robot, _sink, _clock, final_state = session

    assert final_state == ExperimentState.DONE.value
    actual = summarise(read_events(runner))
    expected = json.loads(GOLDEN.read_text(encoding="utf-8"))

    assert actual == expected


def test_the_session_played_three_trials_including_an_empty_one(session):
    runner, robot, _sink, _clock, _state = session
    events = read_events(runner)

    milestones = [event for event in events if event["name"] == "STIMULUS_MILESTONE"]
    per_trial: dict[int, int] = {}
    for event in milestones:
        index = event["payload"]["trial_index"]
        per_trial[index] = per_trial.get(index, 0) + 1

    assert robot.commands.count("START_STIMULUS") == 3
    assert per_trial == {1: 3, 2: 1}  # trial 0 emitted none at all
    assert sum(1 for event in events if event["name"] == "STIMULUS_ENDED") == 3


def test_milestone_names_are_logged_verbatim(session):
    runner, _robot, _sink, _clock, _state = session
    events = read_events(runner)

    names = [
        event["payload"]["milestone_name"]
        for event in events
        if event["name"] == "STIMULUS_MILESTONE"
    ]
    assert names == list(MILESTONE_SCRIPT[1]) + list(MILESTONE_SCRIPT[2])


def test_no_milestone_ever_changed_the_state(session):
    runner, _robot, _sink, _clock, _state = session
    events = read_events(runner)

    assert all(
        event["state"] == ExperimentState.STIMULUS_RUNNING.value
        for event in events
        if event["name"] == "STIMULUS_MILESTONE"
    )
    changes_after_milestone = [
        events[index + 1]["name"]
        for index, event in enumerate(events[:-1])
        if event["name"] == "STIMULUS_MILESTONE"
        and events[index + 1]["name"] == "STATE_CHANGED"
        and events[index + 1]["payload"]["trigger"] == "STIMULUS_MILESTONE"
    ]
    assert changes_after_milestone == []


def test_nothing_went_unhandled(session):
    runner, _robot, _sink, _clock, _state = session

    unhandled = [
        event for event in read_events(runner) if event["name"] == "UNHANDLED_ARRIVAL"
    ]
    assert unhandled == []


# -- timing, as invariants rather than as recorded values --------------------


def test_arrival_stamps_are_non_decreasing(session):
    """Non-decreasing, not increasing. Equal stamps are ordinary traffic."""
    runner, _robot, _sink, _clock, _state = session
    events = read_events(runner)

    inversions = [
        (events[index]["name"], events[index + 1]["name"])
        for index in range(len(events) - 1)
        if events[index]["at"] > events[index + 1]["at"]
    ]
    assert inversions == []


def test_seq_numbers_the_events_in_arrival_order_with_no_gaps(session):
    runner, _robot, _sink, _clock, _state = session
    events = read_events(runner)

    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))


def test_a_burst_of_milestones_shares_one_stamp_and_stays_three_events(session):
    runner, _robot, _sink, _clock, _state = session
    trial_one = [
        event
        for event in read_events(runner)
        if event["name"] == "STIMULUS_MILESTONE"
        and event["payload"]["trial_index"] == 1
    ]

    assert len(trial_one) == 3
    assert len({event["at"] for event in trial_one}) == 1
    assert [event["seq"] for event in trial_one] == sorted(
        event["seq"] for event in trial_one
    )


def test_every_marker_carries_its_event_timestamp_and_nothing_is_lost(session):
    runner, _robot, sink, _clock, _state = session
    events = read_events(runner)
    codec = MarkerCodec()

    assert len(sink.emitted) == len(events) == runner.events.count
    for event, (text, timestamp) in zip(events, sink.emitted, strict=True):
        assert timestamp == event["at"]
        assert codec.decode(text).name == event["name"]


def test_no_marker_was_stamped_at_dequeue_time(session):
    """Every marker time must be a value the session actually observed."""
    _runner, _robot, sink, clock, _state = session

    assert all(timestamp < clock.value for _, timestamp in sink.emitted)


# -- the other outputs -------------------------------------------------------


def test_the_csv_mirrors_the_jsonl_row_for_row(session):
    import csv

    runner, _robot, _sink, _clock, _state = session
    with runner.events.csv_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))

    events = read_events(runner)
    assert [row["name"] for row in rows] == [event["name"] for event in events]
    assert [int(row["seq"]) for row in rows] == [event["seq"] for event in events]


def test_metadata_records_the_clock_source_and_the_final_state(session, tmp_path):
    runner, _robot, _sink, _clock, _state = session
    metadata = json.loads(
        (runner.session_dir / "session_metadata.json").read_text(encoding="utf-8")
    )

    assert metadata["clock_source"] == "test.FakeClock"
    assert metadata["final_state"] == ExperimentState.DONE.value
    assert metadata["event_count"] == runner.events.count
    assert metadata["protocol_version"] == PROTOCOL_VERSION
    # Explicitly null rather than absent: not measured is not the same as lost.
    assert metadata["lsl_streams"] is None
    assert metadata["measured_rtt_s"] is None


# -- soft timeouts, end to end -----------------------------------------------


def test_a_wait_warning_fires_without_changing_the_state(tmp_path):
    """A robot that goes quiet costs a warning and nothing else.

    The state does not change, the session does not end, no command is sent in
    response, and the runner keeps waiting. With only advance and abort
    available there is nothing else it could correctly do — and a truncated
    recording is the one outcome worth avoiding at any cost.
    """
    clock = ManualClock(start=5000.0)
    runner, robot, sink, _clock = build_runner(tmp_path, clock=clock)
    runner.handshake(on_tick=robot.pump)
    runner.step()  # READY, then the operator presses advance
    runner.step()  # ADVANCE dispatched: SHOW_INSTRUCTION goes out

    assert runner.machine.state == ExperimentState.AWAITING_INSTRUCTION_ACK.value
    state_before = runner.machine.state
    entries_before = runner.machine.entry_count
    commands_before = list(robot.commands)

    # The robot never answers. Time passes well beyond the threshold.
    threshold = runner.config.warn_after_s[state_before]
    clock.advance(threshold * 3)
    for _ in range(10):
        runner.step()
    runner.close()

    warnings = [
        event
        for event in read_events(runner)
        if event["name"] == "STATE_WAIT_WARNING"
    ]
    assert len(warnings) == 1
    assert warnings[0]["payload"]["state"] == state_before
    assert warnings[0]["payload"]["warn_after_s"] == threshold
    assert warnings[0]["payload"]["elapsed_s"] >= threshold

    assert runner.machine.state == state_before
    assert runner.machine.entry_count == entries_before
    assert robot.commands == commands_before  # nothing was sent in response
    assert not runner.recorder.stopped  # the recording would still be running

    codec = MarkerCodec()
    assert "STATE_WAIT_WARNING" in [codec.decode(text).name for text, _ in sink.emitted]


def test_the_warning_is_stamped_at_the_moment_it_was_noticed(tmp_path):
    """Not at the arrival that entered the state, and not at file-write time."""
    clock = ManualClock(start=7000.0)
    runner, robot, _sink, _clock = build_runner(tmp_path, clock=clock)
    runner.handshake(on_tick=robot.pump)
    runner.step()
    runner.step()
    entered_at = runner.machine.entered_at

    noticed_at = clock.advance(60.0)
    runner.step()
    runner.close()

    (warning,) = [
        event
        for event in read_events(runner)
        if event["name"] == "STATE_WAIT_WARNING"
    ]
    assert warning["at"] == noticed_at
    assert warning["at"] > entered_at


# -- the abort path ----------------------------------------------------------


def test_abort_reaches_done_with_the_robot_silent(tmp_path):
    """Consequence 4: the abort path must not depend on the robot's reply."""
    runner, robot, _sink, clock = build_runner(tmp_path, respond_to_abort=False)
    runner.handshake(on_tick=robot.pump)
    runner.step()

    runner.bus.publish_signal(
        Signal.ABORT.value,
        at=clock(),
        source="researcher",
        payload={"reason": "test abort"},
    )
    for _ in range(5):
        robot.pump()
        runner.step()
    runner.close()

    names = [event["name"] for event in read_events(runner)]
    assert runner.machine.state == ExperimentState.DONE.value
    assert "SESSION_ABORTED" in names
    assert "ABORTED" not in names  # the robot never confirmed, and it did not matter
    assert runner.recorder.stopped
    assert runner.events.is_closed


def test_abort_does_not_wait_for_aborted_even_when_it_arrives(tmp_path):
    runner, robot, _sink, clock = build_runner(tmp_path)
    runner.handshake(on_tick=robot.pump)
    runner.step()

    runner.bus.publish_signal(
        Signal.ABORT.value, at=clock(), source="researcher", payload={"reason": "x"}
    )
    runner.step()  # dispatches ABORT; ABORTING's entry action stops the recorder

    assert runner.recorder.stopped
    aborted_seen = any(
        event["name"] == "ABORTED" for event in read_events(runner)
    )
    assert not aborted_seen  # teardown began before the robot had said anything

    for _ in range(5):
        robot.pump()
        runner.step()
    runner.close()

    assert runner.machine.state == ExperimentState.DONE.value


def test_an_aborted_arriving_after_done_is_a_delayed_confirmation(tmp_path):
    runner, robot, _sink, clock = build_runner(tmp_path, respond_to_abort=False)
    runner.handshake(on_tick=robot.pump)
    runner.step()
    runner.bus.publish_signal(
        Signal.ABORT.value, at=clock(), source="researcher", payload={"reason": "x"}
    )
    for _ in range(4):
        runner.step()
    assert runner.machine.state == ExperimentState.DONE.value

    robot.send_late_aborted()
    runner.step()
    runner.close()

    events = read_events(runner)
    delayed = [
        event for event in events if event["name"] == "ABORTED_DELAYED_CONFIRMATION"
    ]
    assert len(delayed) == 1
    assert delayed[0]["state"] == ExperimentState.DONE.value
    assert events.index(delayed[0]) > next(
        index for index, event in enumerate(events) if event["name"] == "SESSION_DONE"
    )
