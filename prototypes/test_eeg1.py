"""Load an XDF recording, inspect it, and epoch the EEG around markers.

This is the verification step for the earlier question "is the data actually
being saved?". Run it right after a pilot recording: if the sample count matches
sampling_rate x duration, the recording is complete.

Requirements:
    pip install pyxdf numpy pandas
"""

from __future__ import annotations

from typing import Optional

import numpy as np


def load_streams(xdf_path: str) -> dict:
    """Load an XDF file and index its streams by type.

    Returns
    -------
    dict
        Maps stream type (e.g. "EEG", "Markers") to a list of stream dicts.
    """
    import pyxdf

    streams, header = pyxdf.load_xdf(xdf_path)

    by_type: dict = {}
    for stream in streams:
        stream_type = stream["info"]["type"][0]
        by_type.setdefault(stream_type, []).append(stream)
    return by_type


def summarize(xdf_path: str) -> None:
    """Print a completeness report for every stream in the file.

    The line to watch is "effective rate" versus "nominal rate". If they differ
    by more than a percent or two, samples were dropped somewhere upstream.
    """
    import numpy as np

    by_type = load_streams(xdf_path)

    print(f"File: {xdf_path}\n")
    for stream_type, streams in by_type.items():
        for stream in streams:
            info = stream["info"]
            timestamps = np.asarray(stream["time_stamps"])
            n_samples = len(timestamps)

            print(f"Stream: {info['name'][0]}  (type={stream_type})")
            print(f"  channels:       {info['channel_count'][0]}")
            print(f"  samples:        {n_samples}")

            if n_samples >= 2:
                duration = timestamps[-1] - timestamps[0]
                effective_rate = (n_samples - 1) / duration if duration > 0 else 0.0
                nominal_rate = float(info["nominal_srate"][0])
                print(f"  duration:       {duration:.3f} s")
                print(f"  nominal rate:   {nominal_rate:.2f} Hz")
                print(f"  effective rate: {effective_rate:.2f} Hz")

                if nominal_rate > 0:
                    expected = nominal_rate * duration
                    completeness = 100.0 * n_samples / expected
                    print(f"  completeness:   {completeness:.1f}% of expected")

                gaps = np.diff(timestamps)
                if len(gaps) > 0:
                    print(f"  largest gap:    {gaps.max() * 1000:.2f} ms")
            print()


def get_channel_labels(stream: dict) -> list[str]:
    """Extract channel labels from a stream's XML description, if present."""
    try:
        channels = stream["info"]["desc"][0]["channels"][0]["channel"]
    except (KeyError, IndexError, TypeError):
        n_channels = int(stream["info"]["channel_count"][0])
        return [f"ch_{i}" for i in range(n_channels)]

    labels = []
    for index, channel in enumerate(channels):
        try:
            labels.append(channel["label"][0])
        except (KeyError, IndexError, TypeError):
            labels.append(f"ch_{index}")
    return labels


def epoch_around_markers(
    xdf_path: str,
    marker_prefix: str = "video_start",
    tmin: float = -0.5,
    tmax: float = 2.0,
    eeg_stream_name: Optional[str] = None,
) -> tuple[np.ndarray, list[str], list[str]]:
    """Cut fixed-length epochs from the EEG around each matching marker.

    Because both streams were written by LabRecorder in the same LSL clock
    domain, aligning them is a plain searchsorted on the timestamps. No offset
    correction is needed.

    Returns
    -------
    epochs : np.ndarray, shape (n_epochs, n_samples, n_channels)
    labels : list of str
        The marker string for each epoch.
    channel_labels : list of str
    """
    import numpy as np

    by_type = load_streams(xdf_path)

    if "EEG" not in by_type:
        raise ValueError(f"No EEG stream found in {xdf_path}")
    if "Markers" not in by_type:
        raise ValueError(f"No Markers stream found in {xdf_path}")

    eeg_streams = by_type["EEG"]
    if eeg_stream_name is not None:
        eeg_streams = [
            s for s in eeg_streams if s["info"]["name"][0] == eeg_stream_name
        ]
        if not eeg_streams:
            raise ValueError(f"No EEG stream named {eeg_stream_name!r}")
    eeg = eeg_streams[0]

    eeg_data = np.asarray(eeg["time_series"])
    eeg_times = np.asarray(eeg["time_stamps"])
    sampling_rate = float(eeg["info"]["nominal_srate"][0])
    if sampling_rate <= 0:
        raise ValueError("EEG stream has no nominal sampling rate; cannot epoch.")

    channel_labels = get_channel_labels(eeg)

    marker_stream = by_type["Markers"][0]
    marker_values = [str(value[0]) for value in marker_stream["time_series"]]
    marker_times = np.asarray(marker_stream["time_stamps"])

    n_pre = int(round(abs(tmin) * sampling_rate))
    n_post = int(round(tmax * sampling_rate))
    epoch_length = n_pre + n_post

    epochs = []
    labels = []
    for value, stamp in zip(marker_values, marker_times):
        if not value.startswith(marker_prefix):
            continue

        onset_index = int(np.searchsorted(eeg_times, stamp))
        start = onset_index - n_pre
        stop = onset_index + n_post

        if start < 0 or stop > len(eeg_times):
            print(f"Skipping marker {value!r}: epoch falls outside the recording.")
            continue

        epochs.append(eeg_data[start:stop, :])
        labels.append(value)

    if not epochs:
        return np.empty((0, epoch_length, eeg_data.shape[1])), [], channel_labels

    return np.stack(epochs), labels, channel_labels


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python read_xdf.py path/to/recording.xdf")
        sys.exit(1)

    path = sys.argv[1]
    summarize(path)

    epochs, labels, channel_labels = epoch_around_markers(path)
    print(f"Extracted {len(labels)} epochs of shape {epochs.shape[1:]}")
    print(f"Channels: {channel_labels}")