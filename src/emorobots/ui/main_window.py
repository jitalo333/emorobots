"""The researcher's window: three widgets, two timers, one session.

This is where the concurrency model becomes real code. There are exactly two
timers and they are independent:

* **5 ms — the drain loop.** Pumps the transport, drains the bus, steps the
  state machine, expires the abort arming. It calls
  :meth:`~emorobots.experiment.runner.HeadlessRunner.step` with
  ``poll_timeout=0.0``: under a ``QTimer`` the timer is the pacing, and a
  blocking wait of one tick on a timer of the same period would spend the whole
  main thread waiting. Nothing on this timer blocks, and nothing hardware-facing
  is called from it.
* **30 ms — the EEG viewer.** Owned by :class:`~emorobots.ui.eeg_view.EEGView`
  and started by it. Neither timer waits for the other; a viewer that falls
  behind cannot delay an event, and a busy drain tick cannot drop a frame
  beyond its own duration.

Both are ``PreciseTimer``. Windows' default timer resolution is about 15 ms, so
a 5 ms ``QTimer`` left at ``CoarseTimer`` would quietly run at a third of its
nominal rate — and the jitter counter would faithfully report it, which is not
the same as it not happening.

A third period exists but is not a loop: the status panel repaints on its own
100 ms timer, because it is for a human and repainting it two hundred times a
second would cost more than the loop it reports on.

**Closing the window is an abort, not an exit.** While a session is running the
close is refused, ``ABORT`` is published, and the window closes itself once the
recorder has confirmed its flush. A recording truncated by a stray click on a
title bar is exactly the loss the abort path exists to prevent.

Dependency constraints: ``PySide6`` plus ``core/``, ``experiment/``,
``inputs/`` and this package. Imports nothing from ``acquisition/`` — the EEG
inlet arrives as an injected :class:`EEGAttachment`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QMainWindow, QSplitter, QVBoxLayout, QWidget

from emorobots.experiment.protocol_def import Signal
from emorobots.experiment.runner import HeadlessRunner
from emorobots.inputs.qt_key_source import QtKeySource
from emorobots.ui.config import UiConfig
from emorobots.ui.eeg_view import EEGView, SampleSource
from emorobots.ui.event_console import EventConsole
from emorobots.ui.metrics import IntervalMeter
from emorobots.ui.session_bridge import (
    ObservingEventBus,
    ReplyLatencyTracker,
    SessionMonitor,
)
from emorobots.ui.status_panel import StatusPanel

__all__ = ["EEGAttachment", "MainWindow"]

logger = logging.getLogger(__name__)

#: Name of the file the window writes beside the session's own outputs. Covered
#: by the session directory, which lives under ``output.root`` and is already
#: gitignored through ``data/``.
METRICS_NAME = "ui_metrics.json"

#: How long the window keeps draining after a close-triggered abort before it
#: gives up and closes anyway. The same bound, and the same reasoning, as the
#: headless runner's Ctrl-C path: ``request_stop`` always ends in
#: ``RECORDING_STOPPED``, so this drains rather than hangs, and the bound only
#: stops a broken recorder from holding the window open forever.
_CLOSE_ABORT_BUDGET_S = 30.0


@dataclass(frozen=True)
class EEGAttachment:
    """An already-resolved EEG stream, or the reason there is not one.

    Built by the composition root, which is the only place allowed to know
    about ``acquisition/lsl_discovery``. A ``source`` of ``None`` is a normal
    outcome and not a failure: the viewer says why and the session runs.
    """

    source: SampleSource | None = None
    channel_labels: tuple[str, ...] = ()
    nominal_srate: float = 0.0
    stream_name: str = ""
    unavailable_reason: str = ""

    @classmethod
    def unavailable(cls, reason: str) -> EEGAttachment:
        return cls(unavailable_reason=reason)


@dataclass
class _Phase:
    """Where the window is in the session's life."""

    running: bool = True
    draining_until: float | None = None
    closed: bool = False
    close_requested_at: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class MainWindow(QMainWindow):
    """Status panel, EEG viewer and event console over one running session."""

    def __init__(
        self,
        runner: HeadlessRunner,
        config: UiConfig,
        *,
        bus: ObservingEventBus,
        latency: ReplyLatencyTracker,
        key_source: QtKeySource,
        eeg: EEGAttachment,
        now: Callable[[], float],
        close_when_done: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._runner = runner
        self._config = config
        self._bus = bus
        self._key_source = key_source
        self._now = now
        # Only ever set for an unattended soak, alongside --auto-operator.
        # A real session leaves its final screen up: the researcher has just
        # been watching the subject, and DONE, or the reason it is not DONE,
        # is the first thing they should see when they look back.
        self._close_when_done = close_when_done
        self._origin = now()
        self._phase = _Phase()

        # The same tracker ObservedTransport notes outbound commands into.
        # Two of them is the wiring mistake SessionMonitor now refuses to
        # make possible.
        self._monitor = SessionMonitor(
            bus=bus,
            expected_trials=runner.config.expected_trial_count,
            latency=latency,
        )
        self._drain = IntervalMeter("drain_loop", config.drain_interval_ms / 1000.0)

        self._build_ui(eeg)
        self._connect_keys()
        self._start_timers()
        self._console.note(
            f"Session {runner.session_id} — press SPACE to begin, "
            f"ESC twice within "
            f"{runner.config.keys.researcher.abort_double_press_s:g}s to abort."
        )

    # -- construction --------------------------------------------------------

    def _build_ui(self, eeg: EEGAttachment) -> None:
        window = self._config.window
        self.setWindowTitle(f"{window.title} — {self._runner.session_id}")

        self._status = StatusPanel(self._config.fonts)
        self._eeg = EEGView(
            self._config.eeg,
            source=eeg.source if self._config.eeg.enabled else None,
            channel_labels=eeg.channel_labels,
            nominal_srate=eeg.nominal_srate,
            now=self._now,
            stream_name=eeg.stream_name,
            unavailable_reason=(
                eeg.unavailable_reason
                if self._config.eeg.enabled
                else "Disabled in config/ui.yaml (eeg.enabled is false)."
            ),
        )
        self._console = EventConsole(
            self._config.console, self._config.fonts, origin=self._origin
        )

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self._eeg)
        splitter.addWidget(self._console)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 1)
        splitter.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._status)
        layout.addWidget(splitter, stretch=1)
        self.setCentralWidget(central)

        self.resize(window.width, window.height)
        if window.fullscreen:
            self.showFullScreen()

    def _connect_keys(self) -> None:
        self._key_source.abort_armed.connect(self._monitor.note_abort_armed)
        self._key_source.abort_cleared.connect(
            lambda: self._monitor.note_abort_armed(None)
        )
        self._key_source.key_ignored.connect(self._console.note)

    def _start_timers(self) -> None:
        self._drain_timer = QTimer(self)
        # Windows rounds a coarse timer to the system tick, about 15 ms. A 5 ms
        # drain loop asked for coarsely is a 15 ms one.
        self._drain_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._drain_timer.timeout.connect(self._on_drain)
        self._drain_timer.start(self._config.drain_interval_ms)

        self._status_timer = QTimer(self)
        self._status_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._status_timer.timeout.connect(self._on_status)
        self._status_timer.start(self._config.status_interval_ms)

    # -- the loops -----------------------------------------------------------

    def _on_drain(self) -> None:
        """One drain tick. Must not block; nothing here is hardware-facing."""
        now = self._now()
        self._drain.tick(now)

        if not self._phase.closed:
            # poll_timeout=0.0: the QTimer is the pacing. See the module
            # docstring and HeadlessRunner.step.
            self._runner.step(poll_timeout=0.0)
            self._key_source.tick(now)

        observed = self._monitor.poll()
        if observed:
            self._console.append_many(observed)

        machine = self._runner.machine
        state = machine.table.state(machine.state)
        self._monitor.note_state(
            machine.state,
            entered_at=machine.entered_at,
            warn_after_s=state.warn_after_s,
            terminal=state.terminal,
        )
        self._monitor.note_trial(self._runner.context.trial_index)

        self._advance_phase(now)

    def _on_status(self) -> None:
        now = self._now()
        self._monitor.note_focus(self.isActiveWindow())
        self._status.update_from(
            self._monitor.snapshot(
                now,
                drain=self._drain.summary(),
                frames=self._eeg.metrics(),
            )
        )

    # -- the session's life --------------------------------------------------

    def _advance_phase(self, now: float) -> None:
        phase = self._phase
        if phase.closed:
            return

        if phase.running and self._runner.is_done:
            # The session is over, but a late ABORTED is still worth recording.
            # It confirms something already done and is never a precondition,
            # so this window is short and its expiry is not a failure.
            phase.running = False
            phase.draining_until = now + self._runner.config.post_session_drain_s
            self._console.note(
                f"Session reached {self._runner.machine.state}. Draining for "
                f"{self._runner.config.post_session_drain_s:g}s so a late "
                f"confirmation is still recorded."
            )
            return

        if phase.draining_until is not None and now >= phase.draining_until:
            self._finish()
            return

        if (
            phase.close_requested_at is not None
            and now - phase.close_requested_at > _CLOSE_ABORT_BUDGET_S
        ):
            logger.error(
                "The recorder did not confirm a stop within %gs of the abort "
                "the window close raised. Closing anyway; check the XDF.",
                _CLOSE_ABORT_BUDGET_S,
            )
            self._finish()

    def _finish(self) -> None:
        """Close the session's files and stop driving it. Idempotent."""
        if self._phase.closed:
            return
        self._phase.closed = True
        self._phase.running = False
        self._drain_timer.stop()
        self._eeg.stop()
        self._runner.close()
        self._write_metrics()
        self._console.note(
            f"Files closed. Session written to {self._runner.session_dir}."
        )
        if self._phase.close_requested_at is not None or self._close_when_done:
            self.close()

    def _write_metrics(self) -> None:
        """Record what the two loops did, beside the session's own outputs.

        Written unconditionally rather than behind a flag: it costs a few
        kilobytes, and "the GUI felt sluggish during that session" is otherwise
        unanswerable after the fact.
        """
        report = {
            "session_id": self._runner.session_id,
            "duration_s": round(self._now() - self._origin, 3),
            "drain_loop": self._drain.summary().to_dict(),
            "eeg_view": self._eeg.to_dict(),
            "reply_latency": self._monitor.latency.to_dict(),
            "bus": {
                "published": self._bus.published_count,
                "dropped_queue_full": self._bus.dropped_count,
                "dropped_observer_overflow": self._bus.overflowed,
                "seen_by_gui": self._monitor.events_seen,
            },
            "input": {
                "published": self._key_source.router.published_count,
                "ignored": self._key_source.router.ignored_count,
                "auto_repeat_dropped": self._key_source.auto_repeat_count,
            },
            "console": {"lines_shown": self._console.shown},
        }
        path = Path(self._runner.session_dir) / METRICS_NAME
        try:
            path.write_text(
                json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except OSError:
            logger.exception("Could not write %s", path)

    # -- Qt ------------------------------------------------------------------

    def closeEvent(self, event: QCloseEvent) -> None:
        """Refuse to close a running session; abort it and close when flushed.

        The recording is the thing that cannot be recovered. A window closed
        mid-session goes through the ordinary abort — ``ABORT`` to the robot,
        ``SESSION_ABORTED`` marked, the recorder stopped and its flush
        confirmed — and the window closes itself when that is done.
        """
        if self._phase.closed:
            self._eeg.stop()
            self._status_timer.stop()
            event.accept()
            return

        event.ignore()
        if self._phase.close_requested_at is not None:
            return

        now = self._now()
        self._phase.close_requested_at = now
        self._console.note(
            "Close requested. Aborting the session and waiting for the "
            "recorder to confirm its flush; the window will close itself."
        )
        self._bus.publish_signal(
            Signal.ABORT.value,
            at=now,
            source="researcher",
            payload={"reason": "window closed"},
        )
