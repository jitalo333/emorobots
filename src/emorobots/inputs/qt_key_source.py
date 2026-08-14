"""The Qt half of the input layer: one ``QKeyEvent`` in, one stamped press out.

Deliberately thin. Everything that could be wrong in an interesting way — what
a key means, whether the keypad modifier was required, whether two ``ESC``
presses fell inside the window — lives in :mod:`emorobots.inputs.key_map`,
which has no Qt in it and is unit-tested in CI. What is left here is the
translation, and it holds three properties that only Qt code can get wrong.

**The clock is read on the first statement of the handler.** That reading is
the press's timestamp all the way to ``events.jsonl`` and the marker stream.
Letting the FSM stamp it at dequeue time would put every key press up to a
drain tick late, jittered, and inconsistent between the log and the XDF.

**Auto-repeat is dropped.** A held-down ``ESC`` produces a stream of key events
milliseconds apart, and two of those inside a two-second window is an abort.
Holding a key is not pressing it twice, so ``isAutoRepeat()`` presses never
reach the mapper at all.

**Mapped keys are consumed.** This installs as an application-wide event
filter, so a focused control cannot swallow a subject's answer, and ``SPACE``
cannot toggle whatever widget happens to have focus instead of advancing the
session. Unmapped keys are passed through untouched, so the window manager's
own shortcuts keep working.

Dependency constraints: ``PySide6`` plus :mod:`emorobots.inputs.key_map`.
Imports nothing from ``ui/``: a key source is not a widget, and the GUI
connects to its signals rather than the other way round.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QKeyEvent

from emorobots.inputs.key_map import (
    AbortArmed,
    AbortDisarmed,
    Decision,
    IgnoredKey,
    InputRouter,
    PhysicalKey,
    ResearcherAction,
    ResearcherActionKind,
    SubjectResponse,
)

__all__ = ["QtKeySource", "canonical_key_name"]

logger = logging.getLogger(__name__)

#: Qt key codes whose canonical name is not simply their character. ``SPACE``
#: and ``ESC`` are the two the researcher uses, and neither has a keypad
#: variant — which is exactly why the resolved design chose them.
_NAMED_KEYS: dict[Qt.Key, str] = {
    Qt.Key.Key_Space: "SPACE",
    Qt.Key.Key_Escape: "ESC",
    Qt.Key.Key_Return: "ENTER",
    Qt.Key.Key_Enter: "ENTER",
    Qt.Key.Key_Tab: "TAB",
    Qt.Key.Key_Backspace: "BACKSPACE",
}


def canonical_key_name(key_code: int, text: str) -> str:
    """The binding-independent name of a Qt key code.

    Digits come back as ``"1"`` whether they were typed on the top row or the
    keypad; the modifier, not the code, is what separates the two devices, and
    Qt reports the same ``Key_1`` for both.
    """
    try:
        named = _NAMED_KEYS.get(Qt.Key(key_code))
    except ValueError:  # a key code outside the enum, e.g. a vendor key
        named = None
    if named is not None:
        return named
    if Qt.Key.Key_0 <= key_code <= Qt.Key.Key_9:
        return chr(ord("0") + key_code - int(Qt.Key.Key_0))
    stripped = text.strip()
    if stripped:
        return stripped.upper()
    return f"KEY_{key_code}"


class QtKeySource(QObject):
    """An application-wide key filter that feeds an :class:`InputRouter`.

    Install it with ``app.installEventFilter(source)`` so the press reaches the
    session no matter which widget has focus. The signals exist for the banner
    and the event console; the FSM hears nothing through them, only through the
    bus the router publishes to.
    """

    #: First ``ESC``: show the confirmation banner. Carries the deadline.
    abort_armed = Signal(float)
    #: The window closed, or the abort completed. Clear the banner.
    abort_cleared = Signal()
    #: A press that did nothing, with the reason to show the researcher.
    key_ignored = Signal(str)
    #: A press that reached the FSM, named as the log will name it.
    input_published = Signal(str)

    def __init__(
        self,
        router: InputRouter,
        now: Callable[[], float],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._router = router
        self._now = now
        self.auto_repeat_count = 0

    @property
    def router(self) -> InputRouter:
        return self._router

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        """Consume mapped key presses; pass everything else through."""
        if event.type() is not QEvent.Type.KeyPress:
            return super().eventFilter(watched, event)
        if not isinstance(event, QKeyEvent):  # pragma: no cover - Qt guarantees it
            return super().eventFilter(watched, event)
        return self.handle_key_event(event)

    def handle_key_event(self, event: QKeyEvent) -> bool:
        """Stamp, translate and route one press. Returns whether it was ours."""
        # First statement, before anything else can cost time. This value is
        # the press's timestamp everywhere downstream.
        received_at = self._now()

        if event.isAutoRepeat():
            # Holding a key is one press, not many. Two auto-repeats inside the
            # abort window would otherwise abort a session by leaning on ESC.
            self.auto_repeat_count += 1
            return False

        key = PhysicalKey(
            name=canonical_key_name(event.key(), event.text()),
            keypad=bool(event.modifiers() & Qt.KeyboardModifier.KeypadModifier),
        )
        decision = self._router.handle(key, at=received_at)
        self._announce(decision)
        return not isinstance(decision, IgnoredKey)

    def tick(self, now: float) -> Decision | None:
        """Expire a stale arming. Called from the GUI's drain tick."""
        disarmed = self._router.tick(now)
        if disarmed is not None:
            self.abort_cleared.emit()
        return disarmed

    def _announce(self, decision: Decision) -> None:
        if isinstance(decision, AbortArmed):
            self.abort_armed.emit(decision.expires_at)
        elif isinstance(decision, AbortDisarmed):
            self.abort_cleared.emit()
        elif isinstance(decision, IgnoredKey):
            self.key_ignored.emit(decision.reason)
        elif isinstance(decision, SubjectResponse):
            self.input_published.emit(f"SUBJECT_KEY {decision.valence}")
        elif isinstance(decision, ResearcherAction):
            if decision.kind is ResearcherActionKind.ABORT:
                # The mapper disarmed itself when it returned the abort, so the
                # banner has to come down with it. An ADVANCE deliberately does
                # not clear it: only time disarms, and a banner that vanished
                # while a second ESC would still abort would be a lie.
                self.abort_cleared.emit()
            self.input_published.emit(decision.kind.value)
