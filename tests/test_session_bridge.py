"""What the GUI displays, asserted without the GUI.

The status panel renders a :class:`StatusSnapshot` and decides nothing, so
every number on it is decided here — the stall alarm, the age of the last robot
event, the reply latency, the recording indicator. That is the whole point of
the split: if a number is wrong on the screen, it is wrong in a module a test
can reach.

The observing bus and the observed transport are also here, because they are
the two seams that let the window watch a session without the runner knowing.
A tee that reordered or swallowed an arrival would corrupt the display of a
session whose files were perfectly fine, which is a confusing failure to debug.
"""

from __future__ import annotations

import pytest

from emorobots.core.event_bus import Arrival, ArrivalKind
from emorobots.core.messages import CommandName, EventName, MessageFactory
from emorobots.core.transport.base import Stamped
from emorobots.ui.metrics import IntervalMeter
from emorobots.ui.session_bridge import (
    ObservedTransport,
    ObservingEventBus,
    ReplyLatencyTracker,
    SessionMonitor,
    format_payload,
)


class FakeTransport:
    """A transport that records what it was asked to send."""

    def __init__(self) -> None:
        self.sent: list[object] = []
        self.closed = False
        self.inbox: list[Stamped] = []

    def send(self, message):
        self.sent.append(message)

    def poll(self, timeout: float = 0.0) -> list[Stamped]:
        items, self.inbox = self.inbox, []
        return items

    def close(self) -> None:
        self.closed = True


def signal(name: str, *, at: float, source: str = "robot") -> Arrival:
    return Arrival(name=name, kind=ArrivalKind.SIGNAL, source=source, received_at=at)


def drain_summary() -> object:
    meter = IntervalMeter("drain", 0.005)
    meter.tick(0.0)
    meter.tick(0.005)
    return meter.summary()


# -- the observing bus --------------------------------------------------------


def test_the_tee_sees_everything_and_changes_nothing():
    bus = ObservingEventBus()

    bus.publish_signal("ADVANCE", at=1.0, source="researcher")
    bus.publish_signal("SUBJECT_KEY", at=2.0, source="subject")

    assert [item.name for item in bus.take_observed()] == ["ADVANCE", "SUBJECT_KEY"]
    # And the FSM still gets both, in order, untouched.
    assert [arrival.name for arrival in bus.drain()] == ["ADVANCE", "SUBJECT_KEY"]


def test_observing_preserves_arrival_order_and_never_sorts():
    """Equal stamps are ordinary traffic and must keep their arrival order."""
    bus = ObservingEventBus()

    bus.publish_signal("FIRST", at=5.0, source="robot")
    bus.publish_signal("SECOND", at=5.0, source="robot")

    assert [item.name for item in bus.take_observed()] == ["FIRST", "SECOND"]


def test_taking_the_observed_copy_twice_does_not_repeat_it():
    bus = ObservingEventBus()
    bus.publish_signal("ADVANCE", at=1.0, source="researcher")

    assert len(bus.take_observed()) == 1
    assert bus.take_observed() == []


def test_an_arrival_the_bus_refused_is_marked_rather_than_hidden():
    bus = ObservingEventBus(maxsize=1)

    bus.publish_signal("KEPT", at=1.0, source="robot")
    bus.publish_signal("LOST", at=2.0, source="robot")

    kept, lost = bus.take_observed()
    assert kept.delivered is True
    assert lost.delivered is False
    assert bus.dropped_count == 1


def test_the_observed_copy_is_bounded_and_says_when_it_overflowed():
    bus = ObservingEventBus(observe=2)

    for index in range(5):
        bus.publish_signal(f"E{index}", at=float(index), source="robot")

    assert bus.overflowed == 3
    assert [item.name for item in bus.take_observed()] == ["E3", "E4"]


# -- reply latency ------------------------------------------------------------


def test_a_reply_is_matched_against_the_command_that_caused_it():
    """Both readings are on this machine's clock, so the difference is real."""
    tracker = ReplyLatencyTracker()
    factory = MessageFactory(sender="pc", now=lambda: 100.0, new_id=lambda: "cmd-1")
    command = factory.command(CommandName.SHOW_INSTRUCTION, {"instruction_id": "x"})
    tracker.note_command(command)

    robot = MessageFactory(sender="robot", now=lambda: 0.0, new_id=lambda: "evt-1")
    reply = robot.reply_to(
        command, EventName.INSTRUCTION_SHOWN, {"instruction_id": "x"}
    )

    elapsed = tracker.note_reply(
        Arrival.from_message(Stamped(reply, received_at=100.25))
    )

    assert elapsed == pytest.approx(0.25)
    assert tracker.last_command == CommandName.SHOW_INSTRUCTION.value


def test_an_unsolicited_event_has_no_latency_and_is_not_an_error():
    tracker = ReplyLatencyTracker()

    assert tracker.note_reply(signal("STIMULUS_MILESTONE", at=5.0)) is None
    assert tracker.unmatched_replies == 0


def test_a_reply_to_a_command_we_never_saw_is_counted_not_guessed_at():
    """HELLO goes out before the GUI wraps the transport; its READY lands here."""
    tracker = ReplyLatencyTracker()
    robot = MessageFactory(sender="robot", now=lambda: 0.0, new_id=lambda: "evt-1")
    reply = robot.event(EventName.READY, in_reply_to="a-command-from-before")

    assert tracker.note_reply(Arrival.from_message(Stamped(reply, 10.0))) is None
    assert tracker.unmatched_replies == 1
    assert tracker.last_s is None


def test_pending_commands_do_not_accumulate_without_replies():
    tracker = ReplyLatencyTracker(pending=4)
    factory = MessageFactory(sender="pc", now=lambda: 0.0)

    for _ in range(20):
        tracker.note_command(factory.command(CommandName.PING, {"ping_id": "x"}))

    assert len(tracker._pending) <= 4


def test_the_median_steadies_a_noisy_last_reading():
    tracker = ReplyLatencyTracker()
    factory = MessageFactory(sender="pc", now=lambda: 0.0)
    robot = MessageFactory(sender="robot", now=lambda: 0.0)
    for elapsed in (0.01, 0.02, 0.03):
        command = factory.command(CommandName.PING, {"ping_id": "x"})
        tracker.note_command(command)
        reply = robot.reply_to(command, EventName.PONG, {"ping_id": "x"})
        tracker.note_reply(Arrival.from_message(Stamped(reply, elapsed)))

    assert tracker.median_s == pytest.approx(0.02)


def test_the_transport_and_the_monitor_must_share_one_tracker():
    """The wiring bug the thirty-minute soak found, as a regression test.

    ``SessionMonitor`` used to default-construct its own tracker. The composition
    root built one, gave it to ``ObservedTransport``, and the monitor quietly
    made a second: every command was noted into one object and every reply
    matched against the other, so the panel read "not measured" for a whole
    session and nothing raised. The field now has no default, which makes the
    mistake a TypeError — and this asserts the wired-up pair actually reports a
    latency.
    """
    tracker = ReplyLatencyTracker()
    bus = ObservingEventBus()
    monitor = SessionMonitor(bus=bus, expected_trials=1, latency=tracker)
    transport = ObservedTransport(FakeTransport(), tracker)

    command = MessageFactory(sender="pc", now=lambda: 500.0).command(
        CommandName.SHOW_INSTRUCTION, {"instruction_id": "x"}
    )
    transport.send(command)
    robot = MessageFactory(sender="robot", now=lambda: 0.0)
    reply = robot.reply_to(command, EventName.INSTRUCTION_SHOWN)
    bus.publish_message(Stamped(reply, received_at=500.4))
    monitor.poll()

    assert monitor.snapshot(501.0, drain=drain_summary()).rtt_s == pytest.approx(0.4)


def test_a_monitor_cannot_default_its_own_tracker():
    with pytest.raises(TypeError):
        SessionMonitor(bus=ObservingEventBus(), expected_trials=1)  # type: ignore[call-arg]


def test_the_observed_transport_delegates_and_notes():
    inner = FakeTransport()
    tracker = ReplyLatencyTracker()
    transport = ObservedTransport(inner, tracker)
    command = MessageFactory(sender="pc", now=lambda: 7.0).command(CommandName.PING)

    transport.send(command)
    transport.close()

    assert inner.sent == [command]
    assert inner.closed
    assert transport.sent_count == 1


# -- the snapshot -------------------------------------------------------------


@pytest.fixture
def monitor() -> SessionMonitor:
    return SessionMonitor(
        bus=ObservingEventBus(),
        expected_trials=3,
        latency=ReplyLatencyTracker(),
    )


def test_the_stall_alarm_is_recomputed_rather_than_latched(monitor: SessionMonitor):
    """The FSM warns once per entry; the panel must keep counting up.

    A researcher who looked away during the one-shot warning has to find the
    alarm still on when they look back, with the elapsed time it is now.
    """
    monitor.note_state(
        "AWAITING_STIMULUS_START", entered_at=100.0, warn_after_s=5.0, terminal=False
    )

    assert monitor.snapshot(104.0, drain=drain_summary()).alarm is False
    late = monitor.snapshot(112.0, drain=drain_summary())
    assert late.alarm is True
    assert "AWAITING_STIMULUS_START" in late.alarm_text
    assert "12s" in late.alarm_text


def test_a_terminal_state_never_raises_the_alarm(monitor: SessionMonitor):
    monitor.note_state("DONE", entered_at=100.0, warn_after_s=5.0, terminal=True)

    assert monitor.snapshot(1000.0, drain=drain_summary()).alarm is False


def test_a_state_with_no_threshold_never_raises_the_alarm(monitor: SessionMonitor):
    monitor.note_state("IDLE", entered_at=100.0, warn_after_s=None, terminal=False)

    snapshot = monitor.snapshot(100_000.0, drain=drain_summary())
    assert snapshot.alarm is False
    assert snapshot.alarm_text == ""


def test_the_last_robot_event_carries_its_age(monitor: SessionMonitor):
    monitor.bus.publish_signal("STIMULUS_STARTED", at=50.0, source="robot")
    monitor.poll()

    snapshot = monitor.snapshot(53.5, drain=drain_summary())

    assert snapshot.last_event == "STIMULUS_STARTED"
    assert snapshot.last_event_age_s == pytest.approx(3.5)


def test_a_key_press_is_not_a_robot_event(monitor: SessionMonitor):
    """The tile answers "is the robot still talking to us", not "did anything
    happen at all"."""
    monitor.bus.publish_signal("STIMULUS_STARTED", at=50.0, source="robot")
    monitor.bus.publish_signal("SUBJECT_KEY", at=60.0, source="subject")
    monitor.poll()

    snapshot = monitor.snapshot(61.0, drain=drain_summary())
    assert snapshot.last_event == "STIMULUS_STARTED"


def test_the_recording_indicator_follows_the_recorder_signals(
    monitor: SessionMonitor,
):
    """Derived from the bus, so it reads the same under NullRecorder."""
    assert monitor.snapshot(1.0, drain=drain_summary()).recording is False

    monitor.bus.publish_signal("RECORDING_CONFIRMED", at=2.0, source="recorder")
    monitor.poll()
    assert monitor.snapshot(3.0, drain=drain_summary()).recording is True

    monitor.bus.publish_signal("RECORDING_STALLED", at=4.0, source="recorder")
    monitor.poll()
    assert monitor.snapshot(5.0, drain=drain_summary()).recording_stalled is True

    monitor.bus.publish_signal("RECORDING_STOPPED", at=6.0, source="recorder")
    monitor.poll()
    snapshot = monitor.snapshot(7.0, drain=drain_summary())
    assert snapshot.recording is False
    assert snapshot.recording_stalled is False


def test_a_failed_start_does_not_read_as_recording(monitor: SessionMonitor):
    monitor.bus.publish_signal("RECORDING_FAILED", at=2.0, source="recorder")
    monitor.poll()

    assert monitor.snapshot(3.0, drain=drain_summary()).recording is False


def test_the_trial_label_counts_the_way_a_researcher_does(monitor: SessionMonitor):
    monitor.note_trial(0)
    assert monitor.snapshot(1.0, drain=drain_summary()).trial_label == "1/3"

    monitor.note_trial(2)
    assert monitor.snapshot(1.0, drain=drain_summary()).trial_label == "3/3"


def test_the_abort_banner_counts_down_and_disappears(monitor: SessionMonitor):
    monitor.note_abort_armed(102.0)

    armed = monitor.snapshot(100.5, drain=drain_summary()).abort_armed_for_s
    assert armed == pytest.approx(1.5)

    monitor.note_abort_armed(None)
    assert monitor.snapshot(100.5, drain=drain_summary()).abort_armed_for_s is None


def test_dropped_events_reach_the_snapshot():
    bus = ObservingEventBus(maxsize=1)
    monitor = SessionMonitor(
        bus=bus, expected_trials=1, latency=ReplyLatencyTracker()
    )
    bus.publish_signal("KEPT", at=1.0, source="robot")
    bus.publish_signal("LOST", at=2.0, source="robot")
    monitor.poll()

    assert monitor.snapshot(3.0, drain=drain_summary()).events_dropped == 1


# -- formatting ---------------------------------------------------------------


def test_a_payload_is_printed_verbatim_and_never_parsed():
    """``milestone_name`` is an opaque string, here as everywhere else."""
    text = format_payload({"trial_index": 2, "milestone_name": "gaze_shift"})

    assert "trial_index=2" in text
    assert "'gaze_shift'" in text


def test_an_empty_payload_prints_as_nothing():
    assert format_payload({}) == ""


def test_a_long_payload_is_truncated_visibly():
    text = format_payload({"message": "x" * 500}, limit=40)

    assert len(text) == 40
    assert text.endswith("…")
