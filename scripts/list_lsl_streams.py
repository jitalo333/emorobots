"""List every LSL stream visible on the network.

    python scripts/list_lsl_streams.py
    python scripts/list_lsl_streams.py --wait 5

Use it to find the exact name to put in ``streams.eeg_name`` in
``config/acquisition.yaml``. The recorder resolves the EEG stream **by name**
and refuses to guess between two candidates, so the name has to match what the
driver actually publishes, character for character.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from emorobots.acquisition.labrecorder import (  # noqa: E402
    DEFAULT_RCS_PORT,
    is_rcs_available,
)
from emorobots.acquisition.lsl_discovery import describe_streams  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="list_lsl_streams.py",
        description="Show the LSL streams on the network and whether LabRecorder "
        "is reachable.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--wait", type=float, default=2.0, help="Seconds to wait for streams."
    )
    parser.add_argument("--rcs-host", default="127.0.0.1")
    parser.add_argument("--rcs-port", type=int, default=DEFAULT_RCS_PORT)
    args = parser.parse_args(argv)

    streams = describe_streams(args.wait)
    if not streams:
        print(f"No LSL streams found in {args.wait:g}s.")
    for stream in streams:
        print(
            f"{stream.name!r}  type={stream.type}  channels={stream.channel_count}  "
            f"rate={stream.nominal_srate:g}Hz  source_id={stream.source_id!r}  "
            f"host={stream.hostname}"
        )

    reachable = is_rcs_available(args.rcs_host, args.rcs_port)
    print(
        f"\nLabRecorder remote control at {args.rcs_host}:{args.rcs_port}: "
        f"{'reachable' if reachable else 'NOT reachable (is RCSEnabled=1?)'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
