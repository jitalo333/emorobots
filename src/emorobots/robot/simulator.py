"""The robot simulator process: TCP server, playback loop, and console output.

The simulator is the passive side. It starts, listens, and waits — it never
connects outwards and never initiates an exchange. Everything it emits is a
consequence of a command it received or of a stimulus it is currently playing.

The loop
--------
One thread does everything::

    while running:
        for stamped in transport.poll(timeout=tick):   # <- the "short sleep"
            schedule(behavior.on_message(...))
        schedule(behavior.tick(now))                   # milestones, end of stimulus
        flush_due(transport)

``poll`` blocks for at most one tick and returns *immediately* when something
arrives, so this is the loop of short sleeps CLAUDE.md asks for: playback is
never a single ``sleep(duration)``, and an inbound ``ABORT`` interrupts the wait
rather than queueing behind it. With the default 20 ms tick, an abort is handled
well inside the 50 ms budget — usually within a millisecond, since the wait ends
the moment the bytes land.

Simulated latency is applied by holding outbound events in a queue until they
are due, never by sleeping. Sleeping to fake latency would block the very loop
that has to notice ``ABORT``, which would turn a test knob into a correctness
bug.

Dependency constraints: standard library, ``emorobots.core`` and this package.
"""

from __future__ import annotations

import logging
import random
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from emorobots.core import clock
from emorobots.core.messages import BaseMessage, EventName, MessageFactory
from emorobots.core.transport.base import NotConnectedError, Stamped
from emorobots.core.transport.tcp_json import DEFAULT_PORT, TcpJsonServer
from emorobots.robot.behavior import OutboundEvent, RobotBehavior, RobotState
from emorobots.robot.playlist import Playlist, TrialPlan

__all__ = ["DEFAULT_TICK_S", "RobotSimulator", "SimulatorConfig"]

logger = logging.getLogger(__name__)

#: Loop period when nothing is arriving. Bounds abort-handling latency and the
#: precision of milestone offsets. 20 ms leaves ample margin under the 50 ms
#: requirement while keeping the loop cheap.
DEFAULT_TICK_S = 0.02

#: Events that are never dropped by --drop-rate. READY would make the handshake
#: look broken rather than lossy, and swallowing ABORTED would hide the one
#: acknowledgement a researcher needs to trust the abort path.
_UNDROPPABLE = frozenset({EventName.READY, EventName.ABORTED})


@dataclass(frozen=True)
class SimulatorConfig:
    """Everything the simulator needs that does not come from the playlist."""

    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    latency_ms: float = 0.0
    jitter_ms: float = 0.0
    drop_rate: float = 0.0
    seed: int = 0
    verbose: bool = False

    def __post_init__(self) -> None:
        if self.latency_ms < 0:
            raise ValueError(f"latency_ms must not be negative, got {self.latency_ms}")
        if self.jitter_ms < 0:
            raise ValueError(f"jitter_ms must not be negative, got {self.jitter_ms}")
        if not 0.0 <= self.drop_rate <= 1.0:
            raise ValueError(f"drop_rate must be in [0, 1], got {self.drop_rate}")


@dataclass(frozen=True)
class _Pending:
    """An outbound event waiting for its send time."""

    send_at: float
    message: BaseMessage


class RobotSimulator:
    """Wires :class:`RobotBehavior` to a TCP server and a console."""

    def __init__(
        self,
        playlist: Playlist,
        config: SimulatorConfig,
        *,
        now: Callable[[], float] | None = None,
        tick_s: float = DEFAULT_TICK_S,
    ) -> None:
        self._playlist = playlist
        self._config = config
        self._now = now if now is not None else clock.now
        self._tick_s = tick_s

        self._behavior = RobotBehavior(playlist)
        self._factory = MessageFactory(sender="robot", now=self._now)
        # A separate RNG from the playlist's, so changing --latency-ms or
        # --drop-rate cannot shift the milestone schedule. The two knobs stay
        # independent, which matters when reproducing a run.
        self._rng = random.Random(config.seed)
        self._console = Console(self._now, verbose=config.verbose)

        self._pending: list[_Pending] = []
        self._last_send_at = 0.0
        self._stop = threading.Event()

    # -- lifecycle -----------------------------------------------------------

    def run(self) -> None:
        """Serve until :meth:`stop` is called or the process is interrupted."""
        transport = TcpJsonServer(
            self._config.host, self._config.port, now=self._now
        ).start()
        started_at = self._now()
        self._console.start(started_at)
        self._console.banner(self._playlist, self._config, transport.port)

        state = self._behavior.state
        self._console.set_state(state)
        try:
            while not self._stop.is_set():
                for stamped in transport.poll(timeout=self._tick_s):
                    self._console.inbound(stamped)
                    # State is reported before the events are scheduled, so a
                    # dropped event never appears above the transition that
                    # produced it.
                    events = self._behavior.on_message(stamped.message, self._now())
                    state = self._sync_state(state)
                    self._schedule(events)

                due = self._behavior.tick(self._now())
                state = self._sync_state(state)
                self._schedule(due)
                self._flush_due(transport)
        finally:
            transport.close()
            self._console.shutdown()

    def stop(self) -> None:
        """Ask :meth:`run` to return. Safe to call from a signal handler."""
        self._stop.set()

    # -- inspection ----------------------------------------------------------

    @property
    def state(self) -> RobotState:
        return self._behavior.state

    def _sync_state(self, previous: RobotState) -> RobotState:
        """Report a state change the moment it happens, before anything is sent.

        Checked straight after each behaviour call rather than at the end of the
        iteration, so the transition appears between the command that caused it
        and the event it produced, and the per-line state column is never a line
        out of date.
        """
        current = self._behavior.state
        if current is previous:
            return previous
        self._console.state_change(previous, current)
        self._console.set_state(current)
        if current is RobotState.PLAYING and self._behavior.current_trial is not None:
            self._console.trial(self._behavior.current_trial)
        return current

    # -- outbound scheduling -------------------------------------------------

    def _schedule(self, events: list[OutboundEvent]) -> None:
        for event in events:
            if self._should_drop(event):
                self._console.dropped(event)
                continue

            message = self._factory.event(
                event.name, event.payload, in_reply_to=event.in_reply_to
            )
            send_at = event.due_at + self._latency_s()
            # TCP does not reorder. Jitter may make one event's nominal send
            # time earlier than its predecessor's, so hold the queue monotonic:
            # a delayed packet holds up the ones behind it, exactly as a real
            # link would. Without this the simulator could emit an ordering the
            # real robot is incapable of producing, and the PC would be
            # hardened against a fiction.
            send_at = max(send_at, self._last_send_at)
            self._last_send_at = send_at
            self._pending.append(_Pending(send_at=send_at, message=message))

    def _flush_due(self, transport: TcpJsonServer) -> None:
        if not self._pending:
            return
        now = self._now()
        due = [item for item in self._pending if item.send_at <= now]
        if not due:
            return
        self._pending = [item for item in self._pending if item.send_at > now]

        for item in due:
            try:
                transport.send(item.message)
            except NotConnectedError:
                self._console.undelivered(item.message)
                continue
            self._console.outbound(item.message)

    def _latency_s(self) -> float:
        if self._config.latency_ms <= 0 and self._config.jitter_ms <= 0:
            return 0.0
        jitter = (
            self._rng.uniform(-self._config.jitter_ms, self._config.jitter_ms)
            if self._config.jitter_ms > 0
            else 0.0
        )
        return max(0.0, (self._config.latency_ms + jitter) / 1000.0)

    def _should_drop(self, event: OutboundEvent) -> bool:
        if self._config.drop_rate <= 0 or event.name in _UNDROPPABLE:
            return False
        return self._rng.random() < self._config.drop_rate


class Console:
    """Human-facing rendering of everything the simulator does.

    The simulator runs in its own terminal and is the researcher's only window
    into the robot, so this is a deliverable rather than debug output. Every
    line is emitted through ``logging`` — bare ``print`` belongs to CLI entry
    points — and the entry point installs a formatter that prints the message
    verbatim.

    Colour is applied only when stdout is a terminal, so redirecting to a file
    gives clean text with no escape sequences. Everything is ASCII: box-drawing
    characters are a reliable way to produce mojibake on a Windows console.
    """

    _RESET = "\033[0m"
    _DIM = "\033[2m"
    _BOLD = "\033[1m"
    _CYAN = "\033[36m"
    _GREEN = "\033[32m"
    _YELLOW = "\033[33m"
    _RED = "\033[31m"
    _MAGENTA = "\033[35m"

    def __init__(
        self,
        now: Callable[[], float],
        *,
        verbose: bool = False,
        color: bool | None = None,
    ) -> None:
        self.verbose = verbose
        self._now = now
        self._color = _stdout_is_a_terminal() if color is None else color
        self._started_at = 0.0
        self._state = RobotState.LISTENING

    def start(self, started_at: float) -> None:
        self._started_at = started_at

    def set_state(self, state: RobotState) -> None:
        """Keep the per-line state column in step with the machine."""
        self._state = state

    # -- lines ---------------------------------------------------------------

    def banner(self, playlist: Playlist, config: SimulatorConfig, port: int) -> None:
        counts = ", ".join(
            f"{plan.index}:{plan.stimulus_id} {plan.duration_s:g}s "
            f"{plan.milestone_count}m"
            for plan in playlist.trials
        )
        lines = [
            "=" * 78,
            f"  robot simulator '{playlist.robot_id}' listening on "
            f"{config.host}:{port}",
            f"  playlist   : {playlist.trial_count} trials  [{counts}]",
            f"  seed       : playlist {playlist.seed}, transport {config.seed}",
            f"  link       : latency {config.latency_ms:g}ms "
            f"jitter {config.jitter_ms:g}ms drop {config.drop_rate:g}",
            f"  clock      : {clock.clock_source()}",
            "  waiting for the runner to connect. Ctrl-C to stop.",
            "=" * 78,
        ]
        for line in lines:
            self._write(self._paint(line, self._DIM))

    def state_change(self, old: RobotState, new: RobotState) -> None:
        text = f"{self._stamp()} *** STATE {old} -> {new} ***"
        self._write(self._paint(text, self._BOLD + self._MAGENTA))

    def trial(self, plan: TrialPlan) -> None:
        """Announce what the trial about to play will do.

        Printing the milestone count up front is the whole point: a trial with
        none is normal, and a researcher who did not know that would read a
        silent stimulus as a fault.
        """
        if plan.milestones:
            schedule = ", ".join(
                f"{milestone.offset_s:.2f}s {milestone.name}"
                for milestone in plan.milestones
            )
        else:
            schedule = "none (this trial emits no milestones at all)"
        text = (
            f"{self._stamp()} {self._state_tag()}     trial {plan.index} "
            f"'{plan.stimulus_id}' {plan.duration_s:g}s | milestones: {schedule}"
        )
        self._write(self._paint(text, self._DIM))

    def inbound(self, stamped: Stamped) -> None:
        message = stamped.message
        text = (
            f"{self._stamp()} {self._state_tag()} <<  {_kind_tag(message)} "
            f"{message.name:<19} {self._payload(message.payload)}"
        )
        self._write(self._paint(text, self._CYAN))
        if self.verbose:
            self._detail(
                f"id={message.id} sender={message.sender} "
                f"sender_time={message.sender_time:.6f} "
                f"received_at={stamped.received_at:.6f}"
            )

    def outbound(self, message: BaseMessage) -> None:
        text = (
            f"{self._stamp()} {self._state_tag()}  >> {_kind_tag(message)} "
            f"{message.name:<19} {self._payload(message.payload)}"
        )
        self._write(self._paint(text, self._GREEN))
        if self.verbose:
            self._detail(
                f"id={message.id} in_reply_to={message.in_reply_to} "
                f"sender_time={message.sender_time:.6f}"
            )

    def dropped(self, event: OutboundEvent) -> None:
        text = (
            f"{self._stamp()} {self._state_tag()}  xx DROP "
            f"{event.name:<19} {self._payload(event.payload)}  (--drop-rate)"
        )
        self._write(self._paint(text, self._YELLOW))

    def undelivered(self, message: BaseMessage) -> None:
        text = (
            f"{self._stamp()} {self._state_tag()}  !! LOST "
            f"{message.name:<19} no client connected"
        )
        self._write(self._paint(text, self._RED))

    def shutdown(self) -> None:
        self._write(self._paint(f"{self._stamp()} simulator stopped", self._DIM))

    # -- internals -----------------------------------------------------------

    def _detail(self, text: str) -> None:
        self._write(self._paint(f"{' ' * 12}   {text}", self._DIM))

    def _stamp(self) -> str:
        return f"[{self._now() - self._started_at:8.3f}]"

    def _state_tag(self) -> str:
        return f"{self._state:<9}"

    def _payload(self, payload: Mapping[str, Any]) -> str:
        if not payload:
            return "{}"
        parts = ", ".join(f"{key}={value!r}" for key, value in payload.items())
        return "{" + parts + "}"

    def _paint(self, text: str, color: str) -> str:
        return f"{color}{text}{self._RESET}" if self._color else text

    def _write(self, text: str) -> None:
        logger.info("%s", text)


def _kind_tag(message: BaseMessage) -> str:
    return {"command": "CMD", "event": "EVT"}.get(message.kind, "UNK")


def _stdout_is_a_terminal() -> bool:
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False
