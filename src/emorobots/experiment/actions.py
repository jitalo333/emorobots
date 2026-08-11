"""What the experiment's transitions actually do, and the context they do it to.

Every function here has the shape ``(context, arrival) -> None`` required by
:mod:`emorobots.core.state_machine`. They run on the FSM thread, so none of
them blocks: sending a command is a socket write, starting a recording is a
request handed to the recorder thread, and both return immediately.

Two constraints are structural rather than stylistic.

**Nothing here waits for the robot.** :func:`begin_abort` sends ``ABORT`` and
proceeds. A failure to send it is recorded and ignored, because "the robot
stopped answering" is among the likeliest reasons a researcher aborts, and an
abort that depends on the robot is broken in exactly the case it exists for.
See CLAUDE.md, "Consequence 4".

**Nothing here interprets a milestone.** ``STIMULUS_MILESTONE`` has no action
at all: the arrival is logged verbatim by the runner's journal and that is the
whole of the PC's involvement. ``milestone_name`` is an opaque string, the
count is robot-driven and may be zero, and no timer is reset by one.

Dependency constraints: standard library plus ``emorobots.core`` and this
package's ``config``. Imports nothing from ``robot/``, ``ui/`` or
``acquisition/``: the recorder and the marker sink arrive as injected ports.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from emorobots.core.event_bus import Arrival
from emorobots.core.messages import BaseMessage, CommandName, MessageFactory
from emorobots.core.transport.base import Transport, TransportError
from emorobots.experiment.config import ExperimentConfig

__all__ = [
    "ExperimentContext",
    "Journal",
    "LogEvent",
    "RecorderPort",
    "begin_abort",
    "begin_teardown",
    "finish_session",
    "is_last_trial",
    "is_not_last_trial",
    "note_delayed_abort_confirmation",
    "note_stimulus_ended",
    "note_subject_ready",
    "record_rating",
    "request_recording_start",
    "send_next_stimulus",
    "send_show_blank",
    "send_show_instruction",
    "send_start_first_stimulus",
]

logger = logging.getLogger(__name__)


class LogEvent(StrEnum):
    """Event names this layer writes to the log that are not wire messages.

    Wire messages are logged under their own protocol name, so these never
    collide with one. They share the log's single vocabulary, which is what
    lets ``events.jsonl`` and the XDF marker stream be reconciled one to one.
    """

    COMMAND_SENT = "COMMAND_SENT"
    COMMAND_NOT_SENT = "COMMAND_NOT_SENT"
    SESSION_STARTED = "SESSION_STARTED"
    SESSION_ABORTED = "SESSION_ABORTED"
    SESSION_FINISHING = "SESSION_FINISHING"
    SESSION_DONE = "SESSION_DONE"
    STATE_CHANGED = "STATE_CHANGED"
    STATE_WAIT_WARNING = "STATE_WAIT_WARNING"
    SUBJECT_READY = "SUBJECT_READY"
    RATING = "RATING"
    RECORDING_REQUESTED = "RECORDING_REQUESTED"
    RECORDING_STOP_REQUESTED = "RECORDING_STOP_REQUESTED"
    TRIAL_COUNT_MISMATCH = "TRIAL_COUNT_MISMATCH"
    IS_LAST_MALFORMED = "IS_LAST_MALFORMED"
    ABORTED_DELAYED_CONFIRMATION = "ABORTED_DELAYED_CONFIRMATION"
    UNHANDLED_ARRIVAL = "UNHANDLED_ARRIVAL"


class Journal(Protocol):
    """Where actions write. Implemented by the runner over the event recorder.

    ``at`` has no default anywhere in this interface. Every record carries a
    timestamp somebody read at the moment the thing happened.
    """

    def note(
        self,
        name: str,
        *,
        at: float,
        payload: Mapping[str, Any] | None = None,
        source: str = "pc",
    ) -> None:
        """Record a locally generated event."""
        ...

    def note_command(self, command: BaseMessage, *, at: float) -> None:
        """Record a command we sent, at the instant that caused us to send it.

        ``at`` is the causal instant — the arrival being handled — not a fresh
        reading taken while building the command. The command's own
        ``sender_time`` is kept alongside as ``origin_time``, so nothing is
        lost, but the log's and the marker stream's time axis stays
        non-decreasing. A stream that dipped backwards by the microseconds
        between an arrival and the reply it provoked would be out of order in
        the XDF, and out-of-order markers are silently wrong rather than
        loudly broken.
        """
        ...


class RecorderPort(Protocol):
    """The acquisition layer, as the FSM is allowed to see it.

    Both methods return immediately. The recorder does its blocking,
    hardware-facing work on its own thread and posts ``RECORDING_CONFIRMED`` /
    ``RECORDING_FAILED`` / ``RECORDING_STOPPED`` back onto the event bus, which
    the FSM consumes like any other arrival. P3 supplies the LabRecorder
    implementation; the FSM edge is identical either way.
    """

    def request_start(self, session_id: str, *, at: float) -> None:
        """Ask for recording to start. Does not block and does not confirm."""
        ...

    def request_stop(self, *, at: float) -> None:
        """Ask for recording to stop and flush. Does not block."""
        ...


@dataclass
class ExperimentContext:
    """Mutable session state, plus the ports the actions act through.

    Deliberately not frozen: ``trial_index`` and ``is_last`` are what a session
    accumulates. Everything injected is a port, never a concrete class, so the
    simulator, the null recorder and the real hardware are interchangeable
    without a change in this module.
    """

    config: ExperimentConfig
    transport: Transport
    factory: MessageFactory
    journal: Journal
    recorder: RecorderPort
    session_id: str

    trial_index: int = 0
    is_last: bool = False
    last_valence: str | None = None
    abort_reason: str = "researcher abort"


# -- guards ------------------------------------------------------------------


def is_last_trial(context: ExperimentContext, arrival: Arrival) -> bool:
    """Whether the robot said the trial that just ended was the final one.

    The robot is authoritative here. The PC's own expected count is only
    compared against it, in :func:`note_stimulus_ended`, and a disagreement is
    a warning rather than a reason to stop.
    """
    return context.is_last


def is_not_last_trial(context: ExperimentContext, arrival: Arrival) -> bool:
    """The complement of :func:`is_last_trial`, spelled out for the diagram."""
    return not context.is_last


# -- actions -----------------------------------------------------------------


def send_show_instruction(context: ExperimentContext, arrival: Arrival) -> None:
    """Ask the robot to put the instruction screen up."""
    _send(
        context,
        CommandName.SHOW_INSTRUCTION,
        {"instruction_id": context.config.instruction_id},
        arrival,
    )


def note_subject_ready(context: ExperimentContext, arrival: Arrival) -> None:
    """Record which valence key acknowledged the instruction.

    Any of the three counts as an acknowledgement. Recording which one was
    pressed costs nothing and may turn out to be informative.
    """
    context.last_valence = _valence(arrival)
    context.journal.note(
        LogEvent.SUBJECT_READY.value,
        at=arrival.received_at,
        payload={"valence": context.last_valence, "key": arrival.payload.get("key")},
        source="subject",
    )


def request_recording_start(context: ExperimentContext, arrival: Arrival) -> None:
    """Hand the start of recording to the recorder thread and move on."""
    context.journal.note(
        LogEvent.RECORDING_REQUESTED.value,
        at=arrival.received_at,
        payload={"session_id": context.session_id},
    )
    context.recorder.request_start(context.session_id, at=arrival.received_at)


def send_start_first_stimulus(context: ExperimentContext, arrival: Arrival) -> None:
    """Recording is confirmed; start trial 0."""
    context.trial_index = 0
    _send(
        context,
        CommandName.START_STIMULUS,
        {"trial_index": context.trial_index},
        arrival,
    )


def send_next_stimulus(context: ExperimentContext, arrival: Arrival) -> None:
    """Advance to the next trial and start it."""
    context.trial_index += 1
    _send(
        context,
        CommandName.START_STIMULUS,
        {"trial_index": context.trial_index},
        arrival,
    )


def note_stimulus_ended(context: ExperimentContext, arrival: Arrival) -> None:
    """Take the robot's ``is_last`` and compare it against our own expectation.

    A disagreement is logged and the robot wins. The PC's count comes from
    config; the robot's comes from the playlist it is actually playing, and
    aborting a session over a bookkeeping difference would cost the recording
    for no gain.
    """
    is_last = arrival.payload.get("is_last")
    expected_last = context.trial_index >= context.config.expected_trial_count - 1

    if not isinstance(is_last, bool):
        context.journal.note(
            LogEvent.IS_LAST_MALFORMED.value,
            at=arrival.received_at,
            payload={
                "received": is_last,
                "assumed": expected_last,
                "trial_index": context.trial_index,
            },
        )
        context.is_last = expected_last
        return

    context.is_last = is_last
    if is_last != expected_last:
        context.journal.note(
            LogEvent.TRIAL_COUNT_MISMATCH.value,
            at=arrival.received_at,
            payload={
                "robot_is_last": is_last,
                "pc_expected_is_last": expected_last,
                "trial_index": context.trial_index,
                "expected_trial_count": context.config.expected_trial_count,
            },
        )
        logger.warning(
            "Trial count mismatch on trial %d: robot says is_last=%s, this "
            "runner expected %s for %d trials. Following the robot; the "
            "session continues.",
            context.trial_index,
            is_last,
            expected_last,
            context.config.expected_trial_count,
        )


def record_rating(context: ExperimentContext, arrival: Arrival) -> None:
    """Record the subject's rating of the trial that just finished."""
    context.last_valence = _valence(arrival)
    context.journal.note(
        LogEvent.RATING.value,
        at=arrival.received_at,
        payload={
            "trial_index": context.trial_index,
            "valence": context.last_valence,
            "key": arrival.payload.get("key"),
            "is_last": context.is_last,
        },
        source="subject",
    )


def send_show_blank(context: ExperimentContext, arrival: Arrival) -> None:
    """Ask the robot for a blank screen during the inter-trial interval."""
    _send(context, CommandName.SHOW_BLANK, {}, arrival)


def begin_teardown(context: ExperimentContext, arrival: Arrival) -> None:
    """Entry action of ``FINISHING``: stop the recording and let it flush."""
    context.journal.note(
        LogEvent.SESSION_FINISHING.value,
        at=arrival.received_at,
        payload={"trials_completed": context.trial_index + 1},
    )
    context.journal.note(
        LogEvent.RECORDING_STOP_REQUESTED.value,
        at=arrival.received_at,
        payload={"reason": "session complete"},
    )
    context.recorder.request_stop(at=arrival.received_at)


def begin_abort(context: ExperimentContext, arrival: Arrival) -> None:
    """Entry action of ``ABORTING``: tell the robot, then stop regardless.

    The order matters and the absence of a wait matters more. ``ABORT`` goes
    out first because it is cheap and the robot should stop presenting; then
    the session is marked aborted and the recorder is told to stop. Nothing
    below this line, and nothing anywhere else, waits for ``ABORTED``. A send
    that fails is recorded and the teardown continues exactly as it would
    have.
    """
    reason = str(arrival.payload.get("reason") or context.abort_reason)
    context.abort_reason = reason
    _send(context, CommandName.ABORT, {"reason": reason}, arrival)

    context.journal.note(
        LogEvent.SESSION_ABORTED.value,
        at=arrival.received_at,
        payload={
            "reason": reason,
            "trial_index": context.trial_index,
            "waited_for_robot": False,
        },
        source="researcher",
    )
    context.journal.note(
        LogEvent.RECORDING_STOP_REQUESTED.value,
        at=arrival.received_at,
        payload={"reason": "abort"},
    )
    context.recorder.request_stop(at=arrival.received_at)


def note_delayed_abort_confirmation(
    context: ExperimentContext, arrival: Arrival
) -> None:
    """Record an ``ABORTED`` that arrived after the PC had already torn down.

    An ordinary event carrying its own arrival timestamp, written after the
    session was closed. It is never a precondition for anything, and its
    absence is not a failure: a session aborted against a silent robot is
    complete, not truncated.
    """
    context.journal.note(
        LogEvent.ABORTED_DELAYED_CONFIRMATION.value,
        at=arrival.received_at,
        payload={"reason": arrival.payload.get("reason")},
        source=arrival.source,
    )


def finish_session(context: ExperimentContext, arrival: Arrival) -> None:
    """Entry action of ``DONE``. The session is over either way it got here."""
    context.journal.note(
        LogEvent.SESSION_DONE.value,
        at=arrival.received_at,
        payload={
            "trials_completed": context.trial_index + 1,
            "session_id": context.session_id,
        },
    )


# -- helpers -----------------------------------------------------------------


def _send(
    context: ExperimentContext,
    name: CommandName,
    payload: Mapping[str, Any],
    arrival: Arrival,
) -> None:
    """Send one command and record it, or record that it could not be sent.

    The record is stamped with ``arrival.received_at`` — the event that caused
    the command — rather than with the command's own build time. See
    :meth:`Journal.note_command`.

    A transport failure is never raised out of an action. The FSM thread would
    unwind through the drain loop, and the failure a researcher needs to see is
    already visible as the expected event never arriving, which the state's
    ``warn_after_s`` reports.
    """
    command = context.factory.command(name, payload)
    try:
        context.transport.send(command)
    except TransportError as error:
        logger.error("Could not send %s: %s", name.value, error)
        context.journal.note(
            LogEvent.COMMAND_NOT_SENT.value,
            at=arrival.received_at,
            payload={
                "command": name.value,
                "payload": dict(payload),
                "error": str(error),
            },
        )
        return
    context.journal.note_command(command, at=arrival.received_at)


def _valence(arrival: Arrival) -> str | None:
    value = arrival.payload.get("valence")
    return value if isinstance(value, str) else None
