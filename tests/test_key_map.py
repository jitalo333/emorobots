"""The input layer's decisions, asserted without a GUI.

Everything here would otherwise need a person pressing keys. It does not,
because ``inputs/key_map.py`` holds all of the policy and none of the Qt: the
device separation, the abort window and the key table are decided there, and
what is left in ``qt_key_source.py`` is a translation with no branches worth
testing.

The abort window in particular is tested by *saying* what time it is. A test
that slept for two seconds would be slow, flaky on a loaded machine, and would
still not prove the boundary.
"""

from __future__ import annotations

import pytest

from emorobots.core.event_bus import EventBus
from emorobots.experiment.config import (
    KeyMap,
    ResearcherKeyMap,
    SubjectKeyMap,
    load_experiment_config,
)
from emorobots.inputs.key_map import (
    AbortArmed,
    AbortDisarmed,
    IgnoredKey,
    InputRouter,
    KeyMapError,
    KeyMapper,
    PhysicalKey,
    ResearcherAction,
    ResearcherActionKind,
    SubjectResponse,
)

WINDOW_S = 2.0


def make_keys(**overrides: object) -> KeyMap:
    """The shipped key map, so the tests track config/experiment.yaml."""
    subject = SubjectKeyMap(
        valences={
            "numpad_1": "negative",
            "numpad_2": "neutral",
            "numpad_3": "positive",
        },
        require_keypad_modifier=True,
    )
    researcher = ResearcherKeyMap(
        advance="SPACE", abort="ESC", abort_double_press_s=WINDOW_S
    )
    return KeyMap(
        subject=overrides.get("subject", subject),  # type: ignore[arg-type]
        researcher=overrides.get("researcher", researcher),  # type: ignore[arg-type]
    )


@pytest.fixture
def mapper() -> KeyMapper:
    return KeyMapper(make_keys())


# -- the shipped configuration -----------------------------------------------


def test_the_shipped_config_is_the_map_these_tests_assume():
    """A key map change in YAML must not silently pass a suite that assumes it."""
    config = load_experiment_config("config/experiment.yaml", local=False)

    assert config.keys.subject.require_keypad_modifier is True
    assert dict(config.keys.subject.valences) == {
        "numpad_1": "negative",
        "numpad_2": "neutral",
        "numpad_3": "positive",
    }
    assert config.keys.researcher.advance == "SPACE"
    assert config.keys.researcher.abort == "ESC"
    assert config.keys.researcher.abort_double_press_s == WINDOW_S


# -- device separation --------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "valence"),
    [("1", "negative"), ("2", "neutral"), ("3", "positive")],
)
def test_keypad_digits_are_subject_responses(mapper: KeyMapper, name, valence):
    decision = mapper.resolve(PhysicalKey(name, keypad=True), at=0.0)

    assert decision == SubjectResponse(valence=valence, key=f"numpad_{name}")


@pytest.mark.parametrize("name", ["1", "2", "3"])
def test_top_row_digits_are_not_subject_responses(mapper: KeyMapper, name):
    """The whole of the device separation, and the one thing it must get right.

    The subject's keypad and the researcher's keyboard are one keyboard to the
    OS. Only ``KeypadModifier`` tells them apart, so a digit without it is not
    the subject.
    """
    decision = mapper.resolve(PhysicalKey(name, keypad=False), at=0.0)

    assert isinstance(decision, IgnoredKey)
    assert "keypad" in decision.reason


def test_an_ignored_top_row_digit_explains_itself(mapper: KeyMapper):
    """"I pressed 2 and nothing happened" has to be answerable on screen."""
    decision = mapper.resolve(PhysicalKey("2", keypad=False), at=0.0)

    assert isinstance(decision, IgnoredKey)
    assert "main keyboard" in decision.reason
    assert "numeric keypad" in decision.reason


def test_an_unmapped_key_is_ignored_and_never_raises(mapper: KeyMapper):
    decision = mapper.resolve(PhysicalKey("Q"), at=0.0)

    assert isinstance(decision, IgnoredKey)


def test_space_advances(mapper: KeyMapper):
    decision = mapper.resolve(PhysicalKey("SPACE"), at=0.0)

    assert decision == ResearcherAction(kind=ResearcherActionKind.ADVANCE)


# -- the abort window ---------------------------------------------------------


def test_one_escape_arms_and_does_not_abort(mapper: KeyMapper):
    decision = mapper.resolve(PhysicalKey("ESC"), at=100.0)

    assert decision == AbortArmed(armed_at=100.0, expires_at=100.0 + WINDOW_S)
    assert mapper.is_armed


def test_two_escapes_inside_the_window_abort(mapper: KeyMapper):
    mapper.resolve(PhysicalKey("ESC"), at=100.0)

    decision = mapper.resolve(PhysicalKey("ESC"), at=101.9)

    assert decision == ResearcherAction(kind=ResearcherActionKind.ABORT)
    assert not mapper.is_armed


def test_the_window_boundary_is_inclusive(mapper: KeyMapper):
    mapper.resolve(PhysicalKey("ESC"), at=100.0)

    assert mapper.resolve(PhysicalKey("ESC"), at=100.0 + WINDOW_S) == ResearcherAction(
        kind=ResearcherActionKind.ABORT
    )


def test_a_second_escape_after_the_window_rearms_rather_than_aborting(
    mapper: KeyMapper,
):
    """A forgotten press must never combine with an unrelated later one."""
    mapper.resolve(PhysicalKey("ESC"), at=100.0)

    decision = mapper.resolve(PhysicalKey("ESC"), at=100.0 + WINDOW_S + 0.001)

    assert isinstance(decision, AbortArmed)
    assert decision.armed_at == pytest.approx(102.001)


def test_two_escapes_sharing_one_timestamp_abort(mapper: KeyMapper):
    """Equal stamps are ordinary traffic, and these are two real presses.

    Arrival stamps are non-decreasing rather than strictly increasing, so no
    assertion anywhere may require two inputs to differ in time. Auto-repeat is
    what a held key produces, and the Qt shim drops that before it gets here.
    """
    mapper.resolve(PhysicalKey("ESC"), at=100.0)

    assert mapper.resolve(PhysicalKey("ESC"), at=100.0) == ResearcherAction(
        kind=ResearcherActionKind.ABORT
    )


def test_the_banner_clears_when_the_window_expires(mapper: KeyMapper):
    mapper.resolve(PhysicalKey("ESC"), at=100.0)

    assert mapper.expire_if_due(101.5) is None
    assert mapper.expire_if_due(102.5) == AbortDisarmed(armed_at=100.0, at=102.5)
    assert not mapper.is_armed
    assert mapper.expire_if_due(103.0) is None


def test_expiring_when_nothing_is_armed_is_a_no_op(mapper: KeyMapper):
    assert mapper.expire_if_due(9999.0) is None


def test_another_key_does_not_disarm_the_abort(mapper: KeyMapper):
    """Only time disarms. Pressing SPACE is not changing your mind about ESC."""
    mapper.resolve(PhysicalKey("ESC"), at=100.0)
    mapper.resolve(PhysicalKey("SPACE"), at=100.5)
    mapper.resolve(PhysicalKey("2", keypad=True), at=100.7)

    assert mapper.resolve(PhysicalKey("ESC"), at=101.0) == ResearcherAction(
        kind=ResearcherActionKind.ABORT
    )


# -- refusing an unusable map -------------------------------------------------


def test_a_key_bound_to_two_meanings_is_refused():
    keys = make_keys(
        subject=SubjectKeyMap(
            valences={"SPACE": "neutral"}, require_keypad_modifier=False
        )
    )

    with pytest.raises(KeyMapError, match="one thing"):
        KeyMapper(keys)


def test_advance_and_abort_may_not_be_the_same_key():
    keys = make_keys(
        researcher=ResearcherKeyMap(
            advance="ESC", abort="ESC", abort_double_press_s=WINDOW_S
        )
    )

    with pytest.raises(KeyMapError, match="must differ"):
        KeyMapper(keys)


def test_a_bare_digit_is_refused_when_the_modifier_is_required():
    """``require_keypad_modifier`` outranks the key table, not the other way."""
    keys = make_keys(
        subject=SubjectKeyMap(valences={"5": "neutral"}, require_keypad_modifier=True)
    )
    mapper = KeyMapper(keys)

    decision = mapper.resolve(PhysicalKey("5", keypad=False), at=0.0)

    assert isinstance(decision, IgnoredKey)


# -- what reaches the state machine -------------------------------------------


@pytest.fixture
def routed() -> tuple[InputRouter, EventBus]:
    bus = EventBus()
    return InputRouter(bus, KeyMapper(make_keys())), bus


def test_the_fsm_sees_a_valence_and_never_a_key_code(routed):
    router, bus = routed

    router.handle(PhysicalKey("3", keypad=True), at=500.25)

    (arrival,) = bus.drain()
    assert arrival.name == "SUBJECT_KEY"
    assert arrival.source == "subject"
    assert dict(arrival.payload) == {"valence": "positive", "key": "numpad_3"}
    assert arrival.received_at == 500.25


def test_the_press_keeps_the_timestamp_it_was_observed_with(routed):
    """The stamp comes from the caller, which is the Qt handler that saw it.

    ``publish_signal`` has no default for ``at`` precisely so a key cannot be
    stamped when the FSM dequeues it. This is the assertion that the input
    layer honours that.
    """
    router, bus = routed

    router.handle(PhysicalKey("SPACE"), at=1234.5)

    (arrival,) = bus.drain()
    assert arrival.received_at == 1234.5


def test_advance_publishes_advance(routed):
    router, bus = routed

    router.handle(PhysicalKey("SPACE"), at=1.0)

    (arrival,) = bus.drain()
    assert arrival.name == "ADVANCE"
    assert arrival.source == "researcher"


def test_arming_the_abort_publishes_nothing(routed):
    """A first ESC the researcher thinks better of leaves no trace at all.

    Not in events.jsonl and not in the marker stream: the banner is a GUI
    state, and a session must not record a decision nobody took.
    """
    router, bus = routed

    router.handle(PhysicalKey("ESC"), at=1.0)

    assert bus.drain() == []
    assert bus.published_count == 0


def test_the_second_escape_publishes_abort_with_a_reason(routed):
    router, bus = routed
    router.handle(PhysicalKey("ESC"), at=1.0)

    router.handle(PhysicalKey("ESC"), at=1.5)

    (arrival,) = bus.drain()
    assert arrival.name == "ABORT"
    assert arrival.source == "researcher"
    assert arrival.payload["reason"] == InputRouter.ABORT_REASON


def test_an_ignored_key_publishes_nothing_but_is_counted(routed):
    router, bus = routed

    router.handle(PhysicalKey("1", keypad=False), at=1.0)

    assert bus.drain() == []
    assert router.ignored_count == 1
    assert router.published_count == 0


def test_the_router_expires_the_window_on_its_tick(routed):
    router, _ = routed
    router.handle(PhysicalKey("ESC"), at=10.0)

    assert router.tick(11.0) is None
    assert isinstance(router.tick(13.0), AbortDisarmed)
