"""Publish a synthetic EEG stream on LSL, so the acquisition path is testable.

    python scripts/synthetic_eeg.py                       # 8 ch @ 250 Hz
    python scripts/synthetic_eeg.py --name MY_CAP --channels 32 --rate 500
    python scripts/synthetic_eeg.py --start-delay 8       # appear late

This exists so a session can be taken end to end — outlet, gate, LabRecorder,
XDF — with no cap on anybody's head. It is a **development aid, not evidence**.

Read this before trusting a green run against it: the marker-verification gate
in ``acquisition/recorder_service.py`` exists to catch a *timing race*, where
LabRecorder resolves the EEG stream inside its settle window and the marker
stream a moment after it, and records clean EEG with no markers. A generator on
localhost resolves in milliseconds and will not reproduce that race on its own.
Passing against this proves the code runs; it does not prove the gate works.

``--start-delay`` is the closest this can get: it publishes nothing for N
seconds, so the stream shows up after LabRecorder has already updated. Use it,
and its mirror image (start this first, then launch the runner so the *marker*
stream is the late one), to exercise both sides of the race. Then do it again
with the real amplifier, which is the only run that counts.

The signal is a per-channel sine plus noise, at plausible EEG amplitudes in
microvolts. It is not physiological and must never be analysed as if it were.
"""

from __future__ import annotations

import argparse
import logging
import math
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pylsl

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

logger = logging.getLogger("synthetic_eeg")

#: Per-channel amplitude in µV. Large enough to be visible in the P4 viewer at
#: its default fixed gain, small enough to look like scalp EEG rather than an
#: artefact.
DEFAULT_AMPLITUDE_UV = 30.0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="synthetic_eeg.py",
        description=(
            "Publish a synthetic EEG stream on LSL for development. Not a "
            "substitute for a hardware run: see the module docstring."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--name",
        default="EMOROBOTS_EEG",
        help="Stream name. Must match streams.eeg_name in config/acquisition.yaml; "
        "the recorder resolves by name and refuses to guess.",
    )
    parser.add_argument("--type", default="EEG", help="LSL stream type.")
    parser.add_argument(
        "--source-id",
        default="emorobots_synthetic_eeg",
        help="Stable source id, so a restart is recognisable as the same stream.",
    )
    parser.add_argument("--channels", type=int, default=8, help="Channel count.")
    parser.add_argument("--rate", type=float, default=250.0, help="Sampling rate (Hz).")
    parser.add_argument(
        "--amplitude",
        type=float,
        default=DEFAULT_AMPLITUDE_UV,
        help="Peak amplitude in microvolts.",
    )
    parser.add_argument(
        "--start-delay",
        type=float,
        default=0.0,
        help="Wait this long before creating the outlet. Use it to make this "
        "stream the LATE one, so LabRecorder's settle window closes without it.",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=0.0,
        help="Stop after this many seconds. 0 means run until Ctrl-C.",
    )
    parser.add_argument(
        "--chunk",
        type=int,
        default=10,
        help="Samples pushed per iteration.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    if args.start_delay > 0:
        logger.info(
            "Holding the outlet back for %.1fs, so this stream resolves late.",
            args.start_delay,
        )
        threading.Event().wait(args.start_delay)

    info = pylsl.StreamInfo(
        name=args.name,
        type=args.type,
        channel_count=args.channels,
        nominal_srate=args.rate,
        channel_format=pylsl.cf_float32,
        source_id=args.source_id,
    )
    channels = info.desc().append_child("channels")
    for index in range(args.channels):
        channel = channels.append_child("channel")
        channel.append_child_value("label", f"SIM{index + 1}")
        channel.append_child_value("unit", "microvolts")
        channel.append_child_value("type", args.type)

    outlet = pylsl.StreamOutlet(info, chunk_size=args.chunk)
    logger.info(
        "Publishing %r: %d channels @ %.1f Hz. This is synthetic data and must "
        "never be analysed as EEG.",
        args.name,
        args.channels,
        args.rate,
    )

    # Distinct frequency per channel, so a channel swap is visible by eye in
    # the viewer rather than hidden behind identical traces.
    frequencies = np.array(
        [4.0 + 1.5 * index for index in range(args.channels)], dtype=np.float64
    )
    period = 1.0 / args.rate
    rng = np.random.default_rng(seed=7)

    started = time.monotonic()
    sample_index = 0
    idle = threading.Event()
    try:
        while True:
            if args.duration > 0 and time.monotonic() - started >= args.duration:
                break
            target = started + sample_index * period
            drift = target - time.monotonic()
            if drift > 0:
                # Event.wait rather than sleep: interruptible, and this is a
                # CLI entry point where waiting is allowed anyway.
                idle.wait(drift)

            phase = 2.0 * math.pi * frequencies * (sample_index * period)
            sample = args.amplitude * np.sin(phase) + rng.normal(
                0.0, args.amplitude * 0.1, args.channels
            )
            outlet.push_sample(sample.astype(np.float32).tolist())
            sample_index += 1
    except KeyboardInterrupt:
        pass

    logger.info("Stopped after %d samples", sample_index)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
