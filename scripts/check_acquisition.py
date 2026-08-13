"""Run the marker-stream verification gate on its own, with no robot involved.

    python scripts/check_acquisition.py
    python scripts/check_acquisition.py --record 10
    python scripts/check_acquisition.py --out C:/emorobots-data/gatecheck

This is the tool for the hardware run. It performs exactly the sequence a real
session performs before it is allowed to start — create the marker outlet,
confirm it resolves, resolve the EEG stream by name, ``update``, ``select
all``, then take a throwaway probe recording to confirm LabRecorder actually
subscribes to the marker outlet — and prints each step with a pass or fail.

The probe is what makes the last step possible: selecting a stream opens no
inlet, so nothing can subscribe until a recording is running. It is stopped,
flushed and deleted before this returns.

Exit code 0 means a session would be allowed to start. **Exit code 3 means it
would be refused**, which is the answer to check when deliberately provoking
the race: start the EEG stream a few seconds after the marker outlet, or the
other way round, and confirm this refuses rather than warns.

``--record N`` goes one step further and takes a real N-second recording
through the same code path a session uses, including the split-deadline
confirmation and the flush wait on stop. Nothing here talks to the robot, so a
failure is unambiguously an acquisition problem.
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from emorobots.acquisition.config import (  # noqa: E402
    DEFAULT_ACQUISITION_CONFIG_PATH,
    load_acquisition_config,
)
from emorobots.acquisition.recorder_service import (  # noqa: E402
    Acquisition,
    RecordingSignal,
    build_live_acquisition,
)
from emorobots.core import clock  # noqa: E402
from emorobots.core.event_bus import EventBus  # noqa: E402

logger = logging.getLogger("check_acquisition")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_acquisition.py",
        description="Run the acquisition startup gate alone. Exit 3 means a "
        "session would be refused.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=_REPO_ROOT / DEFAULT_ACQUISITION_CONFIG_PATH,
        help="Acquisition YAML: stream names, RCS endpoint, gate timeouts.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Directory for the check recording. Its ABSOLUTE path must contain "
        "no whitespace: LabRecorder's filename command is split on it. Defaults "
        "to a timestamped directory under the current one.",
    )
    parser.add_argument(
        "--record",
        type=float,
        default=0.0,
        help="Also take a recording of this many seconds, through the same "
        "start/confirm/stop/flush path a session uses. 0 runs the gate only.",
    )
    parser.add_argument("--verbose", action="store_true", help="Log at DEBUG level.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    config = load_acquisition_config(args.config)
    out = args.out or Path.cwd() / f"gatecheck_{time.strftime('%Y%m%dT%H%M%S')}"
    out.mkdir(parents=True, exist_ok=True)

    session_clock = clock.get_clock()
    print(f"clock source: {session_clock.source}")
    print(f"expected streams (by name): {list(config.expected_stream_names)}")
    print(f"output directory: {out.resolve()}")

    bus = EventBus()
    acquisition = build_live_acquisition(
        bus=bus, now=session_clock.now, session_dir=out, config=config
    )
    try:
        report = acquisition.verify()
        print()
        for step, passed in report.checks:
            print(f"  [{'PASS' if passed else 'FAIL'}] {step}")
        print()
        if not report.ok:
            print(report.describe(), file=sys.stderr)
            print(
                "\nA session would be REFUSED (exit 3). That is the correct "
                "outcome when the marker stream is not confirmed to be "
                "recorded: starting anyway risks an XDF with clean EEG and no "
                "markers, which cannot be recovered afterwards.",
                file=sys.stderr,
            )
            return 3

        print("A session would be allowed to start.")
        if args.record > 0:
            return _record(acquisition, bus, session_clock.now, args.record)
        return 0
    finally:
        acquisition.close()


def _record(
    acquisition: Acquisition,
    bus: EventBus,
    now: Callable[[], float],
    seconds: float,
) -> int:
    """Take a real recording and report every signal the recorder posted."""
    print(f"\nRecording for {seconds:g}s ...")
    acquisition.recorder.request_start("gatecheck", at=now())

    idle = threading.Event()
    signals: list[str] = []

    def collect() -> None:
        for arrival in bus.drain():
            signals.append(arrival.name)
            print(f"  <- {arrival.name} {dict(arrival.payload)}")

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        idle.wait(0.1)
        collect()

    acquisition.recorder.request_stop(at=now())
    stop_deadline = time.monotonic() + 30.0
    while time.monotonic() < stop_deadline:
        idle.wait(0.1)
        collect()
        if RecordingSignal.RECORDING_STOPPED.value in signals:
            break

    if RecordingSignal.RECORDING_CONFIRMED.value not in signals:
        print("\nThe recording was never confirmed.", file=sys.stderr)
        return 3
    if RecordingSignal.RECORDING_STOPPED.value not in signals:
        print("\nThe recorder never confirmed a stop.", file=sys.stderr)
        return 3
    print(f"\nRecording confirmed and flushed: {acquisition.recorder.recording_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
