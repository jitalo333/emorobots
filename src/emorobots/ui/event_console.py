"""The rolling event feed: what arrived, in the order it arrived.

Deliberately close to a tail of ``events.jsonl``, because that is what makes it
useful when something is wrong: the researcher reads the same names, in the
same order, that the file will contain. Nothing is summarised away and no
payload is interpreted — ``milestone_name`` in particular is printed verbatim,
since it is an opaque string and a console is not the place to start giving it
meaning.

Two properties matter for a session that runs for an hour.

**It is bounded.** ``maximumBlockCount`` discards from the top, so appending
stays cheap no matter how long the session runs. The console is a view, never
the record; the record is on disk and is complete.

**Timestamps are shown relative to the session start**, not as absolute
``local_clock()`` readings. That clock's origin is an arbitrary point in the
process's life and an absolute value from it means nothing to a person.

Dependency constraints: ``PySide6`` plus this package's pure modules.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from emorobots.ui.config import ConsoleConfig, FontConfig
from emorobots.ui.session_bridge import ObservedArrival, format_payload

__all__ = ["EventConsole"]

logger = logging.getLogger(__name__)


class EventConsole(QWidget):
    """A bounded, append-only view of everything that reached the event bus."""

    def __init__(
        self,
        config: ConsoleConfig,
        fonts: FontConfig,
        *,
        origin: float,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._origin = origin
        self._shown = 0
        self._suppressed = 0

        outer = QVBoxLayout(self)
        outer.setContentsMargins(4, 2, 4, 4)

        header = QHBoxLayout()
        header.addWidget(QLabel("Event log"))
        header.addStretch(1)

        self._signals_box = QCheckBox("show local signals")
        self._signals_box.setChecked(config.show_signals)
        self._signals_box.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._signals_box.setToolTip(
            "Key presses and recorder confirmations, alongside the robot's "
            "messages. On by default: a key press that never reached the state "
            "machine is the first thing to check when nothing happens."
        )
        header.addWidget(self._signals_box)

        self._follow_box = QCheckBox("follow")
        self._follow_box.setChecked(True)
        self._follow_box.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        header.addWidget(self._follow_box)
        outer.addLayout(header)

        self._view = QPlainTextEdit()
        self._view.setReadOnly(True)
        self._view.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._view.setMaximumBlockCount(config.max_lines)
        self._view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        font = QFont("Consolas")
        font.setPointSize(fonts.console_pt)
        self._view.setFont(font)
        outer.addWidget(self._view, stretch=1)

    @property
    def shown(self) -> int:
        return self._shown

    def append_many(self, arrivals: list[ObservedArrival]) -> None:
        """Add a batch. Called once per drain tick, so batches are usually tiny."""
        lines = [
            self._format(item)
            for item in arrivals
            if self._signals_box.isChecked() or item.is_message
        ]
        self._suppressed += len(arrivals) - len(lines)
        if not lines:
            return
        self._shown += len(lines)

        follow = self._follow_box.isChecked()
        self._view.appendPlainText("\n".join(lines))
        if follow:
            scrollbar = self._view.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())

    def note(self, text: str) -> None:
        """Add a line that did not come off the bus: a banner, a GUI notice."""
        self._view.appendPlainText(f"{'':>8}  ---  {text}")

    def _format(self, item: ObservedArrival) -> str:
        relative = item.received_at - self._origin
        marker = "" if item.delivered else "  [DROPPED: bus full]"
        payload = format_payload(item.arrival.payload)
        return (
            f"{relative:8.3f}  {item.source:<10} {item.name:<26} {payload}{marker}"
        )
