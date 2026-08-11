"""The experiment, as one declarative transition table.

This is the only module that knows what this particular study does. The engine
in :mod:`emorobots.core.state_machine` executes the table without understanding
any of it, so a different experiment is a different table here and nothing else
anywhere.

The table is the diagram in CLAUDE.md, transcribed. Three properties in it are
not stylistic:

* **``STIMULUS_RUNNING`` is a pure listening state.** ``STIMULUS_MILESTONE`` is
  an internal transition with no action and no guard. The PC logs the milestone
  verbatim, does not parse ``milestone_name``, does not check it against any
  expected set, does not count milestones, and does not restart any timer with
  one. The count is robot-driven and is regularly zero.
* **Every ``warn_after_s`` is a warning and only a warning.** No row in this
  table is triggered by time. There is no timeout trigger, because the
  researcher has only advance and abort and there is nothing to transition
  into.
* **``ABORT`` is global and does not wait.** It is valid in every non-terminal
  state, and ``ABORTING`` leaves for ``DONE`` on the *recorder's*
  ``RECORDING_STOPPED``, never on the robot's ``ABORTED``. ``ABORTED`` is an
  internal transition, valid everywhere including ``DONE``, which records a
  delayed confirmation and changes nothing.

Dependency constraints: standard library plus ``emorobots.core`` and this
package. Imports nothing from ``robot/``: the PC's model of the session is
built from the protocol, never from the simulator's playlist.
"""

from __future__ import annotations

import logging
from enum import StrEnum

from emorobots.core.messages import EventName
from emorobots.core.state_machine import (
    ANY_STATE,
    State,
    Transition,
    TransitionTable,
)
from emorobots.experiment import actions
from emorobots.experiment.actions import ExperimentContext
from emorobots.experiment.config import ConfigError, ExperimentConfig

__all__ = [
    "ExperimentState",
    "Signal",
    "build_table",
]

logger = logging.getLogger(__name__)


class ExperimentState(StrEnum):
    """The PC-side session states, exactly as drawn in CLAUDE.md."""

    IDLE = "IDLE"
    AWAITING_INSTRUCTION_ACK = "AWAITING_INSTRUCTION_ACK"
    AWAITING_SUBJECT_READY = "AWAITING_SUBJECT_READY"
    STARTING_RECORDING = "STARTING_RECORDING"
    AWAITING_STIMULUS_START = "AWAITING_STIMULUS_START"
    STIMULUS_RUNNING = "STIMULUS_RUNNING"
    AWAITING_RATING = "AWAITING_RATING"
    INTER_TRIAL = "INTER_TRIAL"
    FINISHING = "FINISHING"
    ABORTING = "ABORTING"
    DONE = "DONE"


class Signal(StrEnum):
    """Triggers that are not wire messages.

    Raised locally by the input layer and by the recorder thread, and pushed
    onto the same bus the transport reader thread pushes to, so the FSM sees
    one uniform kind of arrival.
    """

    #: Researcher pressed advance (SPACE).
    ADVANCE = "ADVANCE"
    #: Researcher pressed abort (ESC twice inside the configured window).
    ABORT = "ABORT"
    #: Subject pressed one of the three valence keys on the numeric keypad.
    SUBJECT_KEY = "SUBJECT_KEY"
    #: The recorder confirmed the file is being written and is growing.
    RECORDING_CONFIRMED = "RECORDING_CONFIRMED"
    #: The recorder could not start. Only the researcher can act on this.
    RECORDING_FAILED = "RECORDING_FAILED"
    #: The recorder's periodic health check found the file no longer growing.
    RECORDING_STALLED = "RECORDING_STALLED"
    #: The recorder stopped and confirmed its flush. This, and nothing the
    #: robot sends, is what ends both FINISHING and ABORTING.
    RECORDING_STOPPED = "RECORDING_STOPPED"


#: States whose stall alarm is expected in ``config.warn_after_s``.
#: ``STIMULUS_RUNNING`` is deliberately absent: its threshold is derived from
#: ``max_expected_stimulus_duration_s``, because it is not a state the PC is
#: waiting in so much as one it is listening in, and the only sensible bound on
#: it is how long a stimulus is expected to take.
_DERIVED_THRESHOLD_STATES = frozenset({ExperimentState.STIMULUS_RUNNING.value})


def build_table(config: ExperimentConfig) -> TransitionTable[ExperimentContext]:
    """Build the experiment's machine, with thresholds resolved from config."""
    _validate_thresholds(config)
    warn = config.warn_after_s

    states = (
        State[ExperimentContext](
            name=ExperimentState.IDLE.value,
            description="Set up complete; waiting for the researcher to begin.",
        ),
        State[ExperimentContext](
            name=ExperimentState.AWAITING_INSTRUCTION_ACK.value,
            warn_after_s=warn.get(ExperimentState.AWAITING_INSTRUCTION_ACK.value),
            description="SHOW_INSTRUCTION sent; waiting for the robot.",
        ),
        State[ExperimentContext](
            name=ExperimentState.AWAITING_SUBJECT_READY.value,
            warn_after_s=warn.get(ExperimentState.AWAITING_SUBJECT_READY.value),
            description="Instruction is up; waiting for any subject key.",
        ),
        State[ExperimentContext](
            name=ExperimentState.STARTING_RECORDING.value,
            warn_after_s=warn.get(ExperimentState.STARTING_RECORDING.value),
            on_enter=actions.request_recording_start,
            description="Recording requested; waiting for the recorder thread.",
        ),
        State[ExperimentContext](
            name=ExperimentState.AWAITING_STIMULUS_START.value,
            warn_after_s=warn.get(ExperimentState.AWAITING_STIMULUS_START.value),
            description="START_STIMULUS sent; waiting for the robot.",
        ),
        State[ExperimentContext](
            name=ExperimentState.STIMULUS_RUNNING.value,
            warn_after_s=config.max_expected_stimulus_duration_s,
            description=(
                "Listening. Milestones are logged verbatim and change nothing; "
                "the threshold is a stall alarm, not a deadline."
            ),
        ),
        State[ExperimentContext](
            name=ExperimentState.AWAITING_RATING.value,
            warn_after_s=warn.get(ExperimentState.AWAITING_RATING.value),
            description="Stimulus over; waiting for the subject's rating.",
        ),
        State[ExperimentContext](
            name=ExperimentState.INTER_TRIAL.value,
            warn_after_s=warn.get(ExperimentState.INTER_TRIAL.value),
            on_enter=actions.send_show_blank,
            description="Blank screen; waiting for the researcher to advance.",
        ),
        State[ExperimentContext](
            name=ExperimentState.FINISHING.value,
            warn_after_s=warn.get(ExperimentState.FINISHING.value),
            on_enter=actions.begin_teardown,
            description="Last trial rated; stopping the recording and flushing.",
        ),
        State[ExperimentContext](
            name=ExperimentState.ABORTING.value,
            warn_after_s=warn.get(ExperimentState.ABORTING.value),
            on_enter=actions.begin_abort,
            description=(
                "ABORT sent and the recording is stopping. Nothing here waits "
                "for the robot's ABORTED."
            ),
        ),
        State[ExperimentContext](
            name=ExperimentState.DONE.value,
            terminal=True,
            on_enter=actions.finish_session,
            description="Files closed. Late confirmations are still logged.",
        ),
    )

    transitions = (
        Transition[ExperimentContext](
            source=ExperimentState.IDLE.value,
            trigger=Signal.ADVANCE.value,
            target=ExperimentState.AWAITING_INSTRUCTION_ACK.value,
            action=actions.send_show_instruction,
            action_label="send SHOW_INSTRUCTION",
            description="The researcher starts the session.",
        ),
        Transition[ExperimentContext](
            source=ExperimentState.AWAITING_INSTRUCTION_ACK.value,
            trigger=EventName.INSTRUCTION_SHOWN.value,
            target=ExperimentState.AWAITING_SUBJECT_READY.value,
            description="The robot confirms the instruction is on screen.",
        ),
        Transition[ExperimentContext](
            source=ExperimentState.AWAITING_SUBJECT_READY.value,
            trigger=Signal.SUBJECT_KEY.value,
            target=ExperimentState.STARTING_RECORDING.value,
            action=actions.note_subject_ready,
            action_label="log valence, start recording",
            description=(
                "Any of the three valence keys acknowledges. Which one was "
                "pressed is logged anyway."
            ),
        ),
        Transition[ExperimentContext](
            source=ExperimentState.STARTING_RECORDING.value,
            trigger=Signal.RECORDING_CONFIRMED.value,
            target=ExperimentState.AWAITING_STIMULUS_START.value,
            action=actions.send_start_first_stimulus,
            action_label="send START_STIMULUS(0)",
            description="The recorder confirms the file is growing.",
        ),
        Transition[ExperimentContext](
            source=ExperimentState.AWAITING_STIMULUS_START.value,
            trigger=EventName.STIMULUS_STARTED.value,
            target=ExperimentState.STIMULUS_RUNNING.value,
            description="The robot has begun presenting.",
        ),
        Transition[ExperimentContext](
            source=ExperimentState.STIMULUS_RUNNING.value,
            trigger=EventName.STIMULUS_MILESTONE.value,
            action_label="log verbatim",
            description=(
                "No action, no guard, no timer. milestone_name is opaque and "
                "the count is the robot's business."
            ),
        ),
        Transition[ExperimentContext](
            source=ExperimentState.STIMULUS_RUNNING.value,
            trigger=EventName.STIMULUS_ENDED.value,
            target=ExperimentState.AWAITING_RATING.value,
            action=actions.note_stimulus_ended,
            action_label="take robot's is_last",
            description="The robot is authoritative on is_last.",
        ),
        Transition[ExperimentContext](
            source=ExperimentState.AWAITING_RATING.value,
            trigger=Signal.SUBJECT_KEY.value,
            target=ExperimentState.FINISHING.value,
            guard=actions.is_last_trial,
            guard_label="is_last",
            action=actions.record_rating,
            action_label="log rating",
            description="Last trial rated; wind the session up.",
        ),
        Transition[ExperimentContext](
            source=ExperimentState.AWAITING_RATING.value,
            trigger=Signal.SUBJECT_KEY.value,
            target=ExperimentState.INTER_TRIAL.value,
            guard=actions.is_not_last_trial,
            guard_label="not is_last",
            action=actions.record_rating,
            action_label="log rating, send SHOW_BLANK",
            description="More trials to come.",
        ),
        Transition[ExperimentContext](
            source=ExperimentState.INTER_TRIAL.value,
            trigger=Signal.ADVANCE.value,
            target=ExperimentState.AWAITING_STIMULUS_START.value,
            action=actions.send_next_stimulus,
            action_label="send START_STIMULUS(n+1)",
            description="The researcher starts the next trial.",
        ),
        Transition[ExperimentContext](
            source=ExperimentState.FINISHING.value,
            trigger=Signal.RECORDING_STOPPED.value,
            target=ExperimentState.DONE.value,
            action_label="write metadata",
            description="The recorder confirms the flush.",
        ),
        Transition[ExperimentContext](
            source=ExperimentState.ABORTING.value,
            trigger=Signal.RECORDING_STOPPED.value,
            target=ExperimentState.DONE.value,
            description=(
                "Driven by the recorder's own teardown. The robot's ABORTED is "
                "not, and must never become, a precondition here."
            ),
        ),
        # -- global rows -----------------------------------------------------
        Transition[ExperimentContext](
            source=ANY_STATE,
            trigger=Signal.ABORT.value,
            target=ExperimentState.ABORTING.value,
            action_label="send ABORT, stop recording",
            description="Double ESC. Valid in every non-terminal state.",
        ),
        Transition[ExperimentContext](
            source=ANY_STATE,
            trigger=EventName.ABORTED.value,
            action=actions.note_delayed_abort_confirmation,
            action_label="log delayed confirmation",
            description=(
                "Internal in every state, DONE included, so a confirmation "
                "that arrives after teardown is still recorded."
            ),
        ),
        Transition[ExperimentContext](
            source=ANY_STATE,
            trigger=EventName.BLANK_SHOWN.value,
            action_label="log",
            description=(
                "The robot confirms the blank screen. Global rather than tied "
                "to INTER_TRIAL because nothing waits on it, so it may well "
                "arrive after the researcher has already advanced — losing "
                "that race is normal traffic, not an unhandled event."
            ),
        ),
        Transition[ExperimentContext](
            source=ANY_STATE,
            trigger=EventName.ERROR.value,
            action_label="log",
            description=(
                "The robot's error vocabulary is its own; the PC records the "
                "code and never branches on it."
            ),
        ),
        Transition[ExperimentContext](
            source=ANY_STATE,
            trigger=EventName.PONG.value,
            action_label="log",
            description="Round-trip probe reply.",
        ),
        Transition[ExperimentContext](
            source=ANY_STATE,
            trigger=EventName.READY.value,
            action_label="log",
            description=(
                "The handshake happens before the machine starts; a later "
                "READY means the robot restarted and is only recorded."
            ),
        ),
        Transition[ExperimentContext](
            source=ANY_STATE,
            trigger=Signal.RECORDING_STALLED.value,
            action_label="log",
            description=(
                "The recording is no longer growing. Recorded and shown; the "
                "state does not change and nothing stops on its own."
            ),
        ),
        Transition[ExperimentContext](
            source=ANY_STATE,
            trigger=Signal.RECORDING_FAILED.value,
            action_label="log",
            description=(
                "Recording could not start. Deliberately not a transition: "
                "with only advance and abort available there is no recovery "
                "state, so this is logged, the stall alarm fires, and the "
                "researcher decides."
            ),
        ),
    )

    return TransitionTable[ExperimentContext](
        name="emorobots-session",
        initial=ExperimentState.IDLE.value,
        states=states,
        transitions=transitions,
    )


def _validate_thresholds(config: ExperimentConfig) -> None:
    """Fail at startup on a threshold that names a state that does not exist.

    A misspelled state name would otherwise be a stall alarm that silently
    never fires, which is the one failure mode a stall alarm must not have.
    """
    known = {state.value for state in ExperimentState}
    unknown = sorted(set(config.warn_after_s) - known)
    if unknown:
        raise ConfigError(
            f"warn_after_s names states that do not exist: {unknown}. Known "
            f"states are {sorted(known)}."
        )
    derived = sorted(set(config.warn_after_s) & _DERIVED_THRESHOLD_STATES)
    if derived:
        raise ConfigError(
            f"warn_after_s must not set {derived}: that threshold is derived "
            f"from max_expected_stimulus_duration_s. Change that value instead."
        )
