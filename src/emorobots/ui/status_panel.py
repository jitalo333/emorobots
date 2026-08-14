"""The panel the researcher reads without looking at the screen.

The design constraint is unusual and it drives everything here: during a
session the researcher is watching the subject, not this. So the state name is
set in a very large font, the alarm is a change of colour across the whole
panel rather than an icon, and every number that is only sometimes interesting
is small and off to one side.

It renders a :class:`~emorobots.ui.session_bridge.StatusSnapshot` and decides
nothing. Whether the state has been waiting too long, how old the last robot
event is, what the round trip measured — all of that is computed in
:mod:`emorobots.ui.session_bridge`, which is tested in CI. If a number is wrong
on the screen it is wrong there, not here.

The alarm is recomputed on every repaint rather than latched from the state
machine's one-shot ``STATE_WAIT_WARNING``. The machine emits that warning once
per state entry, which is right for an event log and wrong for a display: the
elapsed time has to keep counting up for as long as the stall lasts, and a
researcher who looked away for a minute has to find the alarm still on when
they look back.

Dependency constraints: ``PySide6`` plus this package's pure modules.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from emorobots.ui.config import FontConfig
from emorobots.ui.session_bridge import StatusSnapshot

__all__ = ["StatusPanel"]

logger = logging.getLogger(__name__)

_CALM_BACKGROUND = "#1e1e1e"
_ALARM_BACKGROUND = "#a01010"
_DONE_BACKGROUND = "#14401c"
_BANNER_BACKGROUND = "#c07000"

_LABEL_COLOR = "#9a9a9a"
_VALUE_COLOR = "#f0f0f0"
_GOOD_COLOR = "#5fd75f"
_WARN_COLOR = "#ffb000"
_BAD_COLOR = "#ff6060"


class _Tile(QWidget):
    """One caption and one value. The caption is small; the value is not."""

    def __init__(self, caption: str, fonts: FontConfig, *, tooltip: str = "") -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 4, 10, 4)
        layout.setSpacing(0)

        self._caption = QLabel(caption.upper())
        self._caption.setStyleSheet(
            f"color: {_LABEL_COLOR}; font-size: {fonts.label_pt}pt; "
            f"letter-spacing: 1px;"
        )
        self._value = QLabel("—")
        self._value.setStyleSheet(
            f"color: {_VALUE_COLOR}; font-size: {fonts.value_pt}pt; font-weight: 600;"
        )
        layout.addWidget(self._caption)
        layout.addWidget(self._value)
        if tooltip:
            self.setToolTip(tooltip)

    def set(
        self, text: str, colour: str = _VALUE_COLOR, *, pt: int | None = None
    ) -> None:
        self._value.setText(text)
        size = "" if pt is None else f"font-size: {pt}pt;"
        self._value.setStyleSheet(
            f"color: {colour}; font-weight: 600; {size}"
        )


class StatusPanel(QFrame):
    """State, trial, last event, latency, recording, focus and loop jitter."""

    def __init__(self, fonts: FontConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._fonts = fonts
        self._background = _CALM_BACKGROUND
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # The double-ESC confirmation. Hidden until armed, and the only thing
        # in this window allowed above the state name.
        self._banner = QLabel("")
        self._banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._banner.setStyleSheet(
            f"background: {_BANNER_BACKGROUND}; color: #000000; font-weight: 800; "
            f"font-size: {max(fonts.value_pt, 22)}pt; padding: 6px;"
        )
        self._banner.setVisible(False)
        outer.addWidget(self._banner)

        self._state = QLabel("—")
        self._state.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._state.setStyleSheet(
            f"color: {_VALUE_COLOR}; font-size: {fonts.state_pt}pt; font-weight: 800; "
            f"letter-spacing: 2px; padding: 6px 0 0 0;"
        )
        outer.addWidget(self._state)

        self._alarm = QLabel("")
        self._alarm.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._alarm.setStyleSheet(
            f"color: {_VALUE_COLOR}; font-size: {max(fonts.value_pt, 16)}pt; "
            f"padding-bottom: 4px;"
        )
        self._alarm.setVisible(False)
        outer.addWidget(self._alarm)

        grid = QGridLayout()
        grid.setContentsMargins(6, 0, 6, 6)
        grid.setSpacing(2)
        self._tiles = {
            "trial": _Tile("trial", fonts),
            "event": _Tile(
                "last robot event",
                fonts,
                tooltip="The most recent message from the robot, and how long "
                "ago its bytes arrived on this machine.",
            ),
            "rtt": _Tile(
                "reply latency",
                fonts,
                tooltip="Time from a command being built here to its reply "
                "arriving here, both on this machine's clock. It is a full "
                "round trip and includes whatever the robot spent thinking, so "
                "it is not network latency.",
            ),
            "recording": _Tile("recording", fonts),
            "keys": _Tile(
                "keyboard",
                fonts,
                tooltip="Key presses only reach the session while this window "
                "is focused. If this is red, the subject's keypad is doing "
                "nothing.",
            ),
            "loop": _Tile(
                "loop jitter",
                fonts,
                tooltip="Drain-loop period: median and worst over the recent "
                "window, then the count of ticks that missed their slot "
                "entirely. The loop steps the state machine, so a large "
                "number here means events are being noticed late.",
            ),
        }
        for column, tile in enumerate(self._tiles.values()):
            grid.addWidget(tile, 0, column)
            grid.setColumnStretch(column, 1)
        outer.addLayout(grid)

        self._apply_background(_CALM_BACKGROUND)

    # -- rendering -----------------------------------------------------------

    def update_from(self, snapshot: StatusSnapshot) -> None:
        """Repaint from one snapshot. Called on the status timer, not the drain."""
        self._state.setText(snapshot.state or "—")

        if snapshot.terminal:
            background = _DONE_BACKGROUND
        elif snapshot.alarm:
            background = _ALARM_BACKGROUND
        else:
            background = _CALM_BACKGROUND
        if background != self._background:
            self._apply_background(background)

        self._alarm.setText(snapshot.alarm_text)
        self._alarm.setVisible(bool(snapshot.alarm_text))

        armed = snapshot.abort_armed_for_s
        if armed is None:
            self._banner.setVisible(False)
        else:
            self._banner.setText(
                f"PRESS ESC AGAIN TO ABORT — {armed:.1f}s"
            )
            self._banner.setVisible(True)

        self._tiles["trial"].set(snapshot.trial_label)
        self._render_event(snapshot)
        self._render_rtt(snapshot)
        self._render_recording(snapshot)
        self._tiles["keys"].set(
            "ACTIVE" if snapshot.focused else "NOT FOCUSED",
            _GOOD_COLOR if snapshot.focused else _BAD_COLOR,
        )
        self._render_loop(snapshot)

    def _render_event(self, snapshot: StatusSnapshot) -> None:
        if snapshot.last_event is None:
            self._tiles["event"].set("none yet", _LABEL_COLOR)
            return
        age = snapshot.last_event_age_s or 0.0
        self._tiles["event"].set(f"{snapshot.last_event}  {age:.1f}s ago")

    def _render_rtt(self, snapshot: StatusSnapshot) -> None:
        if snapshot.rtt_s is None:
            self._tiles["rtt"].set("not measured", _LABEL_COLOR)
            return
        median = snapshot.rtt_median_s
        text = f"{snapshot.rtt_s * 1000:.0f} ms"
        if median is not None:
            text += f"  (med {median * 1000:.0f})"
        self._tiles["rtt"].set(text)

    def _render_recording(self, snapshot: StatusSnapshot) -> None:
        if snapshot.recording_stalled:
            self._tiles["recording"].set("● STALLED", _WARN_COLOR)
        elif snapshot.recording:
            self._tiles["recording"].set("● REC", _GOOD_COLOR)
        else:
            self._tiles["recording"].set("○ idle", _LABEL_COLOR)

    def _render_loop(self, snapshot: StatusSnapshot) -> None:
        drain = snapshot.drain
        colour = _VALUE_COLOR if drain.late_fraction < 0.01 else _WARN_COLOR
        self._tiles["loop"].set(
            f"{drain.recent_p50_s * 1000:.0f} / "
            f"{drain.recent_p99_s * 1000:.0f} ms  late {drain.late_ticks}",
            colour,
            pt=max(12, self._fonts.value_pt - 6),
        )

    def _apply_background(self, colour: str) -> None:
        self._background = colour
        self.setStyleSheet(f"StatusPanel {{ background: {colour}; }}")
