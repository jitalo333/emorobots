"""Physical keys in, logical inputs out. No Qt anywhere in this module.

The state machine never sees a key code. It sees ``SUBJECT_KEY`` carrying a
valence, ``ADVANCE``, or ``ABORT`` — and this module is the only thing that
decides which of those a key press was. Keeping it free of Qt is what lets the
device separation, the abort window and the whole key table be asserted in CI,
where a GUI cannot go.

Three rules are load-bearing.

**The keypad modifier is the device separation.** The subject's keypad and the
researcher's keyboard are one keyboard as far as the OS is concerned, so a
valence only counts when the press carried ``KeypadModifier``. A top-row digit
that *would* have been a valence is not silently dropped: it comes back as an
:class:`IgnoredKey` with a reason, because "I pressed 2 and nothing happened"
has to be answerable from the event console rather than from the source.

**Abort needs two presses inside the window, and only time disarms it.** The
first ``ESC`` arms and returns :class:`AbortArmed` so the GUI can put a banner
up; the second inside the window returns the abort. A press after the window
has closed re-arms rather than aborting, so a forgotten first press can never
combine with an unrelated later one. No other key disarms — the researcher
pressing ``ESC`` then ``SPACE`` has not changed their mind about aborting, and
guessing that they have would be a worse failure than the banner staying up for
its two seconds.

**Every timestamp arrives from outside.** :meth:`KeyMapper.resolve` and
:meth:`InputRouter.handle` take ``at`` as a keyword with no default, because
the clock has to be read in the Qt handler that observed the press, not when
the FSM gets round to dequeuing it.

Dependency constraints: standard library plus ``emorobots.core.event_bus`` and
``emorobots.experiment`` (the key map is configuration, and the signal names
are the experiment's vocabulary). Imports no Qt, no ``ui/``, and nothing from
``acquisition/`` or ``robot/``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum

from emorobots.core.event_bus import EventBus
from emorobots.experiment.config import KeyMap
from emorobots.experiment.protocol_def import Signal

__all__ = [
    "AbortArmed",
    "AbortDisarmed",
    "Decision",
    "IgnoredKey",
    "InputRouter",
    "KeyMapError",
    "KeyMapper",
    "PhysicalKey",
    "ResearcherAction",
    "ResearcherActionKind",
    "SubjectResponse",
]

logger = logging.getLogger(__name__)

#: Prefix a configured key name carries when it must come off the numeric
#: keypad. ``config/experiment.yaml`` spells the subject's keys ``numpad_1``,
#: ``numpad_2``, ``numpad_3``.
KEYPAD_PREFIX = "numpad_"


class KeyMapError(ValueError):
    """The configured key map cannot be used as written."""


@dataclass(frozen=True)
class PhysicalKey:
    """One key press, described without reference to any GUI toolkit.

    ``name`` is the canonical, binding-independent name of the key itself —
    ``"1"``, ``"SPACE"``, ``"ESC"`` — and ``keypad`` says whether the press
    carried the numeric-keypad modifier. The Qt shim produces these; nothing
    else in the package knows what a ``QKeyEvent`` is.
    """

    name: str
    keypad: bool = False

    @property
    def config_name(self) -> str:
        """The name this press is looked up under in ``experiment.yaml``.

        A keypad press of ``1`` is ``numpad_1``; the same key on the top row is
        ``1``. The two are deliberately different strings, so a key map that
        lists only ``numpad_1`` cannot match a top-row press by accident.
        """
        return f"{KEYPAD_PREFIX}{self.name}" if self.keypad else self.name


class ResearcherActionKind(StrEnum):
    """The researcher's two controls. There are only two, by design."""

    ADVANCE = "ADVANCE"
    ABORT = "ABORT"


@dataclass(frozen=True)
class Decision:
    """What a key press turned out to mean. Base of a closed set."""


@dataclass(frozen=True)
class SubjectResponse(Decision):
    """The subject pressed a valence key on the numeric keypad."""

    valence: str
    key: str


@dataclass(frozen=True)
class ResearcherAction(Decision):
    """The researcher advanced, or completed a double-``ESC`` abort."""

    kind: ResearcherActionKind


@dataclass(frozen=True)
class AbortArmed(Decision):
    """First ``ESC``. Nothing is published; the GUI shows the banner."""

    armed_at: float
    expires_at: float

    @property
    def window_s(self) -> float:
        return self.expires_at - self.armed_at


@dataclass(frozen=True)
class AbortDisarmed(Decision):
    """The abort window closed without a second press. Clear the banner."""

    armed_at: float
    at: float


@dataclass(frozen=True)
class IgnoredKey(Decision):
    """A press that means nothing here, and why.

    ``reason`` exists so the event console can explain a press that appeared to
    do nothing — above all a top-row digit, which looks identical to the
    subject's keypad digit on every keyboard and is the one mistake this
    scheme's device separation makes easy.
    """

    key: PhysicalKey
    reason: str


class KeyMapper:
    """Resolves one press against the configured key map. Holds abort state.

    Stateful in exactly one respect: whether ``ESC`` is currently armed. That
    state is time-based and the time always comes from the caller, so a test
    crosses the window by saying so rather than by sleeping.
    """

    def __init__(self, keys: KeyMap) -> None:
        self._keys = keys
        self._armed_at: float | None = None
        self._validate()

    # -- inspection ----------------------------------------------------------

    @property
    def keys(self) -> KeyMap:
        return self._keys

    @property
    def armed_at(self) -> float | None:
        """When ``ESC`` was first pressed, or None if abort is not armed."""
        return self._armed_at

    @property
    def is_armed(self) -> bool:
        return self._armed_at is not None

    @property
    def abort_window_s(self) -> float:
        return self._keys.researcher.abort_double_press_s

    # -- resolution ----------------------------------------------------------

    def resolve(self, key: PhysicalKey, *, at: float) -> Decision:
        """Decide what one press means. ``at`` is when it was observed."""
        name = key.config_name

        if name == self._keys.researcher.abort:
            return self._resolve_abort(at)
        if name == self._keys.researcher.advance:
            return ResearcherAction(kind=ResearcherActionKind.ADVANCE)

        valence = self._keys.subject.valence_for(name)
        if valence is not None:
            if self._keys.subject.require_keypad_modifier and not key.keypad:
                # Unreachable through config_name today, since a non-keypad
                # press never produces a "numpad_" name. Kept because
                # require_keypad_modifier is configurable and a key map that
                # lists a bare digit must still be refused when it is on.
                return IgnoredKey(
                    key=key,
                    reason=(
                        f"{name!r} is a subject key but the press carried no "
                        f"keypad modifier"
                    ),
                )
            return SubjectResponse(valence=valence, key=name)

        return IgnoredKey(key=key, reason=self._explain_miss(key))

    def expire_if_due(self, now: float) -> AbortDisarmed | None:
        """Disarm ``ESC`` if its window has closed. Called from the GUI tick.

        Separate from :meth:`resolve` because the banner has to clear on its
        own: the researcher who pressed ``ESC`` once and changed their mind
        presses nothing else, so nothing else would ever ask.
        """
        armed_at = self._armed_at
        if armed_at is None:
            return None
        if now <= armed_at + self.abort_window_s:
            return None
        self._armed_at = None
        return AbortDisarmed(armed_at=armed_at, at=now)

    # -- internals -----------------------------------------------------------

    def _resolve_abort(self, at: float) -> Decision:
        armed_at = self._armed_at
        if armed_at is not None and at - armed_at <= self.abort_window_s:
            self._armed_at = None
            logger.warning(
                "Abort confirmed: second %s within %.1fs.",
                self._keys.researcher.abort,
                self.abort_window_s,
            )
            return ResearcherAction(kind=ResearcherActionKind.ABORT)

        # Either nothing was armed, or the window had already closed. A stale
        # arming must never combine with this press: re-arm from now.
        self._armed_at = at
        return AbortArmed(armed_at=at, expires_at=at + self.abort_window_s)

    def _explain_miss(self, key: PhysicalKey) -> str:
        """Why this press did nothing, in terms a researcher can act on."""
        if (
            not key.keypad
            and self._keys.subject.valence_for(f"{KEYPAD_PREFIX}{key.name}") is not None
        ):
            return (
                f"{key.name!r} came from the main keyboard, not the numeric "
                f"keypad. Subject keys only count with the keypad modifier."
            )
        return f"{key.config_name!r} is not mapped to anything"

    def _validate(self) -> None:
        """Refuse a key map where one press could mean two things.

        Cheap to check once, and impossible to reason about later: a key that
        is both the researcher's advance and a subject valence would resolve by
        whichever branch this module happens to test first.
        """
        researcher = {
            self._keys.researcher.advance,
            self._keys.researcher.abort,
        }
        if self._keys.researcher.advance == self._keys.researcher.abort:
            raise KeyMapError(
                f"advance and abort are both bound to "
                f"{self._keys.researcher.advance!r}; they must differ."
            )
        clash = sorted(researcher & set(self._keys.subject.valences))
        if clash:
            raise KeyMapError(
                f"{clash} is bound to both a researcher control and a subject "
                f"valence. One key must mean one thing."
            )


class InputRouter:
    """Publishes what a :class:`KeyMapper` decided onto the event bus.

    The FSM's whole view of the input layer is what arrives here: a
    ``SUBJECT_KEY`` with a valence, an ``ADVANCE``, or an ``ABORT``. Arming the
    abort publishes nothing at all — a banner is a GUI state, not a session
    event, and a first ``ESC`` that the researcher thinks better of must leave
    no trace in the marker stream.

    ``at`` is threaded straight through to
    :meth:`~emorobots.core.event_bus.EventBus.publish_signal`, which has no
    default for it. The press is stamped where it was observed.
    """

    #: What the FSM is told when a double ``ESC`` completes. Recorded verbatim
    #: in ``events.jsonl`` and in the abort marker.
    ABORT_REASON = "researcher abort (double ESC)"

    def __init__(
        self,
        bus: EventBus,
        mapper: KeyMapper,
        *,
        subject_source: str = "subject",
        researcher_source: str = "researcher",
    ) -> None:
        self._bus = bus
        self._mapper = mapper
        self._subject_source = subject_source
        self._researcher_source = researcher_source
        self.published_count = 0
        self.ignored_count = 0

    @property
    def mapper(self) -> KeyMapper:
        return self._mapper

    def handle(self, key: PhysicalKey, *, at: float) -> Decision:
        """Resolve one press and publish whatever it turned out to mean."""
        decision = self._mapper.resolve(key, at=at)

        if isinstance(decision, SubjectResponse):
            self._bus.publish_signal(
                Signal.SUBJECT_KEY.value,
                at=at,
                source=self._subject_source,
                payload={"valence": decision.valence, "key": decision.key},
            )
            self.published_count += 1
        elif isinstance(decision, ResearcherAction):
            if decision.kind is ResearcherActionKind.ADVANCE:
                self._bus.publish_signal(
                    Signal.ADVANCE.value, at=at, source=self._researcher_source
                )
            else:
                self._bus.publish_signal(
                    Signal.ABORT.value,
                    at=at,
                    source=self._researcher_source,
                    payload={"reason": self.ABORT_REASON},
                )
            self.published_count += 1
        elif isinstance(decision, IgnoredKey):
            self.ignored_count += 1
            logger.info("Ignoring key press: %s", decision.reason)

        return decision

    def tick(self, now: float) -> AbortDisarmed | None:
        """Let the abort window expire. Safe to call on every drain tick."""
        return self._mapper.expire_if_due(now)
