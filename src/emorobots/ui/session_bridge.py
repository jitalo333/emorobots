"""What the GUI knows about the session, and how it comes to know it.

The window has to display things the headless runner keeps to itself: what
arrived last, how long ago, how long the round trip took, whether the recording
is running. It gets them without the runner growing a single GUI-shaped hook,
by watching the two places everything already passes through.

**Every input crosses the bus.** :class:`ObservingEventBus` is an
:class:`~emorobots.core.event_bus.EventBus` that keeps a bounded copy of what
it publishes. The runner takes it as its ordinary bus and cannot tell the
difference; the GUI reads the copy on its own tick. Nothing is intercepted,
reordered or delayed — :meth:`publish` still hands the arrival to the queue,
and the copy is a side effect taken afterwards.

**Every command crosses the transport.** :class:`ObservedTransport` wraps the
real one and notes each outbound command's id and ``sender_time``, so a reply
carrying ``in_reply_to`` can be matched against it. Both readings are on the
PC's own clock, so the difference is a real interval — unlike ``sender_time``
on an inbound message, which is the robot's clock and comparable with nothing
here. It measures a full command-to-reply round trip, so it includes whatever
the robot spent thinking, and it is labelled that way.

No Qt, so all of this is asserted in CI. The status panel does nothing but
render the :class:`StatusSnapshot` this module builds.

Dependency constraints: standard library plus ``emorobots.core``. Imports
nothing from ``acquisition/`` — the recording indicator is derived from the
``RECORDING_*`` signals on the bus, which is also what makes it work
identically under ``NullRecorder``.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from emorobots.core.event_bus import Arrival, ArrivalKind, EventBus
from emorobots.core.messages import BaseMessage
from emorobots.core.transport.base import Stamped, Transport
from emorobots.ui.metrics import IntervalSummary

__all__ = [
    "ObservedArrival",
    "ObservedTransport",
    "ObservingEventBus",
    "ReplyLatencyTracker",
    "SessionMonitor",
    "StatusSnapshot",
    "format_payload",
]

logger = logging.getLogger(__name__)

#: Signals the recorder publishes that move the recording indicator. Spelled
#: out rather than imported from ``acquisition/`` for the same reason
#: ``RecordingSignal`` is: this layer must not depend on that one. They are
#: also in ``experiment.protocol_def.Signal``, which is imported for the
#: purpose in ``main_window``; here they are only matched by name.
_RECORDING_STARTED = "RECORDING_CONFIRMED"
_RECORDING_STOPPED = "RECORDING_STOPPED"
_RECORDING_FAILED = "RECORDING_FAILED"
_RECORDING_STALLED = "RECORDING_STALLED"


@dataclass(frozen=True)
class ObservedArrival:
    """One arrival as the console shows it, plus whether the bus took it."""

    seq: int
    arrival: Arrival
    delivered: bool

    @property
    def name(self) -> str:
        return self.arrival.name

    @property
    def source(self) -> str:
        return self.arrival.source

    @property
    def received_at(self) -> float:
        return self.arrival.received_at

    @property
    def is_message(self) -> bool:
        return self.arrival.kind is ArrivalKind.MESSAGE


class ObservingEventBus(EventBus):
    """An event bus that also keeps a bounded copy of what it published.

    The copy is bounded because a GUI that stopped draining must not be able to
    exhaust memory; if it ever does overflow, :attr:`overflowed` says so rather
    than the record quietly having a hole in it. In practice the drain tick
    runs every 5 ms and the deque never fills.

    ``publish`` is the single choke point every producer goes through —
    ``publish_message`` and ``publish_signal`` both call it — so overriding it
    is enough to see everything, including anything a later phase adds.
    """

    def __init__(self, maxsize: int = 0, *, observe: int = 4096) -> None:
        super().__init__(maxsize=maxsize)
        self._observed: deque[ObservedArrival] = deque(maxlen=observe)
        self._seq = 0
        self.overflowed = 0

    def publish(self, arrival: Arrival) -> bool:
        delivered = super().publish(arrival)
        self._seq += 1
        if len(self._observed) == self._observed.maxlen:
            self.overflowed += 1
        self._observed.append(
            ObservedArrival(seq=self._seq, arrival=arrival, delivered=delivered)
        )
        return delivered

    def take_observed(self) -> list[ObservedArrival]:
        """Pop everything observed since the last call, in publication order.

        ``popleft`` is atomic, so this is safe to call from the Qt thread while
        the transport reader thread is still appending.
        """
        items: list[ObservedArrival] = []
        while True:
            try:
                items.append(self._observed.popleft())
            except IndexError:
                return items


class ReplyLatencyTracker:
    """Matches a command's send time against the arrival of its reply.

    Both timestamps are readings on the session clock taken on this machine —
    the command's ``sender_time`` when it was built, and the reply's
    ``received_at`` when its bytes landed — so the difference is a real
    interval. It is a **command-to-reply** time and therefore includes the
    robot's own processing; the simulator's ``--latency-ms`` and its scripted
    delays are both inside it. Reported as such, never as network latency.

    Bounded, and old entries are dropped oldest-first: a command whose reply
    never comes must not accumulate.
    """

    def __init__(self, *, pending: int = 64, history: int = 32) -> None:
        self._pending: dict[str, tuple[str, float]] = {}
        self._pending_order: deque[str] = deque(maxlen=pending)
        self._history: deque[float] = deque(maxlen=history)
        self.last_s: float | None = None
        self.last_command: str | None = None
        self.unmatched_replies = 0

    def note_command(self, message: BaseMessage) -> None:
        """Record an outbound command by id, with the time it was built."""
        if len(self._pending_order) == self._pending_order.maxlen:
            oldest = self._pending_order[0]
            self._pending.pop(oldest, None)
        self._pending_order.append(message.id)
        self._pending[message.id] = (message.name, message.sender_time)

    def note_reply(self, arrival: Arrival) -> float | None:
        """Match an inbound arrival against a pending command. Returns the RTT."""
        reply_to = arrival.in_reply_to
        if reply_to is None:
            return None
        entry = self._pending.pop(reply_to, None)
        if entry is None:
            # A reply to a command we never saw sent: the runner sends HELLO
            # before the GUI wraps the transport, and a robot restart can
            # replay one. Counted, never guessed at.
            self.unmatched_replies += 1
            return None
        name, sent_at = entry
        elapsed = arrival.received_at - sent_at
        if elapsed < 0:
            # Non-decreasing stamps make this impossible in one clock domain;
            # if it ever happens the number is meaningless, so drop it.
            logger.debug("Negative reply latency for %s; ignoring", name)
            return None
        self.last_s = elapsed
        self.last_command = name
        self._history.append(elapsed)
        return elapsed

    @property
    def median_s(self) -> float | None:
        """Median of the recent replies. Steadier to read than the last one."""
        if not self._history:
            return None
        ordered = sorted(self._history)
        return ordered[len(ordered) // 2]

    @property
    def count(self) -> int:
        return len(self._history)

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_s": self.last_s,
            "last_command": self.last_command,
            "median_s": self.median_s,
            "matched": self.count,
            "unmatched_replies": self.unmatched_replies,
        }


class ObservedTransport:
    """A :class:`~emorobots.core.transport.base.Transport` that notes its sends.

    Pure delegation apart from the one line that hands the outbound command to
    the latency tracker. It exists so the GUI can measure round trips without
    the runner, the actions or the FSM knowing that anybody is watching.
    """

    def __init__(self, inner: Transport, tracker: ReplyLatencyTracker) -> None:
        self._inner = inner
        self._tracker = tracker
        self.sent_count = 0

    @property
    def inner(self) -> Transport:
        return self._inner

    def send(self, message: BaseMessage) -> None:
        # Note it first: a send that raises still tells us what was attempted,
        # and an unmatched entry ages out on its own.
        self._tracker.note_command(message)
        self.sent_count += 1
        self._inner.send(message)

    def poll(self, timeout: float = 0.0) -> list[Stamped]:
        return self._inner.poll(timeout)

    def close(self) -> None:
        self._inner.close()


@dataclass(frozen=True)
class StatusSnapshot:
    """Everything the status panel shows, decided here and rendered there.

    ``alarm`` is the stall condition: the current state has been waiting longer
    than its ``warn_after_s``. It is recomputed on every tick rather than
    latched from the FSM's one-shot warning, because the panel has to show the
    elapsed time counting up for as long as the stall lasts, and because a
    warning the researcher looked away from must still be on the screen when
    they look back.
    """

    state: str
    elapsed_s: float
    warn_after_s: float | None
    alarm: bool
    terminal: bool

    trial_index: int
    expected_trials: int

    last_event: str | None
    last_event_age_s: float | None
    last_event_source: str | None

    rtt_s: float | None
    rtt_median_s: float | None
    rtt_command: str | None

    recording: bool
    recording_stalled: bool

    focused: bool
    abort_armed_for_s: float | None

    drain: IntervalSummary
    frames: IntervalSummary | None

    events_seen: int
    events_dropped: int

    @property
    def trial_label(self) -> str:
        """``n/N``, one-based, as a researcher counts trials."""
        return f"{self.trial_index + 1}/{self.expected_trials}"

    @property
    def alarm_text(self) -> str:
        """The sentence the red panel shows. Empty when there is no alarm."""
        if not self.alarm or self.warn_after_s is None:
            return ""
        return (
            f"{self.state} for {self.elapsed_s:.0f}s "
            f"(expected under {self.warn_after_s:g}s)"
        )


@dataclass
class SessionMonitor:
    """Derives a :class:`StatusSnapshot` from the bus and a few told facts.

    The facts it cannot observe — which state the machine is in, whether the
    window has focus — are pushed in by the window on every drain tick. That
    keeps this class free of both Qt and the FSM, and keeps every number it
    reports reproducible in a test.
    """

    bus: ObservingEventBus
    expected_trials: int
    #: **No default.** The tracker has to be the same object
    #: :class:`ObservedTransport` notes commands into, and a default here made
    #: it easy to end up with two: the transport recorded every command into
    #: one, the monitor matched every reply against the other, and the panel
    #: read "not measured" for a whole session while nothing raised. Requiring
    #: it makes that a ``TypeError`` at the composition root instead.
    latency: ReplyLatencyTracker

    #: Sources whose arrivals count as "the last robot event". Key presses and
    #: recorder confirmations are not what the researcher is watching for here.
    robot_sources: Sequence[str] = ("robot",)

    state: str = ""
    entered_at: float = 0.0
    warn_after_s: float | None = None
    terminal: bool = False
    trial_index: int = 0

    last_event: str | None = None
    last_event_at: float | None = None
    last_event_source: str | None = None

    recording: bool = False
    recording_stalled: bool = False
    focused: bool = True
    abort_expires_at: float | None = None

    events_seen: int = 0

    # -- being told ----------------------------------------------------------

    def note_state(
        self,
        state: str,
        *,
        entered_at: float,
        warn_after_s: float | None,
        terminal: bool,
    ) -> None:
        self.state = state
        self.entered_at = entered_at
        self.warn_after_s = warn_after_s
        self.terminal = terminal

    def note_trial(self, trial_index: int) -> None:
        self.trial_index = trial_index

    def note_focus(self, focused: bool) -> None:
        self.focused = focused

    def note_abort_armed(self, expires_at: float | None) -> None:
        self.abort_expires_at = expires_at

    # -- observing -----------------------------------------------------------

    def poll(self) -> list[ObservedArrival]:
        """Consume what the bus observed, updating everything derived from it."""
        observed = self.bus.take_observed()
        for item in observed:
            self.events_seen += 1
            arrival = item.arrival
            self.latency.note_reply(arrival)
            if arrival.source in self.robot_sources:
                self.last_event = arrival.name
                self.last_event_at = arrival.received_at
                self.last_event_source = arrival.source
            self._apply_recording(arrival.name)
        return observed

    def _apply_recording(self, name: str) -> None:
        if name == _RECORDING_STARTED:
            self.recording = True
            self.recording_stalled = False
        elif name in (_RECORDING_STOPPED, _RECORDING_FAILED):
            self.recording = False
            self.recording_stalled = False
        elif name == _RECORDING_STALLED:
            self.recording_stalled = True

    # -- reporting -----------------------------------------------------------

    def snapshot(
        self,
        now: float,
        *,
        drain: IntervalSummary,
        frames: IntervalSummary | None = None,
    ) -> StatusSnapshot:
        elapsed = max(0.0, now - self.entered_at)
        alarm = (
            not self.terminal
            and self.warn_after_s is not None
            and elapsed >= self.warn_after_s
        )
        armed_for = (
            None
            if self.abort_expires_at is None
            else max(0.0, self.abort_expires_at - now)
        )
        return StatusSnapshot(
            state=self.state,
            elapsed_s=elapsed,
            warn_after_s=self.warn_after_s,
            alarm=alarm,
            terminal=self.terminal,
            trial_index=self.trial_index,
            expected_trials=self.expected_trials,
            last_event=self.last_event,
            last_event_age_s=(
                None
                if self.last_event_at is None
                else max(0.0, now - self.last_event_at)
            ),
            last_event_source=self.last_event_source,
            rtt_s=self.latency.last_s,
            rtt_median_s=self.latency.median_s,
            rtt_command=self.latency.last_command,
            recording=self.recording,
            recording_stalled=self.recording_stalled,
            focused=self.focused,
            abort_armed_for_s=armed_for,
            drain=drain,
            frames=frames,
            events_seen=self.events_seen,
            events_dropped=self.bus.dropped_count + self.bus.overflowed,
        )


def format_payload(payload: Mapping[str, Any], *, limit: int = 96) -> str:
    """A one-line rendering of a payload for the event console.

    Values are shown verbatim and never parsed. ``milestone_name`` in
    particular passes through untouched: it is an opaque string, and the
    console is not the place to start giving it meaning.
    """
    if not payload:
        return ""
    parts = [f"{key}={value!r}" for key, value in payload.items()]
    text = " ".join(parts)
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"
