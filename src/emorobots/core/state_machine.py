"""A generic, introspectable finite state machine engine.

This module knows nothing about EEG, robots, trials or milestones. It knows
about states, triggers, guards, actions and one soft-warning threshold per
state. The concrete experiment is a declarative table built elsewhere
(``experiment/protocol_def.py``); swapping that table swaps the experiment
without touching a line here.

Three properties are load-bearing.

**Soft timeouts never change state.** :meth:`StateMachine.check_wait_warning`
can only *report*. There is no code path in this module that changes
``self._state`` because time passed, and none may be added. The researcher's
only controls are advance and abort, so there is no recovery state to move
into; a stalled trial is recoverable in analysis, a truncated recording is not.
See CLAUDE.md, "Consequence 1".

**Nothing blocks.** :meth:`StateMachine.dispatch` runs the guards and actions of
one transition and returns. It is called from the 5 ms drain timer on the Qt
main thread, where a multi-second call would freeze the GUI and stall event
processing.

**The table is data.** :func:`to_mermaid` renders it as a diagram, so the
figure in a paper is generated from the machine that actually ran rather than
drawn by hand alongside it.

Dependency constraints: standard library plus ``emorobots.core.event_bus``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Generic, Protocol, TypeVar

from emorobots.core.event_bus import Arrival

__all__ = [
    "ANY_STATE",
    "Action",
    "Guard",
    "MachineObserver",
    "State",
    "StateMachine",
    "TableError",
    "Transition",
    "TransitionRecord",
    "TransitionTable",
    "WaitWarning",
    "describe",
    "to_mermaid",
]

logger = logging.getLogger(__name__)

#: ``source`` value marking a transition valid in every state. Targeted global
#: transitions skip terminal states; internal ones apply everywhere, which is
#: what lets a late confirmation still be logged after the session is over.
ANY_STATE = "*"

ContextT = TypeVar("ContextT")

#: Decides whether a transition applies. Must be pure and cheap: it may be
#: evaluated for several candidate rows before one is chosen.
Guard = Callable[[ContextT, Arrival], bool]

#: A side effect. Runs on the FSM thread, so it must not block — sending a
#: message and writing a log line are fine, waiting on hardware is not.
Action = Callable[[ContextT, Arrival], None]


class TableError(ValueError):
    """A transition table does not describe a usable machine."""


@dataclass(frozen=True)
class State(Generic[ContextT]):
    """One state, its optional entry/exit work, and its stall alarm.

    ``warn_after_s`` is a *warning* threshold and nothing else. When it elapses
    the machine reports it and keeps waiting, forever if need be.
    """

    name: str
    warn_after_s: float | None = None
    on_enter: Action[ContextT] | None = None
    on_exit: Action[ContextT] | None = None
    terminal: bool = False
    description: str = ""


@dataclass(frozen=True)
class Transition(Generic[ContextT]):
    """One row of the table.

    ``target = None`` marks an *internal* transition: the action runs, the
    machine stays where it is, entry and exit actions do not fire and the
    dwell timer is not restarted. That is how an event can be logged without
    disturbing the state it arrived in.
    """

    source: str
    trigger: str
    target: str | None = None
    guard: Guard[ContextT] | None = None
    guard_label: str = ""
    action: Action[ContextT] | None = None
    action_label: str = ""
    description: str = ""

    @property
    def is_internal(self) -> bool:
        """Whether this row leaves the state unchanged."""
        return self.target is None

    @property
    def is_global(self) -> bool:
        """Whether this row applies in every state."""
        return self.source == ANY_STATE


@dataclass(frozen=True)
class TransitionRecord:
    """What one dispatch did. Returned to the caller and given to the observer."""

    arrival: Arrival
    source: str
    target: str
    trigger: str
    internal: bool
    transition: Transition[Any]


@dataclass(frozen=True)
class WaitWarning:
    """A state has been waiting longer than its threshold. Nothing else."""

    state: str
    elapsed_s: float
    warn_after_s: float
    at: float


class MachineObserver(Protocol):
    """Everything the engine reports. The runner wires this to the event log."""

    def on_transition(self, record: TransitionRecord) -> None:
        """A transition fired. ``record.internal`` says whether state changed."""
        ...

    def on_unhandled(self, arrival: Arrival, state: str) -> None:
        """No row matched. The arrival is dropped, and that is not an error."""
        ...

    def on_wait_warning(self, warning: WaitWarning) -> None:
        """A state passed its ``warn_after_s``. The state has not changed."""
        ...


@dataclass(frozen=True)
class TransitionTable(Generic[ContextT]):
    """A validated machine definition: states, rows and where to start."""

    name: str
    initial: str
    states: tuple[State[ContextT], ...]
    transitions: tuple[Transition[ContextT], ...]

    def __post_init__(self) -> None:
        names = [state.name for state in self.states]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise TableError(f"{self.name}: duplicate state definitions: {duplicates}")
        known = set(names)
        if not known:
            raise TableError(f"{self.name}: a table needs at least one state")
        if self.initial not in known:
            raise TableError(
                f"{self.name}: initial state {self.initial!r} is not defined"
            )

        terminal = {state.name for state in self.states if state.terminal}
        for row in self.transitions:
            where = f"{self.name}: {row.source} --{row.trigger}-->"
            if row.source != ANY_STATE and row.source not in known:
                raise TableError(f"{where} unknown source state {row.source!r}")
            if row.target is not None and row.target not in known:
                raise TableError(f"{where} unknown target state {row.target!r}")
            if row.source in terminal and row.target is not None:
                raise TableError(
                    f"{where} leaves terminal state {row.source!r}; a terminal "
                    f"state may only carry internal transitions."
                )

    def state(self, name: str) -> State[ContextT]:
        """Look one state up by name."""
        for state in self.states:
            if state.name == name:
                return state
        raise KeyError(name)

    def rows_from(self, state: str) -> tuple[Transition[ContextT], ...]:
        """Rows that could fire in ``state``, in resolution order.

        Specific rows before global ones, each group in declaration order, so
        a state can override a global rule simply by being listed.
        """
        is_terminal = self.state(state).terminal
        specific = [row for row in self.transitions if row.source == state]
        globals_ = [
            row
            for row in self.transitions
            if row.is_global and (row.is_internal or not is_terminal)
        ]
        return tuple(specific + globals_)

    @property
    def triggers(self) -> tuple[str, ...]:
        """Every trigger the table mentions, in first-appearance order."""
        seen: dict[str, None] = {}
        for row in self.transitions:
            seen.setdefault(row.trigger, None)
        return tuple(seen)


class StateMachine(Generic[ContextT]):
    """Runs a :class:`TransitionTable`. Single-threaded, non-blocking.

    ``started_at`` has no default: the dwell timer that soft warnings measure
    has to start from a real reading on the session clock, not from zero.
    """

    def __init__(
        self,
        table: TransitionTable[ContextT],
        context: ContextT,
        *,
        started_at: float,
        observer: MachineObserver | None = None,
    ) -> None:
        self._table = table
        self._context = context
        self._observer = observer
        self._state = table.initial
        self._entered_at = started_at
        self._warned = False
        self._entry_count = 0

    # -- inspection ----------------------------------------------------------

    @property
    def table(self) -> TransitionTable[ContextT]:
        return self._table

    @property
    def context(self) -> ContextT:
        return self._context

    @property
    def state(self) -> str:
        return self._state

    @property
    def entered_at(self) -> float:
        """When the current state was entered, on the session clock."""
        return self._entered_at

    @property
    def entry_count(self) -> int:
        """How many state entries have happened, the initial one excluded.

        The correct key for "have I already reacted to being in this state?".
        Timestamps are the wrong key: two entries can share one, because
        arrival stamps are non-decreasing rather than strictly increasing.
        """
        return self._entry_count

    @property
    def is_terminal(self) -> bool:
        return self._table.state(self._state).terminal

    def elapsed(self, now: float) -> float:
        """Seconds spent in the current state."""
        return now - self._entered_at

    # -- driving -------------------------------------------------------------

    def dispatch(self, arrival: Arrival) -> TransitionRecord | None:
        """Apply one arrival. Returns what fired, or None if nothing did.

        An arrival no row matches is reported to the observer and dropped. That
        is a normal condition — an ``ERROR`` from the robot, a stray key, a
        reply that lost its race — and never an exception, because raising
        here would take down the session over a message we simply had no use
        for.
        """
        transition = self._resolve(arrival)
        if transition is None:
            logger.debug(
                "No transition for %r in state %s; ignoring.",
                arrival.name,
                self._state,
            )
            if self._observer is not None:
                self._observer.on_unhandled(arrival, self._state)
            return None

        source = self._state
        if transition.is_internal:
            if transition.action is not None:
                transition.action(self._context, arrival)
            record = TransitionRecord(
                arrival=arrival,
                source=source,
                target=source,
                trigger=transition.trigger,
                internal=True,
                transition=transition,
            )
            if self._observer is not None:
                self._observer.on_transition(record)
            return record

        target = transition.target
        assert target is not None  # guaranteed by is_internal above
        source_state = self._table.state(source)
        target_state = self._table.state(target)

        if source_state.on_exit is not None:
            source_state.on_exit(self._context, arrival)
        if transition.action is not None:
            transition.action(self._context, arrival)

        self._state = target
        # The dwell timer starts from the arrival's own stamp, not from a fresh
        # clock reading: the state changed when the event happened, not when
        # the drain loop got round to it.
        self._entered_at = arrival.received_at
        self._warned = False
        self._entry_count += 1

        record = TransitionRecord(
            arrival=arrival,
            source=source,
            target=target,
            trigger=transition.trigger,
            internal=False,
            transition=transition,
        )
        logger.info("%s --%s--> %s", source, transition.trigger, target)
        if self._observer is not None:
            self._observer.on_transition(record)

        if target_state.on_enter is not None:
            target_state.on_enter(self._context, arrival)
        return record

    def check_wait_warning(self, now: float) -> WaitWarning | None:
        """Report — and only report — that the current state is taking too long.

        Emits at most one warning per state entry, so a stall that lasts an hour
        does not fill the event log with a thousand identical lines; the
        transition that eventually follows is what marks the end of the stall.

        This method does not, and must not, change the state. There is no
        recovery action to transition into, the recording keeps running, and
        the researcher decides whether to abort.
        """
        if self._warned:
            return None
        threshold = self._table.state(self._state).warn_after_s
        if threshold is None:
            return None
        elapsed = now - self._entered_at
        if elapsed < threshold:
            return None

        self._warned = True
        warning = WaitWarning(
            state=self._state,
            elapsed_s=elapsed,
            warn_after_s=threshold,
            at=now,
        )
        logger.warning(
            "Still in %s after %.1fs (threshold %.1fs). Waiting; the state has "
            "not changed and the recording is still running.",
            warning.state,
            warning.elapsed_s,
            warning.warn_after_s,
        )
        if self._observer is not None:
            self._observer.on_wait_warning(warning)
        return warning

    # -- internals -----------------------------------------------------------

    def _resolve(self, arrival: Arrival) -> Transition[ContextT] | None:
        for row in self._table.rows_from(self._state):
            if row.trigger != arrival.name:
                continue
            if row.guard is not None and not row.guard(self._context, arrival):
                continue
            return row
        return None


def to_mermaid(
    table: TransitionTable[Any],
    *,
    direction: str = "TB",
    show_thresholds: bool = True,
) -> str:
    """Render a table as a Mermaid ``stateDiagram-v2`` source string.

    The point is that the figure and the machine cannot drift apart: this reads
    the same table the session ran. Global transitions are drawn from a single
    pseudo-state, because "from any state" has no native Mermaid construct and
    fanning it out to every state would bury the diagram in edges.
    """
    lines = ["stateDiagram-v2", f"    direction {direction}"]

    for state in table.states:
        label = state.name
        if show_thresholds and state.warn_after_s is not None:
            label = f"{state.name} (warn {state.warn_after_s:g}s)"
        if label != state.name:
            lines.append(f'    state "{label}" as {state.name}')

    globals_ = [row for row in table.transitions if row.is_global]
    if globals_:
        lines.append('    state "any state" as ANY_STATE')

    lines.append(f"    [*] --> {table.initial}")
    for row in table.transitions:
        source = row.source if not row.is_global else "ANY_STATE"
        target = row.target if row.target is not None else source
        suffix = "" if row.target is not None else " [stay]"
        lines.append(f"    {source} --> {target}: {_edge_label(row)}{suffix}")

    for state in table.states:
        if state.terminal:
            lines.append(f"    {state.name} --> [*]")

    return "\n".join(lines)


def _edge_label(row: Transition[Any]) -> str:
    parts = [row.trigger]
    if row.guard_label:
        parts.append(f"[{row.guard_label}]")
    if row.action_label:
        parts.append(f"/ {row.action_label}")
    return _escape(" ".join(parts))


def _escape(text: str) -> str:
    # Mermaid edge labels end at a newline and treat these as markup.
    for bad, good in (("\n", " "), (":", "&#58;"), ("#", "&#35;")):
        text = text.replace(bad, good)
    return text


def describe(table: TransitionTable[Any]) -> Iterable[str]:
    """Yield one human-readable line per row. For CLI dumps and debugging."""
    for row in table.transitions:
        target = row.target if row.target is not None else f"{row.source} (stay)"
        yield f"{row.source} --{_edge_label(row)}--> {target}"
