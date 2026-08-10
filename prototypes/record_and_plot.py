"""Fully automated EEG recording: launch LabRecorder, record 10 s with test
markers, then load and plot the resulting XDF file.

This script chains together the RCS control layer (labrecorder_rcs.py) with
the XDF reading layer (test_eeg1.py) so no manual clicking in the LabRecorder
GUI is required.

IMPORTANT (Windows / OneDrive paths):
    LabRecorder's RCS "filename" command is a plain-text TCP command that gets
    split on whitespace. If OUTPUT_ROOT contains any space (e.g. a OneDrive
    path like "...\\OneDrive - ACLARA\\..."), `set_filename()` will raise
    ValueError. Point OUTPUT_ROOT at a path with no spaces instead, then move
    or sync the file afterwards if you need it inside OneDrive.

Requirements:
    pip install pylsl pyxdf numpy matplotlib
"""

from __future__ import annotations

import os
import threading
import time

import matplotlib.pyplot as plt
import numpy as np

from labrecorder_rcs import LabRecorderError, LabRecorderRCS, MarkerOutlet, launch_labrecorder
from test_eeg1 import get_channel_labels, load_streams

# ---------------------------------------------------------------------------
# Configuration -- edit these for your setup
# ---------------------------------------------------------------------------

LABRECORDER_EXE = (
    r"C:\Users\alonso.valderrama.ex\OneDrive - ACLARA\Desktop\emorobots\repos"
    r"\test_eeg\LabRecorder-1.17.0-Win_amd64\LabRecorder.exe"
)

# Must NOT contain spaces -- see module docstring.
OUTPUT_ROOT = r"C:\emorobots_data"
# Uses %a (acquisition) instead of %n (run): LabRecorder's own docs flag %n
# as potentially unreliable, and it is not one of the values we pass to
# set_filename() below, so our locally-predicted path would never match the
# name LabRecorder actually writes.
FILENAME_TEMPLATE = r"exp1\block_%a.xdf"

RECORDING_DURATION_S = 10.0
MARKER_INTERVAL_S = 2.0
MARKER_LABEL = "test_marker"


def push_markers_periodically(
    outlet: MarkerOutlet,
    duration_s: float,
    interval_s: float,
    label: str,
) -> None:
    """Push one marker every `interval_s` seconds for `duration_s` seconds.

    Runs in a background thread so it does not block the main recording timer.
    """
    import time

    n_markers = int(duration_s // interval_s)
    for i in range(n_markers):
        time.sleep(interval_s)
        stamp = outlet.push(f"{label}_{i + 1}")
        print(f"[markers] Pushed {label}_{i + 1} at LSL time {stamp:.3f}")


def record_session() -> str:
    """Launch LabRecorder, record a fixed-duration EEG session, return the xdf path."""
    import os
    import threading
    import time

    if not os.path.isfile(LABRECORDER_EXE):
        raise LabRecorderError(f"LabRecorder executable not found: {LABRECORDER_EXE}")

    print("Launching LabRecorder...")
    process = launch_labrecorder(LABRECORDER_EXE, wait_for_rcs=15.0)

    # The marker outlet must exist BEFORE `update` + `select all`, otherwise
    # LabRecorder will not see it as a recordable stream.
    print("Creating marker outlet...")
    marker_outlet = MarkerOutlet(name="TestMarkers", source_id="test_markers_v1")

    try:
        with LabRecorderRCS() as recorder:
            recorder.update_streams(settle_time=2.5)
            recorder.select_all()

            # A fresh, unique acquisition id per run avoids any ambiguity
            # around LabRecorder's file-already-exists rename behaviour,
            # which appears to happen at stop() rather than at start() --
            # reusing a filename made wait_until_recording() see a stale,
            # non-growing file from the previous run.
            acquisition_id = time.strftime("%Y%m%dT%H%M%S")
            expected_path = recorder.set_filename(
                root=OUTPUT_ROOT,
                template=FILENAME_TEMPLATE,
                acquisition=acquisition_id,
            )
            if expected_path is None:
                raise LabRecorderError("Could not resolve expected output path.")

            recorder.start()
            recorder.wait_until_recording(expected_path, timeout=10.0)

            marker_thread = threading.Thread(
                target=push_markers_periodically,
                args=(marker_outlet, RECORDING_DURATION_S, MARKER_INTERVAL_S, MARKER_LABEL),
                daemon=True,
            )
            marker_thread.start()

            print(f"Recording for {RECORDING_DURATION_S:.1f} s...")
            time.sleep(RECORDING_DURATION_S)
            marker_thread.join(timeout=1.0)

            recorder.stop()
            print(f"Recording stopped. File: {expected_path}")

        # Give LabRecorder a moment to flush the file footer to disk before
        # anything tries to read it -- this is what avoids the "likely XDF
        # file corruption" warning from an abrupt read-right-after-stop.
        time.sleep(2.0)

    finally:
        marker_outlet.close()
        process.terminate()

    return expected_path


def plot_xdf(xdf_path: str) -> None:
    """Load an XDF recording and plot each EEG channel, with markers overlaid."""
    import matplotlib.pyplot as plt
    import numpy as np

    by_type = load_streams(xdf_path)

    if "EEG" not in by_type:
        raise ValueError(f"No EEG stream found in {xdf_path}")

    eeg = by_type["EEG"][0]
    eeg_data = np.asarray(eeg["time_series"])
    eeg_times = np.asarray(eeg["time_stamps"])
    channel_labels = get_channel_labels(eeg)
    n_channels = eeg_data.shape[1]

    t0 = eeg_times[0]
    relative_times = eeg_times - t0

    fig, axes = plt.subplots(n_channels, 1, figsize=(12, 1.5 * n_channels), sharex=True)
    if n_channels == 1:
        axes = [axes]

    for channel_index, axis in enumerate(axes):
        axis.plot(relative_times, eeg_data[:, channel_index], linewidth=0.7)
        axis.set_ylabel(channel_labels[channel_index], rotation=0, ha="right", va="center")
        axis.grid(True, alpha=0.3)

    if "Markers" in by_type:
        marker_stream = by_type["Markers"][0]
        marker_values = [str(value[0]) for value in marker_stream["time_series"]]
        marker_times = np.asarray(marker_stream["time_stamps"]) - t0
        for axis in axes:
            for marker_time in marker_times:
                axis.axvline(marker_time, color="red", linestyle="--", alpha=0.6)
        print(f"Overlaid {len(marker_values)} markers: {marker_values}")

    axes[-1].set_xlabel("Time (s)")
    fig.suptitle(f"EEG recording: {os.path.basename(xdf_path)}")
    fig.tight_layout()
    plt.show()


if __name__ == "__main__":
    xdf_path = record_session()
    plot_xdf(xdf_path)