"""Run the robot simulator.

    python scripts/run_robot_sim.py
    python scripts/run_robot_sim.py --latency-ms 40 --jitter-ms 10 --drop-rate 0.1

Launch this in its own terminal, before the experiment runner. It listens and
waits; it never connects outwards.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
from pathlib import Path
from types import FrameType

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from emorobots.core.transport.tcp_json import DEFAULT_PORT  # noqa: E402
from emorobots.robot.playlist import (  # noqa: E402
    DEFAULT_PLAYLIST_PATH,
    PlaylistError,
    load_playlist,
)
from emorobots.robot.simulator import RobotSimulator, SimulatorConfig  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_robot_sim.py",
        description=(
            "Robot simulator: a TCP server speaking the v1 emorobots protocol. "
            "Stands in for the real robot and behaves identically on the wire."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Interface to listen on. Use 0.0.0.0 to accept a runner on "
        "another machine.",
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help="TCP port to listen on."
    )
    parser.add_argument(
        "--playlist",
        type=Path,
        default=DEFAULT_PLAYLIST_PATH,
        help="Playlist YAML: trial durations and milestone generation.",
    )
    parser.add_argument(
        "--latency-ms",
        type=float,
        default=0.0,
        help="Simulated one-way link latency added to every outbound event.",
    )
    parser.add_argument(
        "--jitter-ms",
        type=float,
        default=0.0,
        help="Uniform +/- jitter around --latency-ms. Send order stays "
        "monotonic: TCP does not reorder, so neither does this.",
    )
    parser.add_argument(
        "--drop-rate",
        type=float,
        default=0.0,
        help="Probability of silently dropping an outbound event, to exercise "
        "the PC's soft-timeout warnings. READY and ABORTED are never dropped.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Override the playlist's seed. Controls milestone counts and "
        "offsets, and separately the jitter/drop draws.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Also print message ids and raw timestamps for every line.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    # The console does its own formatting, including colour, so the handler
    # must print the message and nothing else.
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(message)s",
        stream=sys.stdout,
    )

    try:
        playlist = load_playlist(args.playlist, seed=args.seed)
    except PlaylistError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    try:
        config = SimulatorConfig(
            host=args.host,
            port=args.port,
            latency_ms=args.latency_ms,
            jitter_ms=args.jitter_ms,
            drop_rate=args.drop_rate,
            seed=args.seed if args.seed is not None else playlist.seed,
            verbose=args.verbose,
        )
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    simulator = RobotSimulator(playlist, config)

    def handle_signal(signum: int, frame: FrameType | None) -> None:
        simulator.stop()

    signal.signal(signal.SIGINT, handle_signal)
    try:
        simulator.run()
    except OSError as error:
        print(
            f"error: cannot listen on {args.host}:{args.port}: {error}", file=sys.stderr
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
