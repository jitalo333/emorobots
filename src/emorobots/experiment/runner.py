"""The headless experiment runner: composition root, drain loop, and CLI.

This is where the pieces meet. The transport reader thread stamps inbound
messages and queues them; the recorder posts its own confirmations onto the
same queue; the loop drains that queue, journals every arrival, steps the state
machine, and asks the machine whether the current state has been waiting too
long. Nothing in the loop blocks for longer than one tick.

The order of records for a single arrival is fixed and is what makes
``events.jsonl`` readable as a narrative::

    ARRIVAL                     <- as received, before anything reacts to it
    <whatever the action wrote> <- e.g. COMMAND_SENT
    STATE_CHANGED               <- only when the state actually changed
    <whatever the entry action wrote>

Every one of those records carries the arrival's own timestamp. The loop never
re-reads the clock on behalf of an event that already has one.

In P4 the Qt main thread replaces :class:`AutoOperator` with real key presses
and drives :meth:`HeadlessRunner.step` from a 5 ms ``QTimer``; nothing else
about this file changes.

Dependency constraints: standard library plus ``emorobots.core`` and this
package. Imports nothing from ``robot/``: the runner talks to whatever is on
the other end of the socket, simulator or real robot, and cannot tell.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Protocol

from emorobots.core import clock
from emorobots.core.event_bus import Arrival, EventBus
from emorobots.core.event_log import (
    EventRecorder,
    MarkerSink,
    NullMarkerSink,
)
from emorobots.core.messages import (
    PROTOCOL_VERSION,
    BaseMessage,
    CommandName,
    MessageFactory,
    verify_protocol_version,
)
from emorobots.core.state_machine import (
    StateMachine,
    TransitionRecord,
    WaitWarning,
    to_mermaid,
)
from emorobots.core.transport.base import Transport, TransportError
from emorobots.core.transport.tcp_json import TcpJsonClient
from emorobots.experiment.actions import ExperimentContext, LogEvent
from emorobots.experiment.config import (
    DEFAULT_EXPERIMENT_CONFIG_PATH,
    DEFAULT_TRANSPORT_CONFIG_PATH,
    ConfigError,
    ExperimentConfig,
    TransportConfig,
    load_experiment_config,
    load_transport_config,
    local_config_path,
)
from emorobots.experiment.protocol_def import ExperimentState, Signal, build_table

__all__ = [
    "AcquisitionBundle",
    "AcquisitionFactory",
    "AutoOperator",
    "HandshakeError",
    "HeadlessRunner",
    "ManualOperator",
    "NullRecorder",
    "SessionJournal",
    "SessionRefused",
    "SessionSetup",
    "VerificationLike",
    "build_parser",
    "main",
    "new_session_id",
    "prepare_session",
]

logger = logging.getLogger(__name__)

#: Valences the headless operator cycles through when it answers for the
#: subject. The order is fixed so a headless run is reproducible.
DEFAULT_VALENCE_CYCLE = ("positive", "neutral", "negative")

#: How long a Ctrl-C abort keeps draining so the recorder's RECORDING_STOPPED —
#: the confirmed flush — can arrive. Not a timeout on the session: the machine
#: is already in ABORTING and nothing here changes its state. It only bounds
#: how long a broken recorder can hold the terminal.
_ABORT_DRAIN_BUDGET_S = 30.0


class HandshakeError(RuntimeError):
    """The robot did not complete the HELLO/READY handshake."""


class VerificationLike(Protocol):
    """What a startup gate reports back. Structural, so nothing is imported.

    ``ok`` is the whole decision and it is a refusal, not a warning: a session
    whose marker stream is not confirmed to be recorded must not start.
    """

    @property
    def ok(self) -> bool: ...

    @property
    def problems(self) -> tuple[str, ...]: ...

    def to_dict(self) -> dict[str, Any]: ...

    def describe(self) -> str: ...


class AcquisitionBundle(Protocol):
    """The live acquisition layer, as this module is allowed to see it.

    A structural protocol on purpose. ``experiment/`` may not import
    ``acquisition/`` — the recorder and the marker sink arrive as ports, and
    the composition root that knows about both is ``scripts/run_experiment.py``.
    """

    @property
    def marker_sink(self) -> MarkerSink: ...

    @property
    def recorder(self) -> Any: ...

    def verify(self) -> VerificationLike: ...

    def describe(self) -> dict[str, Any]: ...

    def close(self) -> None: ...


#: Builds the live acquisition layer for one session. Supplied by the
#: composition root; ``None`` means the null sink and the null recorder.
AcquisitionFactory = Callable[[EventBus, Callable[[], float], Path], AcquisitionBundle]


class SessionJournal:
    """Writes the session record, and is the state machine's observer.

    Holds a live reference to the machine so every record carries the state the
    machine was in when the record was written — which is the pre-transition
    state for an arrival and its action, and the post-transition state for
    ``STATE_CHANGED`` and any entry action.
    """

    def __init__(self, recorder: EventRecorder) -> None:
        self._recorder = recorder
        self._state: Callable[[], str] = lambda: "(pre-session)"

    def bind(self, state: Callable[[], str]) -> None:
        """Attach the state source. Called once the machine exists."""
        self._state = state

    # -- Journal -------------------------------------------------------------

    def note(
        self,
        name: str,
        *,
        at: float,
        payload: Mapping[str, Any] | None = None,
        source: str = "pc",
    ) -> None:
        self._recorder.record(
            name,
            at=at,
            kind="local",
            source=source,
            state=self._state(),
            payload=payload,
        )

    def note_command(self, command: BaseMessage, *, at: float) -> None:
        """Record an outbound command at the instant that caused it.

        ``at`` is the arrival being handled; ``origin_time`` keeps the
        command's own ``sender_time``, so the file records both the cause and
        the send. Stamping the record with ``sender_time`` instead would let a
        command written during a dispatch precede, in time, the
        ``STATE_CHANGED`` written moments later at the arrival's stamp — a
        backwards step in the marker stream, which the XDF records without
        complaint and analysis cannot detect.
        """
        self._recorder.record(
            command.name,
            at=at,
            kind="command",
            source=command.sender,
            state=self._state(),
            payload=command.payload,
            origin_time=command.sender_time,
            message_id=command.id,
            in_reply_to=command.in_reply_to,
        )

    def note_arrival(self, arrival: Arrival) -> None:
        """Record an arrival exactly as it arrived, before anything reacts.

        The payload is written verbatim. Nothing here inspects it — in
        particular ``milestone_name`` is copied through untouched.
        """
        self._recorder.record(
            arrival.name,
            at=arrival.received_at,
            kind=arrival.kind.value,
            source=arrival.source,
            state=self._state(),
            payload=arrival.payload,
            origin_time=arrival.origin_time,
            message_id=arrival.message_id,
            in_reply_to=arrival.in_reply_to,
        )

    # -- MachineObserver -----------------------------------------------------

    def on_transition(self, record: TransitionRecord) -> None:
        if record.internal:
            return
        self.note(
            LogEvent.STATE_CHANGED.value,
            at=record.arrival.received_at,
            payload={
                "from": record.source,
                "to": record.target,
                "trigger": record.trigger,
            },
        )

    def on_unhandled(self, arrival: Arrival, state: str) -> None:
        self.note(
            LogEvent.UNHANDLED_ARRIVAL.value,
            at=arrival.received_at,
            payload={"name": arrival.name, "state": state, "source": arrival.source},
        )

    def on_wait_warning(self, warning: WaitWarning) -> None:
        """Record a stall alarm. The state has not changed and will not."""
        self.note(
            LogEvent.STATE_WAIT_WARNING.value,
            at=warning.at,
            payload={
                "state": warning.state,
                "elapsed_s": round(warning.elapsed_s, 3),
                "warn_after_s": warning.warn_after_s,
            },
        )


class NullRecorder:
    """A recorder that confirms immediately and records nothing to disk.

    Used under ``--no-lsl`` and throughout P2. The FSM's
    ``STARTING_RECORDING --RECORDING_CONFIRMED--> AWAITING_STIMULUS_START`` edge
    is identical here and with the real LabRecorder, which is the point: the
    hardware-free path is the same path.

    It reads the clock itself, because the confirmation happens now, in
    whatever thread the recorder runs on — it is not passing on somebody
    else's timestamp.
    """

    def __init__(self, bus: EventBus, now: Callable[[], float]) -> None:
        self._bus = bus
        self._now = now
        self.started = False
        self.stopped = False

    def request_start(self, session_id: str, *, at: float) -> None:
        self.started = True
        self._bus.publish_signal(
            Signal.RECORDING_CONFIRMED.value,
            at=self._now(),
            source="recorder",
            payload={"session_id": session_id, "recorder": "null"},
        )

    def request_stop(self, *, at: float) -> None:
        self.stopped = True
        self._bus.publish_signal(
            Signal.RECORDING_STOPPED.value,
            at=self._now(),
            source="recorder",
            payload={"recorder": "null"},
        )


class AutoOperator:
    """Supplies the researcher's and the subject's key presses, headlessly.

    Stands in for ``inputs/`` until P4. It reacts to *entry into* a state, keyed
    on :attr:`StateMachine.entry_count` rather than on the state name or the
    entry timestamp — a state is entered several times in a session, and two
    entries can share a timestamp, because arrival stamps are non-decreasing
    rather than strictly increasing.
    """

    _RESPONDS_TO: ClassVar[Mapping[str, Signal]] = {
        ExperimentState.IDLE.value: Signal.ADVANCE,
        ExperimentState.INTER_TRIAL.value: Signal.ADVANCE,
        ExperimentState.AWAITING_SUBJECT_READY.value: Signal.SUBJECT_KEY,
        ExperimentState.AWAITING_RATING.value: Signal.SUBJECT_KEY,
    }

    def __init__(
        self,
        bus: EventBus,
        now: Callable[[], float],
        *,
        valences: Sequence[str] = DEFAULT_VALENCE_CYCLE,
    ) -> None:
        if not valences:
            raise ValueError("AutoOperator needs at least one valence to press")
        self._bus = bus
        self._now = now
        self._valences = tuple(valences)
        self._served = -1
        self._pressed = 0

    def attend(self, machine: StateMachine[ExperimentContext]) -> None:
        """Answer, once, for the state the machine is currently in."""
        if machine.entry_count == self._served:
            return
        signal = self._RESPONDS_TO.get(machine.state)
        if signal is None:
            return
        self._served = machine.entry_count

        if signal is Signal.ADVANCE:
            self._bus.publish_signal(
                Signal.ADVANCE.value, at=self._now(), source="researcher"
            )
            return

        valence = self._valences[self._pressed % len(self._valences)]
        self._pressed += 1
        self._bus.publish_signal(
            Signal.SUBJECT_KEY.value,
            at=self._now(),
            source="subject",
            payload={"valence": valence, "key": f"numpad_{valence}"},
        )


class ManualOperator:
    """The operator for a session a human is actually running.

    :class:`AutoOperator` answers for the researcher and the subject so a
    headless session can play itself. When there is a GUI there is a person,
    and this answers nothing at all: the key presses arrive on the bus from
    ``inputs/``, stamped in the Qt handler that observed them.

    It exists so the GUI does not have to pass ``AutoOperator`` and then
    disable it, which would leave a session one missed condition away from
    pressing its own keys behind the researcher's back.
    """

    def attend(self, machine: StateMachine[ExperimentContext]) -> None:
        """Do nothing. The human is the operator."""


class HeadlessRunner:
    """One session, end to end, with no GUI.

    Everything hardware-facing is injected: the transport, the marker sink and
    the recorder port. That is what lets the whole session run over
    ``LoopbackTransport`` in a test, over TCP against the simulator from the
    command line, and over TCP against the real robot in P6, with no change
    here.
    """

    def __init__(
        self,
        config: ExperimentConfig,
        transport: Transport,
        *,
        now: Callable[[], float],
        session_id: str,
        session_dir: Path,
        marker_sink: MarkerSink | None = None,
        bus: EventBus | None = None,
        recorder: Any | None = None,
        operator: AutoOperator | None = None,
        transport_config: TransportConfig | None = None,
        config_path: Path | None = None,
        no_lsl: bool = True,
        clock_source: str | None = None,
        acquisition_metadata: Mapping[str, Any] | None = None,
    ) -> None:
        self.config = config
        self.acquisition_metadata = acquisition_metadata
        self.session_id = session_id
        self.session_dir = Path(session_dir)
        self.transport_config = transport_config
        self.config_path = config_path
        self.no_lsl = no_lsl
        self.clock_source = (
            clock_source if clock_source is not None else clock.clock_source()
        )

        self._now = now
        self._transport = transport
        self._bus = bus if bus is not None else EventBus()
        self._sink: MarkerSink = (
            marker_sink if marker_sink is not None else NullMarkerSink()
        )

        self._guard_session_dir()
        self.events = EventRecorder(
            self.session_dir,
            sink=self._sink,
            jsonl_name=config.output.events_jsonl_name,
            csv_name=config.output.events_csv_name,
        )
        self.journal = SessionJournal(self.events)
        self.recorder = (
            recorder if recorder is not None else NullRecorder(self._bus, now)
        )
        self._operator = (
            operator if operator is not None else AutoOperator(self._bus, now)
        )

        self.context = ExperimentContext(
            config=config,
            transport=transport,
            factory=MessageFactory(sender="pc", now=now),
            journal=self.journal,
            recorder=self.recorder,
            session_id=session_id,
        )
        self.machine: StateMachine[ExperimentContext] = StateMachine(
            build_table(config),
            self.context,
            started_at=now(),
            observer=self.journal,
        )
        self.journal.bind(lambda: self.machine.state)

        self._started_at = self.machine.entered_at
        self._deferred: list[Arrival] = []
        self._closed = False

    # -- inspection ----------------------------------------------------------

    @property
    def bus(self) -> EventBus:
        return self._bus

    @property
    def is_done(self) -> bool:
        return self.machine.is_terminal

    # -- lifecycle -----------------------------------------------------------

    def run(
        self,
        *,
        on_tick: Callable[[], None] | None = None,
        max_iterations: int | None = None,
    ) -> str:
        """Play the whole session and return the final state.

        ``on_tick`` runs once per iteration, before polling. The command line
        leaves it unset; tests use it to drive an in-process fake robot without
        a thread. There is deliberately no session deadline: timeouts here are
        soft, and a runner that gave up on its own would be exactly the
        automatic state change CLAUDE.md forbids.
        """
        try:
            self.begin(on_tick=on_tick)
            self._loop(on_tick=on_tick, max_iterations=max_iterations)
        finally:
            self.close()
        return self.machine.state

    def begin(self, *, on_tick: Callable[[], None] | None = None) -> None:
        """Open the session: record that it started, then handshake.

        Split out of :meth:`run` because the GUI drives the loop itself but
        must still start a session the same way. Blocking, by up to
        ``handshake_timeout_s`` — which is fine before an event loop is
        running and would not be once one is, so a GUI calls this before it
        starts its timers.
        """
        self.journal.note(
            LogEvent.SESSION_STARTED.value,
            at=self._started_at,
            payload={
                "session_id": self.session_id,
                "subject_id": self.config.subject_id,
                "expected_trial_count": self.config.expected_trial_count,
                "clock_source": self.clock_source,
                "no_lsl": self.no_lsl,
                "protocol_version": PROTOCOL_VERSION,
            },
        )
        self.handshake(on_tick=on_tick)

    def handshake(self, *, on_tick: Callable[[], None] | None = None) -> None:
        """Send ``HELLO`` and wait for ``READY``, verifying the protocol version.

        Anything that arrives before ``READY`` is kept and dispatched once the
        machine starts, in the order it arrived. Nothing received is thrown
        away just because it was early.
        """
        hello = self.context.factory.command(
            CommandName.HELLO, {"protocol_version": PROTOCOL_VERSION}
        )
        try:
            self._transport.send(hello)
        except TransportError as error:
            raise HandshakeError(
                f"Could not send HELLO to the robot: {error}"
            ) from error
        # No arrival caused HELLO; it opens the session, so its own send time
        # is the causal instant.
        self.journal.note_command(hello, at=hello.sender_time)

        deadline = self._now() + self.config.handshake_timeout_s
        while self._now() < deadline:
            if on_tick is not None:
                on_tick()
            self._bus.pump(self._transport, timeout=self.config.loop_tick_s)
            for arrival in self._bus.drain():
                self._deferred.append(arrival)
                if arrival.name == "READY" and arrival.message is not None:
                    verify_protocol_version(arrival.message)
                    logger.info(
                        "Handshake complete with %r (protocol v%d)",
                        arrival.payload.get("robot_id", arrival.source),
                        PROTOCOL_VERSION,
                    )
                    return
        raise HandshakeError(
            f"No READY from the robot within {self.config.handshake_timeout_s:g}s. "
            f"Is the simulator running, and is transport.yaml pointing at it?"
        )

    def step(self, *, poll_timeout: float | None = None) -> int:
        """One iteration: drain, dispatch, check the stall alarm, answer keys.

        Returns how many arrivals were dispatched.

        ``poll_timeout`` is how long the transport may wait for a first
        message, and it defaults to ``config.loop_tick_s`` — which is what
        paces the headless loop, since nothing else there would.

        **A Qt caller must pass 0.0.** Under a ``QTimer`` the timer is the
        pacing, and a blocking wait of one tick on a timer of the same period
        would spend the whole main thread waiting: paint events and the EEG
        viewer's own timer would be starved by the loop that exists to be
        responsive. With zero the call returns whatever has already arrived and
        the tick costs microseconds.
        """
        timeout = self.config.loop_tick_s if poll_timeout is None else poll_timeout
        self._bus.pump(self._transport, timeout=timeout)

        arrivals = self._deferred + self._bus.drain()
        self._deferred = []
        for arrival in arrivals:
            # Journal first, so the record of what arrived can never be
            # reordered behind the records of whatever it caused.
            self.journal.note_arrival(arrival)
            self.machine.dispatch(arrival)

        self.machine.check_wait_warning(self._now())
        if not self.machine.is_terminal:
            self._operator.attend(self.machine)
        return len(arrivals)

    def close(self) -> None:
        """Write metadata and close the event log. Idempotent."""
        if self._closed:
            return
        self._closed = True
        try:
            self._write_metadata()
        except OSError:
            logger.exception("Could not write session metadata")
        self.events.close()

    # -- internals -----------------------------------------------------------

    def _loop(
        self,
        *,
        on_tick: Callable[[], None] | None,
        max_iterations: int | None,
    ) -> None:
        iterations = 0
        while True:
            if max_iterations is not None and iterations >= max_iterations:
                raise RuntimeError(
                    f"Session did not terminate within {max_iterations} "
                    f"iterations; stuck in {self.machine.state}."
                )
            iterations += 1
            if on_tick is not None:
                on_tick()
            self.step()
            if self.machine.is_terminal:
                break

        # The session is over, but a late ABORTED is still worth recording. It
        # is a confirmation of something already done, never a precondition, so
        # this window can be short and its expiry is not a failure.
        drain_until = self._now() + self.config.post_session_drain_s
        while self._now() < drain_until:
            if on_tick is not None:
                on_tick()
            self.step()

    def _guard_session_dir(self) -> None:
        existing = self.session_dir / self.config.output.events_jsonl_name
        if existing.exists():
            raise FileExistsError(
                f"{existing} already exists. Sessions get their own directory; "
                f"pick another --session-id rather than overwriting a record."
            )

    def _write_metadata(self) -> None:
        local_config = (
            None if self.config_path is None else local_config_path(self.config_path)
        )
        if local_config is not None and not local_config.exists():
            local_config = None

        metadata: dict[str, Any] = {
            "session_id": self.session_id,
            "subject_id": self.config.subject_id,
            "final_state": self.machine.state,
            "started_at": self._started_at,
            "ended_at": self._now(),
            "clock_source": self.clock_source,
            "protocol_version": PROTOCOL_VERSION,
            "no_lsl": self.no_lsl,
            "trials_completed": self.context.trial_index + 1,
            "expected_trial_count": self.config.expected_trial_count,
            "event_count": self.events.count,
            "marker_sink": type(self._sink).__name__,
            "recorder": type(self.recorder).__name__,
            "git_commit": _git_commit(),
            "config_path": None if self.config_path is None else str(self.config_path),
            "config_sha256": _file_sha256(self.config_path),
            # The machine-local overlay, when there is one. Recorded separately
            # rather than folded in: the versioned file's hash alone would
            # describe a configuration this session did not run, and the values
            # that differ are exactly the ones nobody can look up later —
            # untracked, and specific to a bench that may have changed since.
            "config_local_path": None if local_config is None else str(local_config),
            "config_local_sha256": _file_sha256(local_config),
            "transport": (
                None
                if self.transport_config is None
                else {
                    "backend": self.transport_config.backend,
                    "host": self.transport_config.host,
                    "port": self.transport_config.port,
                }
            ),
            # What the acquisition layer found and confirmed, including the
            # marker-stream verification report. Null on a --no-lsl run, where
            # there was nothing to verify. Written as an explicit null rather
            # than omitted, so a reader can tell "not measured" from "lost".
            "lsl_streams": (
                None
                if self.acquisition_metadata is None
                else dict(self.acquisition_metadata)
            ),
            # Filled in by P5.
            "measured_rtt_s": None,
        }
        path = self.session_dir / self.config.output.metadata_name
        path.write_text(
            json.dumps(metadata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )


# -- helpers -----------------------------------------------------------------


def new_session_id(subject_id: str, *, at: float | None = None) -> str:
    """A per-session identifier with no whitespace in it.

    Wall-clock time, not the session clock: this names a directory, and
    ``local_clock()`` is an arbitrary process-relative origin that would make
    two sessions impossible to order by eye.
    """
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(at))
    return f"{subject_id}_{stamp}"


def _git_commit() -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _file_sha256(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _build_transport(
    transport_config: TransportConfig, now: Callable[[], float]
) -> Transport:
    if transport_config.backend != "tcp":
        raise ConfigError(
            f"The runner can only be launched on the 'tcp' backend, not "
            f"{transport_config.backend!r}. LoopbackTransport is in-process and "
            f"exists for tests; a command-line session needs a robot on the "
            f"other end of a socket."
        )
    client = TcpJsonClient(
        transport_config.host, transport_config.port, now=now
    ).start()
    if not client.wait_until_connected(transport_config.connect_timeout_s):
        client.close()
        raise HandshakeError(
            f"No robot at {transport_config.host}:{transport_config.port} after "
            f"{transport_config.connect_timeout_s:g}s. Start the simulator "
            f"first: python scripts/run_robot_sim.py"
        )
    return client


# -- command line ------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_experiment.py",
        description=(
            "Headless experiment runner. Plays a whole session against the "
            "robot on the other end of the transport, writing events.jsonl, "
            "events.csv and session_metadata.json."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_EXPERIMENT_CONFIG_PATH,
        help="Experiment YAML: trials, warn thresholds, key map, output paths.",
    )
    parser.add_argument(
        "--transport-config",
        type=Path,
        default=DEFAULT_TRANSPORT_CONFIG_PATH,
        help="Transport YAML: backend, host, port.",
    )
    parser.add_argument(
        "--no-lsl",
        action="store_true",
        help="Disable the LSL marker outlet and the recording. Does NOT change "
        "the clock: local_clock() is still used whenever pylsl is importable.",
    )
    parser.add_argument(
        "--session-id",
        default=None,
        help="Name of the output directory. Defaults to subject id plus a "
        "wall-clock stamp.",
    )
    parser.add_argument(
        "--dump-diagram",
        action="store_true",
        help="Print the transition table as a Mermaid stateDiagram-v2 and exit. "
        "The figure is generated from the table the session actually runs.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Log at DEBUG level.",
    )
    return parser


class SessionRefused(RuntimeError):
    """A session could not be set up. Carries the exit code to report.

    One exception for every refusal so the two composition roots — the headless
    ``main`` below and the GUI's — cannot drift on which failure means what.
    The codes are the ones documented on :func:`main`, and ``3`` in particular
    is the acquisition gate, which is a refusal and never a warning.
    """

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class SessionSetup:
    """Everything one session needs, built but not yet started.

    :func:`prepare_session` stops here on purpose. What follows is the only
    part that differs between a headless run and a GUI one: the headless runner
    drives the loop itself, and the GUI drives the same :meth:`HeadlessRunner.step`
    from a ``QTimer``. Everything before it — configuration, the gate, the
    session directory, the transport, the metadata the session will record — is
    identical and is written once.
    """

    runner: HeadlessRunner
    transport: Transport
    acquisition: AcquisitionBundle | None
    verification: VerificationLike | None
    session_id: str
    session_dir: Path
    clock_source: str
    now: Callable[[], float]

    def close(self) -> None:
        """Release the transport and the acquisition layer, in that order.

        The runner is not closed here: it owns the event log and the metadata,
        and both composition roots close it at a point of their own choosing —
        after the post-session drain, which is where a late ``ABORTED`` is
        still recorded.
        """
        try:
            self.transport.close()
        finally:
            if self.acquisition is not None:
                # After the runner has stopped: the marker outlet must outlive
                # the recording, and by here the flush has been confirmed or
                # given up on.
                self.acquisition.close()


def prepare_session(
    args: argparse.Namespace,
    *,
    acquisition_factory: AcquisitionFactory | None = None,
    bus: EventBus | None = None,
    operator: Any | None = None,
    wrap_transport: Callable[[Transport], Transport] | None = None,
) -> SessionSetup:
    """Build one session: config, gate, directory, transport, runner.

    Raises :class:`SessionRefused` for every failure, with the exit code the
    caller should report. ``bus``, ``operator`` and ``wrap_transport`` are the
    three seams the GUI needs: it supplies an observing bus, a
    :class:`ManualOperator` because a human presses the keys, and a wrapper
    that watches outbound commands so round trips can be measured. None of
    them changes what the session does.
    """
    try:
        config = load_experiment_config(args.config)
        transport_config = load_transport_config(args.transport_config)
    except ConfigError as error:
        raise SessionRefused(str(error), 2) from error

    session_clock = clock.get_clock()
    live = not args.no_lsl and acquisition_factory is not None
    if not args.no_lsl and acquisition_factory is None:
        logger.warning(
            "No acquisition factory was supplied, so this run uses the null "
            "marker sink and the null recorder, exactly as --no-lsl would. "
            "Launch through scripts/run_experiment.py for a real recording. "
            "The clock is unaffected either way and is %s.",
            session_clock.source,
        )

    session_id = args.session_id or new_session_id(config.subject_id)
    if any(character.isspace() for character in session_id):
        raise SessionRefused(
            f"session id {session_id!r} contains whitespace, which "
            f"LabRecorder's filename command cannot carry.",
            2,
        )
    session_dir = config.output.session_dir(session_id)
    # Created here, before anything asks LabRecorder to write into it. Relying
    # on LabRecorder to create nested template subdirectories is unverified on
    # the target machine, and finding out it does not is expensive: the subject
    # is already in the cap by then.
    session_dir.mkdir(parents=True, exist_ok=True)
    _attach_file_log(session_dir / config.output.runner_log_name)

    session_bus = bus if bus is not None else EventBus()
    acquisition: AcquisitionBundle | None = None
    acquisition_metadata: dict[str, Any] | None = None
    report: VerificationLike | None = None
    if live:
        assert acquisition_factory is not None
        try:
            acquisition = acquisition_factory(
                session_bus, session_clock.now, session_dir
            )
            report = acquisition.verify()
        except Exception as error:  # any acquisition failure refuses the session
            if acquisition is not None:
                acquisition.close()
            raise SessionRefused(f"acquisition setup failed: {error}", 3) from error
        if not report.ok:
            # A refusal, never a warning. See CLAUDE.md, "Verify the marker
            # stream is actually being recorded": a session that starts without
            # a confirmed marker stream produces clean EEG that cannot be
            # epoched, and nobody finds out until analysis.
            acquisition.close()
            raise SessionRefused(
                f"{report.describe()}\nrefusing to start. Fix the above and run "
                f"again; starting anyway would risk a recording with no markers "
                f"in it.",
                3,
            )
        acquisition_metadata = acquisition.describe()

    try:
        transport: Transport = _build_transport(transport_config, session_clock.now)
    except (ConfigError, HandshakeError) as error:
        if acquisition is not None:
            acquisition.close()
        raise SessionRefused(str(error), 1) from error
    if wrap_transport is not None:
        transport = wrap_transport(transport)

    try:
        runner = HeadlessRunner(
            config,
            transport,
            now=session_clock.now,
            session_id=session_id,
            session_dir=session_dir,
            bus=session_bus,
            marker_sink=None if acquisition is None else acquisition.marker_sink,
            recorder=None if acquisition is None else acquisition.recorder,
            operator=operator,
            transport_config=transport_config,
            config_path=args.config,
            no_lsl=not live,
            clock_source=session_clock.source,
            acquisition_metadata=acquisition_metadata,
        )
    except FileExistsError as error:
        transport.close()
        if acquisition is not None:
            acquisition.close()
        raise SessionRefused(str(error), 2) from error

    return SessionSetup(
        runner=runner,
        transport=transport,
        acquisition=acquisition,
        verification=report,
        session_id=session_id,
        session_dir=session_dir,
        clock_source=session_clock.source,
        now=session_clock.now,
    )


def main(
    argv: list[str] | None = None,
    *,
    acquisition_factory: AcquisitionFactory | None = None,
) -> int:
    """Run one session from the command line.

    ``acquisition_factory`` is how the live LSL outlet and LabRecorder reach a
    session without ``experiment/`` importing ``acquisition/``.
    ``scripts/run_experiment.py`` supplies it; a caller that does not, and does
    not pass ``--no-lsl`` either, gets the null path and a warning saying so.

    Exit codes: 0 finished, 1 the session did not reach DONE, 2 bad
    configuration, 3 **the acquisition gate refused to start**, 130 aborted.
    """
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    if args.dump_diagram:
        try:
            print(to_mermaid(build_table(load_experiment_config(args.config))))
        except ConfigError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        return 0

    try:
        setup = prepare_session(args, acquisition_factory=acquisition_factory)
    except SessionRefused as error:
        print(f"error: {error}", file=sys.stderr)
        return error.code

    runner = setup.runner
    session_clock_now = setup.now
    if setup.verification is not None:
        print(setup.verification.describe())

    try:
        final_state = runner.run()
    except HandshakeError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        # Ctrl-C is an abort, and an abort never waits for the robot. It does
        # wait for the recorder, which is a different thing: ABORTING leaves
        # for DONE on RECORDING_STOPPED, and that signal is what says the file
        # was flushed and closed. request_stop always emits it, so this drains
        # rather than hangs; the bound only stops a broken recorder from
        # holding the terminal.
        runner.bus.publish_signal(
            Signal.ABORT.value,
            at=session_clock_now(),
            source="researcher",
            payload={"reason": "keyboard interrupt"},
        )
        deadline = session_clock_now() + _ABORT_DRAIN_BUDGET_S
        while not runner.is_done and session_clock_now() < deadline:
            runner.step()
        if not runner.is_done:
            logger.error(
                "The recorder did not confirm a stop within %gs of the abort. "
                "The recording is being closed anyway; check the XDF.",
                _ABORT_DRAIN_BUDGET_S,
            )
        runner.close()
        print("aborted", file=sys.stderr)
        return 130
    finally:
        setup.close()

    print(f"session {setup.session_id} finished in {final_state}: {setup.session_dir}")
    return 0 if final_state == ExperimentState.DONE.value else 1


def _attach_file_log(path: Path) -> None:
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    )
    logging.getLogger().addHandler(handler)


if __name__ == "__main__":
    raise SystemExit(main())
