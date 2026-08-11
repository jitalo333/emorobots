"""The FSM engine, tested with a toy table that knows nothing about EEG."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from emorobots.core.event_bus import Arrival, ArrivalKind
from emorobots.core.state_machine import (
    ANY_STATE,
    State,
    StateMachine,
    TableError,
    Transition,
    TransitionRecord,
    TransitionTable,
    WaitWarning,
    describe,
    to_mermaid,
)


@dataclass
class Ctx:
    """A toy context: a trace of what ran, and one flag for the guards."""

    trace: list[str] = field(default_factory=list)
    allow: bool = True


def arrival(name: str, at: float = 100.0, **payload: object) -> Arrival:
    return Arrival(
        name=name,
        kind=ArrivalKind.SIGNAL,
        source="test",
        received_at=at,
        payload=payload,
    )


def note(label: str):
    def action(context: Ctx, item: Arrival) -> None:
        context.trace.append(label)

    return action


class Recorder:
    """A MachineObserver that keeps everything it was told."""

    def __init__(self) -> None:
        self.transitions: list[TransitionRecord] = []
        self.unhandled: list[tuple[str, str]] = []
        self.warnings: list[WaitWarning] = []

    def on_transition(self, record: TransitionRecord) -> None:
        self.transitions.append(record)

    def on_unhandled(self, item: Arrival, state: str) -> None:
        self.unhandled.append((item.name, state))

    def on_wait_warning(self, warning: WaitWarning) -> None:
        self.warnings.append(warning)


def build_table(*, warn_after_s: float | None = None) -> TransitionTable[Ctx]:
    return TransitionTable[Ctx](
        name="toy",
        initial="A",
        states=(
            State[Ctx](
                name="A",
                warn_after_s=warn_after_s,
                on_enter=note("enter-A"),
                on_exit=note("exit-A"),
            ),
            State[Ctx](name="B", on_enter=note("enter-B"), on_exit=note("exit-B")),
            State[Ctx](name="C", on_enter=note("enter-C")),
            State[Ctx](name="END", terminal=True),
        ),
        transitions=(
            Transition[Ctx](
                source="A",
                trigger="GO",
                target="B",
                guard=lambda context, item: context.allow,
                guard_label="allow",
                action=note("go-allowed"),
            ),
            Transition[Ctx](
                source="A",
                trigger="GO",
                target="C",
                guard=lambda context, item: not context.allow,
                guard_label="not allow",
                action=note("go-denied"),
            ),
            Transition[Ctx](source="A", trigger="TICK", action=note("tick")),
            Transition[Ctx](source="B", trigger="FINISH", target="END"),
            Transition[Ctx](source=ANY_STATE, trigger="PANIC", target="END"),
            Transition[Ctx](source=ANY_STATE, trigger="LOG", action=note("log")),
        ),
    )


# -- resolution --------------------------------------------------------------


def test_guards_select_between_rows_sharing_a_trigger():
    machine = StateMachine(build_table(), Ctx(allow=False), started_at=0.0)

    machine.dispatch(arrival("GO"))

    assert machine.state == "C"
    assert machine.context.trace == ["exit-A", "go-denied", "enter-C"]


def test_entry_and_exit_actions_run_around_the_transition_action():
    context = Ctx()
    machine = StateMachine(build_table(), context, started_at=0.0)

    machine.dispatch(arrival("GO"))

    assert context.trace == ["exit-A", "go-allowed", "enter-B"]


def test_an_internal_transition_runs_its_action_and_changes_nothing():
    context = Ctx()
    machine = StateMachine(build_table(), context, started_at=0.0)
    machine.dispatch(arrival("GO"))
    context.trace.clear()
    entered_at = machine.entered_at
    entries = machine.entry_count

    record = machine.dispatch(arrival("LOG", at=999.0))

    assert record is not None and record.internal
    assert machine.state == "B"
    assert machine.entered_at == entered_at
    assert machine.entry_count == entries
    assert context.trace == ["log"]  # no exit-B, no enter-B


def test_a_specific_row_wins_over_a_global_one():
    table = TransitionTable[Ctx](
        name="override",
        initial="A",
        states=(State[Ctx](name="A"), State[Ctx](name="B"), State[Ctx](name="C")),
        transitions=(
            Transition[Ctx](source="A", trigger="X", target="B"),
            Transition[Ctx](source=ANY_STATE, trigger="X", target="C"),
        ),
    )
    machine = StateMachine(table, Ctx(), started_at=0.0)

    machine.dispatch(arrival("X"))

    assert machine.state == "B"


def test_an_unmatched_arrival_is_reported_and_dropped():
    observer = Recorder()
    machine = StateMachine(build_table(), Ctx(), started_at=0.0, observer=observer)

    assert machine.dispatch(arrival("NONSENSE")) is None
    assert machine.state == "A"
    assert observer.unhandled == [("NONSENSE", "A")]


def test_the_dwell_timer_restarts_from_the_arrival_stamp_not_from_a_new_reading():
    machine = StateMachine(build_table(), Ctx(), started_at=0.0)

    machine.dispatch(arrival("GO", at=42.5))

    assert machine.entered_at == 42.5


def test_entry_count_distinguishes_two_entries_that_share_a_timestamp():
    """Equal stamps are normal, so nothing may key on them to mean "again"."""
    table = TransitionTable[Ctx](
        name="loop",
        initial="A",
        states=(State[Ctx](name="A"), State[Ctx](name="B")),
        transitions=(
            Transition[Ctx](source="A", trigger="X", target="B"),
            Transition[Ctx](source="B", trigger="Y", target="A"),
        ),
    )
    machine = StateMachine(table, Ctx(), started_at=5.0)

    machine.dispatch(arrival("X", at=5.0))
    machine.dispatch(arrival("Y", at=5.0))

    assert machine.state == "A"
    assert machine.entered_at == 5.0
    assert machine.entry_count == 2


# -- terminal states ---------------------------------------------------------


def test_a_global_targeted_row_does_not_fire_in_a_terminal_state():
    machine = StateMachine(build_table(), Ctx(), started_at=0.0)
    machine.dispatch(arrival("PANIC"))
    assert machine.state == "END" and machine.is_terminal

    assert machine.dispatch(arrival("PANIC")) is None
    assert machine.state == "END"


def test_a_global_internal_row_still_fires_in_a_terminal_state():
    """A late confirmation must still be recordable after the session closed."""
    context = Ctx()
    machine = StateMachine(build_table(), context, started_at=0.0)
    machine.dispatch(arrival("PANIC"))
    context.trace.clear()

    record = machine.dispatch(arrival("LOG"))

    assert record is not None and record.internal
    assert context.trace == ["log"]


# -- soft timeouts -----------------------------------------------------------


def test_a_wait_warning_fires_and_does_not_change_the_state():
    """The whole of Consequence 1: report, keep waiting, never transition."""
    observer = Recorder()
    machine = StateMachine(
        build_table(warn_after_s=5.0), Ctx(), started_at=100.0, observer=observer
    )

    assert machine.check_wait_warning(104.9) is None
    warning = machine.check_wait_warning(107.5)

    assert warning is not None
    assert (warning.state, warning.warn_after_s) == ("A", 5.0)
    assert warning.elapsed_s == pytest.approx(7.5)
    assert machine.state == "A"
    assert machine.entry_count == 0
    assert observer.transitions == []
    assert observer.warnings == [warning]


def test_a_wait_warning_fires_once_per_state_entry():
    machine = StateMachine(build_table(warn_after_s=5.0), Ctx(), started_at=100.0)

    assert machine.check_wait_warning(200.0) is not None
    assert machine.check_wait_warning(300.0) is None
    assert machine.check_wait_warning(1e6) is None


def test_a_state_re_entered_gets_its_warning_again():
    table = TransitionTable[Ctx](
        name="revisit",
        initial="A",
        states=(State[Ctx](name="A", warn_after_s=1.0), State[Ctx](name="B")),
        transitions=(
            Transition[Ctx](source="A", trigger="X", target="B"),
            Transition[Ctx](source="B", trigger="Y", target="A"),
        ),
    )
    machine = StateMachine(table, Ctx(), started_at=0.0)
    assert machine.check_wait_warning(10.0) is not None

    machine.dispatch(arrival("X", at=11.0))
    machine.dispatch(arrival("Y", at=12.0))

    assert machine.check_wait_warning(20.0) is not None


def test_a_state_with_no_threshold_never_warns():
    machine = StateMachine(build_table(warn_after_s=None), Ctx(), started_at=0.0)

    assert machine.check_wait_warning(1e9) is None


def test_no_trigger_in_the_table_is_time_based():
    """There is no timeout trigger, so no row can be fired by time passing."""
    table = build_table(warn_after_s=1.0)

    assert not any(
        "TIMEOUT" in trigger or "EXPIRE" in trigger for trigger in table.triggers
    )


# -- validation --------------------------------------------------------------


def test_an_unknown_target_is_refused():
    with pytest.raises(TableError, match="unknown target state"):
        TransitionTable[Ctx](
            name="broken",
            initial="A",
            states=(State[Ctx](name="A"),),
            transitions=(Transition[Ctx](source="A", trigger="X", target="Z"),),
        )


def test_an_unknown_initial_state_is_refused():
    with pytest.raises(TableError, match="initial state"):
        TransitionTable[Ctx](
            name="broken", initial="Z", states=(State[Ctx](name="A"),), transitions=()
        )


def test_duplicate_states_are_refused():
    with pytest.raises(TableError, match="duplicate"):
        TransitionTable[Ctx](
            name="broken",
            initial="A",
            states=(State[Ctx](name="A"), State[Ctx](name="A")),
            transitions=(),
        )


def test_leaving_a_terminal_state_is_refused():
    with pytest.raises(TableError, match="terminal"):
        TransitionTable[Ctx](
            name="broken",
            initial="A",
            states=(State[Ctx](name="A", terminal=True), State[Ctx](name="B")),
            transitions=(Transition[Ctx](source="A", trigger="X", target="B"),),
        )


# -- introspection -----------------------------------------------------------


def test_mermaid_renders_every_row_and_marks_the_terminal_state():
    diagram = to_mermaid(build_table(warn_after_s=5.0))

    assert diagram.startswith("stateDiagram-v2")
    assert "[*] --> A" in diagram
    assert "A --> B: GO [allow]" in diagram
    assert "A --> A: TICK [stay]" in diagram
    assert 'state "A (warn 5s)" as A' in diagram
    assert "ANY_STATE --> END: PANIC" in diagram
    assert "END --> [*]" in diagram


def test_mermaid_edge_labels_never_contain_a_raw_colon():
    table = TransitionTable[Ctx](
        name="colon",
        initial="A",
        states=(State[Ctx](name="A"),),
        transitions=(
            Transition[Ctx](source="A", trigger="X", action_label="send a:b"),
        ),
    )

    line = next(row for row in to_mermaid(table).splitlines() if "A --> A" in row)

    assert line.count(":") == 1  # only the one Mermaid uses to start the label


def test_describe_lists_one_line_per_row():
    lines = list(describe(build_table()))

    assert len(lines) == len(build_table().transitions)
    assert "A --GO [allow]--> B" in lines
