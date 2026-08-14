"""The scrolling multi-channel viewer, migrated from the PyQt5 prototype.

The widget itself only lays out and draws. Every number it shows is computed in
:mod:`emorobots.ui.eeg_buffer`, which has no Qt in it and is unit-tested — the
ring buffer, the ``nominal_srate == 0`` fallback, the per-channel statistics
and both display transforms. What is left here is a plot, a scale control, a
table and a timer.

Three things this is not allowed to do, and does not.

**It does not resolve its own stream.** The inlet is injected. Resolution lives
in ``acquisition/lsl_discovery.py``, which resolves by name and refuses to
choose between two amplifiers, and the composition root passes the result in.
The prototype's module-level ``STREAM_TYPE`` / ``STREAM_NAME`` constants are
gone along with everything else it configured by editing the source.

**It does not z-score by default.** Fixed gain in microvolts is what the widget
opens in, because its job is to reveal railing, DC drift, impedance problems
and dead channels, and per-window normalization destroys exactly those. The
z-score is a labelled toggle for reading morphology.

**It does not touch the session.** No timer here drives the state machine, no
call here blocks the drain loop, and nothing here can affect the recording.
This viewer is a passive LSL consumer running alongside LabRecorder, on its own
timer.

Dependency constraints: ``PySide6``, ``pyqtgraph``, ``numpy``, plus this
package's pure modules. Imports nothing from ``acquisition/``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Sequence
from typing import Any, Protocol, cast

# pyqtgraph binds to whichever Qt it finds first, and this environment still
# has PyQt5 installed for the prototypes. Set before the import below, never
# after: by then the choice has been made.
os.environ.setdefault("PYQTGRAPH_QT_LIB", "PySide6")

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from emorobots.ui.config import EEGViewConfig
from emorobots.ui.eeg_buffer import (
    BufferMode,
    ChannelStats,
    ScrollingBuffer,
    fixed_gain_traces,
    normalized_traces,
)
from emorobots.ui.metrics import IntervalMeter, IntervalSummary

__all__ = ["EEGView", "SampleSource"]

logger = logging.getLogger(__name__)

#: Vertical distance between two channels' centres, in plot units. One slot
#: per channel, and a trace is clipped to half of it, so a railing channel
#: pins against its own bounds instead of overwriting its neighbours.
CHANNEL_SPACING = 1.0

_RAIL_COLOR = QColor(200, 40, 40)
_DEAD_COLOR = QColor(190, 140, 0)
_OK_COLOR = QColor(30, 30, 30)


class SampleSource(Protocol):
    """The inlet, as this widget is allowed to see it.

    Structural, and satisfied by ``pylsl.StreamInlet`` as it stands. It is what
    lets the viewer be driven from a recorded chunk in a test, and it is why
    nothing here imports ``pylsl``.
    """

    def pull_chunk(
        self, timeout: float = 0.0, max_samples: int = 1024
    ) -> tuple[list[list[float]], list[float]]: ...


class EEGView(QWidget):
    """Scrolling per-channel EEG, in microvolts, with a quality readout.

    A ``source`` of ``None`` is not an error: the widget shows why there is no
    signal and the session runs without it. The viewer is a monitor, and the
    thing that refuses a session over a missing stream is the acquisition gate,
    which is about the recording rather than about this.
    """

    def __init__(
        self,
        config: EEGViewConfig,
        *,
        source: SampleSource | None,
        channel_labels: Sequence[str],
        nominal_srate: float,
        now: Callable[[], float],
        stream_name: str = "",
        unavailable_reason: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._source = source
        self._now = now
        self._stream_name = stream_name
        self._labels = tuple(channel_labels)
        self._nominal_srate = float(nominal_srate)

        self.frames = IntervalMeter("eeg_frames", config.refresh_ms / 1000.0)
        self._stats: ChannelStats | None = None
        self._last_rms_at = 0.0
        self._lost_reason = ""

        if source is None or not self._labels:
            self._buffer: ScrollingBuffer | None = None
            self._build_placeholder(
                unavailable_reason or "No EEG stream was attached to this session."
            )
            return

        self._buffer = ScrollingBuffer(
            len(self._labels),
            window_s=config.window_s,
            nominal_srate=self._nominal_srate,
            fallback_rate_hz=config.irregular_rate_estimate_hz,
        )
        self._scales = np.full(len(self._labels), config.default_scale_uv, dtype=float)
        self._normalize = config.normalize_by_default

        self._build_ui()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._on_frame)
        self._timer.start(config.refresh_ms)

    # -- public --------------------------------------------------------------

    @property
    def is_live(self) -> bool:
        return self._buffer is not None and not self._lost_reason

    @property
    def stats(self) -> ChannelStats | None:
        """The most recent per-channel readout, or None before the first."""
        return self._stats

    def metrics(self) -> IntervalSummary:
        """Frame-interval statistics, for the status panel and soak reports."""
        return self.frames.summary()

    def stop(self) -> None:
        """Stop pulling. Called when the window closes; idempotent."""
        timer = getattr(self, "_timer", None)
        if timer is not None:
            timer.stop()

    # -- construction --------------------------------------------------------

    def _build_placeholder(self, reason: str) -> None:
        layout = QVBoxLayout(self)
        label = QLabel(f"EEG viewer unavailable\n\n{reason}")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setWordWrap(True)
        font = QFont()
        font.setPointSize(14)
        label.setFont(font)
        label.setStyleSheet("color: #888;")
        layout.addWidget(label)

    def _build_ui(self) -> None:
        assert self._buffer is not None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(4, 4, 4, 4)
        outer.addLayout(self._build_controls())

        body = QHBoxLayout()
        body.addWidget(self._build_plot(), stretch=1)
        body.addWidget(self._build_table())
        outer.addLayout(body, stretch=1)

    def _build_controls(self) -> QHBoxLayout:
        row = QHBoxLayout()

        mode = "" if self._buffer is None else self._buffer.mode
        rate = (
            f"{self._nominal_srate:.0f} Hz"
            if mode is BufferMode.FIXED_RATE
            else f"irregular, est. {self._config.irregular_rate_estimate_hz:.0f} Hz"
        )
        self._stream_label = QLabel(
            f"{self._stream_name or 'EEG'} — {len(self._labels)} ch, {rate}"
        )
        row.addWidget(self._stream_label)

        if mode is BufferMode.TIMESTAMP_DRIVEN:
            # The prototype computed int(window * 0) here and drew nothing at
            # all. Saying so on the screen is the point of the fallback.
            warning = QLabel("⚠ no nominal rate — time axis from timestamps")
            warning.setStyleSheet("color: #b06000;")
            row.addWidget(warning)

        row.addStretch(1)

        row.addWidget(QLabel("Channel:"))
        self._channel_combo = QComboBox()
        self._channel_combo.addItem("all")
        self._channel_combo.addItems(self._labels)
        row.addWidget(self._channel_combo)

        row.addWidget(QLabel("Scale (µV full slot):"))
        self._scale_spin = QDoubleSpinBox()
        self._scale_spin.setRange(0.1, 1_000_000.0)
        self._scale_spin.setDecimals(1)
        self._scale_spin.setSingleStep(10.0)
        self._scale_spin.setValue(self._config.default_scale_uv)
        self._scale_spin.valueChanged.connect(self._on_scale_changed)
        row.addWidget(self._scale_spin)

        for text, factor in (("/2", 0.5), ("x2", 2.0)):
            button = QPushButton(text)
            button.setFixedWidth(40)
            button.clicked.connect(lambda _=False, f=factor: self._nudge_scale(f))
            row.addWidget(button)

        self._normalize_box = QCheckBox("Normalize (z-score)")
        self._normalize_box.setChecked(self._normalize)
        self._normalize_box.setToolTip(
            "Off is the default and the right setting for judging signal "
            "quality: fixed gain preserves microvolts, so a dead channel looks "
            "dead and a railing one looks railed. Normalizing rescales every "
            "channel to the same visual amplitude and hides both. The RMS "
            "table stays truthful either way."
        )
        self._normalize_box.toggled.connect(self._on_normalize_toggled)
        row.addWidget(self._normalize_box)

        self._fps_label = QLabel("— fps")
        self._fps_label.setMinimumWidth(70)
        row.addWidget(self._fps_label)

        for index in range(row.count()):
            item = row.itemAt(index)
            widget = None if item is None else item.widget()
            if widget is not None:
                # Nothing in this row may take keyboard focus: SPACE would
                # toggle a control instead of advancing the session, and a
                # spin box would eat the subject's keypad digits.
                widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return row

    def _build_plot(self) -> QWidget:
        pg.setConfigOptions(antialias=False)
        self._plot = pg.PlotWidget(background="w")
        self._plot.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._plot.showGrid(x=True, y=False, alpha=0.3)
        self._plot.setLabel("bottom", "Time (s)")

        count = len(self._labels)
        self._offsets = np.arange(count)[::-1] * CHANNEL_SPACING
        axis = self._plot.getPlotItem().getAxis("left")
        axis.setTicks([list(zip(self._offsets, self._labels, strict=True))])

        margin = CHANNEL_SPACING * 0.75
        self._plot.setYRange(
            float(self._offsets.min()) - margin, float(self._offsets.max()) + margin
        )
        self._plot.setXRange(-self._config.window_s, 0.0)
        # Locked, exactly as the prototype locked it: a single large channel
        # must never be allowed to autoscale every other trace into a flat
        # line, and a stray scroll must not silently change what is on screen.
        view = self._plot.getPlotItem().getViewBox()
        view.disableAutoRange()
        view.setMouseEnabled(x=False, y=False)

        self._curves = [
            self._plot.plot(pen=pg.mkPen(color=pg.intColor(index, hues=count), width=1))
            for index in range(count)
        ]
        return cast(QWidget, self._plot)

    def _build_table(self) -> QWidget:
        self._table = QTableWidget(len(self._labels), 4)
        self._table.setHorizontalHeaderLabels(["ch", "RMS µV", "DC µV", "peak µV"])
        self._table.verticalHeader().setVisible(False)
        self._table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setFixedWidth(300)
        self._table.setToolTip(
            "RMS is taken about the window mean, so it measures the signal and "
            "not the electrode's offset; DC is that offset, and drift in it is "
            "worth watching. Peak catches a railing channel that RMS alone "
            "understates. These numbers stay truthful in normalized mode."
        )
        font = QFont("Consolas")
        font.setPointSize(9)
        self._table.setFont(font)
        for row in range(len(self._labels)):
            self._table.setRowHeight(row, 18)
            self._table.setItem(row, 0, QTableWidgetItem(self._labels[row]))
            for column in range(1, 4):
                self._table.setItem(row, column, QTableWidgetItem("—"))
        for column, width in enumerate((90, 70, 70, 60)):
            self._table.setColumnWidth(column, width)
        return self._table

    # -- controls ------------------------------------------------------------

    def _on_scale_changed(self, value: float) -> None:
        index = self._channel_combo.currentIndex()
        if index <= 0:
            self._scales[:] = value
        else:
            self._scales[index - 1] = value

    def _nudge_scale(self, factor: float) -> None:
        self._scale_spin.setValue(self._scale_spin.value() * factor)

    def _on_normalize_toggled(self, checked: bool) -> None:
        self._normalize = checked
        self._scale_spin.setEnabled(not checked)
        if checked:
            logger.info(
                "EEG viewer switched to normalized mode. Amplitude is no longer "
                "comparable between channels; read the RMS column instead."
            )

    # -- the frame -----------------------------------------------------------

    def _on_frame(self) -> None:
        now = self._now()
        self.frames.tick(now)
        buffer = self._buffer
        if buffer is None or self._source is None:
            return

        try:
            samples, timestamps = self._source.pull_chunk(
                timeout=0.0, max_samples=self._config.max_chunk_samples
            )
        except Exception as error:  # pylsl raises LostError, among others
            self._on_stream_lost(str(error))
            return

        if samples:
            buffer.push(samples, timestamps or None)

        self._redraw(buffer)
        if now - self._last_rms_at >= self._config.rms_interval_s:
            self._last_rms_at = now
            self._refresh_table(buffer)
            self._fps_label.setText(f"{self.frames.hz:.0f} fps")

    def _redraw(self, buffer: ScrollingBuffer) -> None:
        window = buffer.valid
        if window.shape[0] == 0:
            return
        axis = buffer.time_axis()
        traces = (
            normalized_traces(window, spacing=CHANNEL_SPACING)
            if self._normalize
            else fixed_gain_traces(window, self._scales, spacing=CHANNEL_SPACING)
        )
        for index, curve in enumerate(self._curves):
            curve.setData(axis, traces[:, index] + self._offsets[index])

    def _refresh_table(self, buffer: ScrollingBuffer) -> None:
        stats = buffer.channel_stats(self._labels)
        self._stats = stats
        railed = set(stats.railed(self._config.rail_uv))
        dead = set(stats.dead(self._config.dead_rms_uv))

        for row in range(len(self._labels)):
            colour = _OK_COLOR
            if row in railed:
                colour = _RAIL_COLOR
            elif row in dead:
                colour = _DEAD_COLOR
            values = (
                f"{stats.rms_uv[row]:.1f}",
                f"{stats.offset_uv[row]:+.1f}",
                f"{stats.peak_uv[row]:.0f}",
            )
            for column, text in enumerate(values, start=1):
                item = self._table.item(row, column)
                if item is not None:
                    item.setText(text)
                    item.setForeground(colour)

    def _on_stream_lost(self, reason: str) -> None:
        if self._lost_reason:
            return
        self._lost_reason = reason
        self.stop()
        logger.error(
            "EEG inlet lost: %s. The viewer has stopped; the session and the "
            "recording are unaffected.",
            reason,
        )
        self._stream_label.setText(f"⚠ EEG stream lost — {reason}")
        self._stream_label.setStyleSheet("color: #c00000; font-weight: bold;")

    def to_dict(self) -> dict[str, Any]:
        """What the soak report records about the viewer."""
        return {
            "stream": self._stream_name,
            "channels": len(self._labels),
            "nominal_srate": self._nominal_srate,
            "mode": None if self._buffer is None else self._buffer.mode.value,
            "samples_pulled": 0 if self._buffer is None else self._buffer.pushed,
            "lost_reason": self._lost_reason or None,
            "frames": self.frames.summary().to_dict(),
        }
