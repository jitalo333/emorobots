"""The robot state machine, as pure logic: messages and a clock reading in,
events out.

This module owns the LISTENING/PLAYING machine from CLAUDE.md and nothing else.
It holds no socket, starts no thread and never sleeps — it is driven entirely by
:meth:`RobotBehavior.on_message` and :meth:`RobotBehavior.tick`, both of which
take the current time as an argument and return events with an explicit due
time. The simulator is what turns those into bytes at the right moment.

Keeping it that way is what makes the abort path testable: aborting mid-stimulus
is a function call with an assertion on the result, not a race against a timer.

Dependency constraints: standard library, ``emorobots.core`` (the protocol
layer, which the robot is allowed to share with the runner) and this package's
``playlist``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from emorobots.core.messages import (
    PROTOCOL_VERSION,
    BaseMessage,
    Command,
    CommandName,
    EventName,
    UnknownMessage,
)
from emorobots.robot.playlist import Playlist, TrialPlan

__all__ = ["ErrorCode", "OutboundEvent", "RobotBehavior", "RobotState"]

logger = logging.getLogger(__name__)


class RobotState(StrEnum):
    """The two states of the robot machine."""

    LISTENING = "LISTENING"
    PLAYING = "PLAYING"


class ErrorCode(StrEnum):
    """Codes carried in the ``ERROR`` event's payload.

    Not part of the wire contract in CLAUDE.md, which leaves ``code`` free.
    These are the simulator's vocabulary; the PC logs them and does not branch
    on them.
    """

    INVALID_STATE = "INVALID_STATE"
    UNKNOWN_TRIAL = "UNKNOWN_TRIAL"
    BAD_PAYLOAD = "BAD_PAYLOAD"
    UNKNOWN_COMMAND = "UNKNOWN_COMMAND"
    UNEXPECTED_KIND = "UNEXPECTED_KIND"


@dataclass(frozen=True)
class OutboundEvent:
    """An event the robot wants to emit, and the earliest time it may go out.

    ``due_at`` is an absolute reading on the same clock passed to
    :meth:`RobotBehavior.on_message`. It models the robot physically taking
    time — the delay between ``SHOW_INSTRUCTION`` and ``INSTRUCTION_SHOWN``,
    for instance. Simulated *network* latency is a separate concern and is
    added by the simulator on top of this.
    """

    due_at: float
    name: EventName
    payload: Mapping[str, Any] = field(default_factory=dict)
    in_reply_to: str | None = None


class RobotBehavior:
    """The robot machine. Single-threaded; the simulator owns the only caller."""

    def __init__(self, playlist: Playlist) -> None:
        self._playlist = playlist
        self._state = RobotState.LISTENING
        self._trial: TrialPlan | None = None
        self._started_at = 0.0
        self._next_milestone = 0

    # -- inspection ----------------------------------------------------------

    @property
    def state(self) -> RobotState:
        return self._state

    @property
    def playlist(self) -> Playlist:
        return self._playlist

    @property
    def current_trial(self) -> TrialPlan | None:
        """The trial being played, or None when LISTENING."""
        return self._trial

    def elapsed(self, now: float) -> float:
        """Seconds into the current stimulus. Zero when not playing."""
        return now - self._started_at if self._state is RobotState.PLAYING else 0.0

    # -- driving -------------------------------------------------------------

    def on_message(self, message: BaseMessage, now: float) -> list[OutboundEvent]:
        """Handle one inbound message and return the events it produces."""
        if isinstance(message, UnknownMessage):
            logger.warning(
                "Unknown message %r from %r: %s",
                message.name,
                message.sender,
                message.reason,
            )
            return [
                self._error(
                    now,
                    ErrorCode.UNKNOWN_COMMAND,
                    f"This robot does not understand {message.name!r} "
                    f"({message.reason})",
                    message.id,
                )
            ]

        if not isinstance(message, Command):
            logger.warning(
                "Ignoring inbound %s %r: the robot only accepts commands",
                message.kind,
                message.name,
            )
            return [
                self._error(
                    now,
                    ErrorCode.UNEXPECTED_KIND,
                    f"Expected a command, received a {message.kind}",
                    message.id,
                )
            ]

        handlers = {
            CommandName.HELLO: self._on_hello,
            CommandName.PING: self._on_ping,
            CommandName.ABORT: self._on_abort,
            CommandName.SHOW_INSTRUCTION: self._on_show_instruction,
            CommandName.SHOW_BLANK: self._on_show_blank,
            CommandName.START_STIMULUS: self._on_start_stimulus,
        }
        handler = handlers[CommandName(message.name)]
        return handler(message, now)

    def tick(self, now: float) -> list[OutboundEvent]:
        """Advance playback. Returns any milestones or the end of the stimulus.

        Called on every loop iteration. Emits every milestone whose offset has
        elapsed, so a late tick catches up rather than skipping.
        """
        if self._state is not RobotState.PLAYING or self._trial is None:
            return []

        trial = self._trial
        elapsed = now - self._started_at
        events: list[OutboundEvent] = []

        while (
            self._next_milestone < len(trial.milestones)
            and trial.milestones[self._next_milestone].offset_s <= elapsed
        ):
            milestone = trial.milestones[self._next_milestone]
            self._next_milestone += 1
            events.append(
                OutboundEvent(
                    due_at=now,
                    name=EventName.STIMULUS_MILESTONE,
                    payload={
                        "trial_index": trial.index,
                        "milestone_name": milestone.name,
                    },
                )
            )

        if elapsed >= trial.duration_s:
            events.append(
                OutboundEvent(
                    due_at=now,
                    name=EventName.STIMULUS_ENDED,
                    payload={
                        "trial_index": trial.index,
                        "is_last": self._playlist.is_last(trial.index),
                    },
                )
            )
            self._stop_playback()

        return events

    # -- command handlers ----------------------------------------------------

    def _on_hello(self, command: Command, now: float) -> list[OutboundEvent]:
        announced = command.payload.get("protocol_version")
        if announced != PROTOCOL_VERSION:
            # READY carries our own version regardless, so the PC's handshake
            # check is what fails the session loudly and with a clear message.
            # Duplicating that failure here would only add noise.
            logger.warning(
                "Peer announced protocol_version %r, this robot speaks v%d",
                announced,
                PROTOCOL_VERSION,
            )
        return [
            OutboundEvent(
                due_at=now,
                name=EventName.READY,
                payload={
                    "protocol_version": PROTOCOL_VERSION,
                    "robot_id": self._playlist.robot_id,
                },
                in_reply_to=command.id,
            )
        ]

    def _on_ping(self, command: Command, now: float) -> list[OutboundEvent]:
        return [
            OutboundEvent(
                due_at=now,
                name=EventName.PONG,
                payload={"ping_id": command.payload.get("ping_id")},
                in_reply_to=command.id,
            )
        ]

    def _on_abort(self, command: Command, now: float) -> list[OutboundEvent]:
        """ABORT is valid in every state and always stops playback at once.

        CLAUDE.md draws it only on the PLAYING branch, but the PC's global abort
        can fire from any state, and a robot that ignored it while LISTENING
        would leave the researcher with no confirmation that the abort landed.
        """
        reason = command.payload.get("reason", "")
        if self._state is RobotState.PLAYING:
            trial = self._trial
            # DEBUG, not INFO: the simulator's console renders the abort in its
            # own formatted layout, and a second unformatted line in the middle
            # of the transcript would only compete with it. --verbose shows it.
            logger.debug(
                "Aborting trial %s at %.3fs",
                trial.index if trial else "?",
                self.elapsed(now),
            )
            self._stop_playback()
        return [
            OutboundEvent(
                due_at=now,
                name=EventName.ABORTED,
                payload={"reason": reason},
                in_reply_to=command.id,
            )
        ]

    def _on_show_instruction(self, command: Command, now: float) -> list[OutboundEvent]:
        if (invalid := self._reject_if_playing(command, now)) is not None:
            return invalid
        instruction_id = command.payload.get("instruction_id")
        if not isinstance(instruction_id, str):
            return [
                self._error(
                    now,
                    ErrorCode.BAD_PAYLOAD,
                    f"SHOW_INSTRUCTION needs a string 'instruction_id', got "
                    f"{instruction_id!r}",
                    command.id,
                )
            ]
        return [
            OutboundEvent(
                due_at=now + self._playlist.instruction_delay_s,
                name=EventName.INSTRUCTION_SHOWN,
                payload={"instruction_id": instruction_id},
                in_reply_to=command.id,
            )
        ]

    def _on_show_blank(self, command: Command, now: float) -> list[OutboundEvent]:
        if (invalid := self._reject_if_playing(command, now)) is not None:
            return invalid
        return [
            OutboundEvent(
                due_at=now,
                name=EventName.BLANK_SHOWN,
                payload={},
                in_reply_to=command.id,
            )
        ]

    def _on_start_stimulus(self, command: Command, now: float) -> list[OutboundEvent]:
        if (invalid := self._reject_if_playing(command, now)) is not None:
            return invalid

        trial_index = command.payload.get("trial_index")
        if isinstance(trial_index, bool) or not isinstance(trial_index, int):
            return [
                self._error(
                    now,
                    ErrorCode.BAD_PAYLOAD,
                    f"START_STIMULUS needs an integer 'trial_index', got "
                    f"{trial_index!r}",
                    command.id,
                )
            ]

        trial = self._playlist.plan(trial_index)
        if trial is None:
            return [
                self._error(
                    now,
                    ErrorCode.UNKNOWN_TRIAL,
                    f"No trial {trial_index}; this playlist has "
                    f"{self._playlist.trial_count}",
                    command.id,
                )
            ]

        self._state = RobotState.PLAYING
        self._trial = trial
        self._started_at = now
        self._next_milestone = 0
        logger.debug(
            "Playing trial %d (%s), %.1fs, %d milestone(s)",
            trial.index,
            trial.stimulus_id,
            trial.duration_s,
            trial.milestone_count,
        )
        return [
            OutboundEvent(
                due_at=now,
                name=EventName.STIMULUS_STARTED,
                payload={"trial_index": trial.index},
                in_reply_to=command.id,
            )
        ]

    # -- helpers -------------------------------------------------------------

    def _reject_if_playing(
        self, command: Command, now: float
    ) -> list[OutboundEvent] | None:
        if self._state is not RobotState.PLAYING:
            return None
        return [
            self._error(
                now,
                ErrorCode.INVALID_STATE,
                f"{command.name} is not accepted while {self._state}",
                command.id,
            )
        ]

    def _error(
        self, now: float, code: ErrorCode, message: str, in_reply_to: str | None
    ) -> OutboundEvent:
        logger.warning("ERROR %s: %s", code, message)
        return OutboundEvent(
            due_at=now,
            name=EventName.ERROR,
            payload={"code": code.value, "message": message},
            in_reply_to=in_reply_to,
        )

    def _stop_playback(self) -> None:
        self._state = RobotState.LISTENING
        self._trial = None
        self._next_milestone = 0
