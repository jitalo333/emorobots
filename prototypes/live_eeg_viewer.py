"""Real-time EEG viewer: subscribes to an LSL EEG stream and scrolls a live
waveform per channel using pyqtgraph.

This is a passive LSL consumer. It can run at the same time as LabRecorder
(or any other consumer) on the same stream -- LSL supports multiple
simultaneous inlets on one outlet without interfering with each other.

Requirements:
    pip install pylsl pyqtgraph PyQt5 numpy
"""

from __future__ import annotations

import sys

import numpy as np
import pyqtgraph as pg
from pyqtgraph.Qt import QtCore, QtWidgets

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

STREAM_TYPE = "EEG"
STREAM_NAME = None  # Set to a specific name (e.g. "X.on-102808-0117") to
# disambiguate if more than one EEG stream is on the network. None picks the
# first EEG stream found.

WINDOW_SECONDS = 5.0  # How many seconds of history to show per channel.
REFRESH_MS = 30  # UI refresh interval in milliseconds (~33 fps).
CHANNEL_SPACING = 5.0  # Vertical offset between stacked traces, in std units
# (traces are z-score normalized per channel, so a spacing of ~5 keeps
# neighboring channels from overlapping even during large deflections).
RESOLVE_TIMEOUT_S = 10.0


def resolve_eeg_inlet():
    """Find and open an inlet on the target EEG stream.

    Returns
    -------
    pylsl.StreamInlet, list[str], float
        The inlet, channel labels, and nominal sampling rate.
    """
    import pylsl

    print(f"Resolving '{STREAM_TYPE}' stream on the network...")
    streams = pylsl.resolve_byprop("type", STREAM_TYPE, timeout=RESOLVE_TIMEOUT_S)
    if not streams:
        raise RuntimeError(
            f"No '{STREAM_TYPE}' stream found within {RESOLVE_TIMEOUT_S:.0f}s. "
            "Is the EEG device publishing on LSL?"
        )

    if STREAM_NAME is not None:
        streams = [s for s in streams if s.name() == STREAM_NAME]
        if not streams:
            raise RuntimeError(f"No stream named {STREAM_NAME!r} found.")

    info = streams[0]
    inlet = pylsl.StreamInlet(info, max_buflen=int(WINDOW_SECONDS) + 2)

    # Pull the full info (with description/channel metadata) via the inlet,
    # since resolve_byprop() results carry only the summary fields.
    full_info = inlet.info()
    channel_labels = _extract_channel_labels(full_info)
    sampling_rate = float(full_info.nominal_srate())

    print(
        f"Connected to '{full_info.name()}' "
        f"({full_info.channel_count()} channels @ {sampling_rate:.1f} Hz)"
    )
    return inlet, channel_labels, sampling_rate


def _extract_channel_labels(info) -> list[str]:
    """Read channel labels from LSL stream metadata, falling back to indices."""
    n_channels = info.channel_count()
    labels = [f"ch_{i}" for i in range(n_channels)]

    channel_node = info.desc().child("channels").child("channel")
    index = 0
    while channel_node.name() == "channel" and index < n_channels:
        label = channel_node.child_value("label")
        if label:
            labels[index] = label
        channel_node = channel_node.next_sibling()
        index += 1

    return labels


class LiveEEGViewer(QtWidgets.QMainWindow):
    """Scrolling multi-channel EEG plot fed by an LSL inlet."""

    def __init__(self, inlet, channel_labels: list[str], sampling_rate: float) -> None:
        super().__init__()

        self.inlet = inlet
        self.channel_labels = channel_labels
        self.sampling_rate = sampling_rate
        self.n_channels = len(channel_labels)
        self.buffer_length = int(WINDOW_SECONDS * sampling_rate)

        # Rolling buffer: most recent sample is always at index -1.
        self.buffer = np.zeros((self.buffer_length, self.n_channels))
        self.time_axis = np.linspace(-WINDOW_SECONDS, 0, self.buffer_length)
        # Count of real samples seen, so normalization ignores the leading
        # zeros the buffer is pre-filled with before it warms up.
        self.samples_filled = 0

        self.setWindowTitle("Live EEG Viewer")
        self.resize(1100, 700)

        pg.setConfigOptions(antialias=True)
        self.plot_widget = pg.PlotWidget(background="w")
        self.setCentralWidget(self.plot_widget)
        self.plot_widget.showGrid(x=True, y=False, alpha=0.3)
        self.plot_widget.setLabel("bottom", "Time (s)")

        # Offsets are ordered so the first channel appears at the top.
        self.offsets = np.arange(self.n_channels)[::-1] * CHANNEL_SPACING

        # Put channel names directly on the y-axis, at each channel's offset,
        # instead of drawing separate floating text labels.
        left_axis = self.plot_widget.getPlotItem().getAxis("left")
        left_axis.setTicks([list(zip(self.offsets, channel_labels))])

        y_margin = CHANNEL_SPACING
        self.plot_widget.setYRange(
            self.offsets.min() - y_margin, self.offsets.max() + y_margin
        )
        self.plot_widget.setXRange(-WINDOW_SECONDS, 0)
        # Lock the view: never let pyqtgraph auto-rescale to fit a large
        # channel, which would otherwise squash all the other traces into
        # flat lines and stretch the axes.
        view_box = self.plot_widget.getPlotItem().getViewBox()
        view_box.disableAutoRange()
        view_box.setMouseEnabled(x=False, y=False)

        self.curves = []
        for channel_index in range(self.n_channels):
            color = pg.intColor(channel_index, hues=self.n_channels)
            curve = self.plot_widget.plot(pen=pg.mkPen(color=color, width=1))
            self.curves.append(curve)

        self.timer = QtCore.QTimer()
        self.timer.timeout.connect(self.update_plot)
        self.timer.start(REFRESH_MS)

    def update_plot(self) -> None:
        """Pull any new samples from LSL and redraw the scrolling window."""
        import numpy as np

        samples, _timestamps = self.inlet.pull_chunk(timeout=0.0, max_samples=512)
        if not samples:
            return

        new_data = np.asarray(samples)
        n_new = new_data.shape[0]

        if n_new >= self.buffer_length:
            self.buffer[:] = new_data[-self.buffer_length :, :]
        else:
            self.buffer = np.roll(self.buffer, -n_new, axis=0)
            self.buffer[-n_new:, :] = new_data

        self.samples_filled = min(self.samples_filled + n_new, self.buffer_length)

        normalized = self._normalize_channels(self.buffer, self.samples_filled)
        # Clip each channel to half the inter-channel spacing so a noisy or
        # high-amplitude channel physically cannot bleed into its neighbors.
        clip_limit = CHANNEL_SPACING / 2.0
        normalized = np.clip(normalized, -clip_limit, clip_limit)

        for channel_index, curve in enumerate(self.curves):
            curve.setData(
                self.time_axis,
                normalized[:, channel_index] + self.offsets[channel_index],
            )

    @staticmethod
    def _normalize_channels(buffer: np.ndarray, valid_samples: int) -> np.ndarray:
        """Z-score each channel so channels with very different native
        amplitudes end up visually comparable instead of one dwarfing the rest.

        Statistics are computed only over the most recent ``valid_samples``
        rows, so the zeros the buffer is pre-filled with before it warms up do
        not distort the mean/std.
        """
        import numpy as np

        if valid_samples < 2:
            return np.zeros_like(buffer)

        recent = buffer[-valid_samples:, :]
        mean = recent.mean(axis=0, keepdims=True)
        std = recent.std(axis=0, keepdims=True)
        std[std < 1e-9] = 1.0  # avoid divide-by-zero on flat/dead channels
        return (buffer - mean) / std


def main() -> None:
    inlet, channel_labels, sampling_rate = resolve_eeg_inlet()

    app = QtWidgets.QApplication(sys.argv)
    viewer = LiveEEGViewer(inlet, channel_labels, sampling_rate)
    viewer.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()