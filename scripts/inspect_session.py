"""Read a session back and check that its two records agree.

    python scripts/inspect_session.py C:/emorobots-data/sessions/hw_p3a_01
    python scripts/inspect_session.py <dir> --json
    python scripts/inspect_session.py <dir> --anchor-seq 13

Prints a completeness report for every stream in the XDF, then reconciles the
marker stream against ``events.jsonl``.

**The two counts are not meant to be equal.** Recording starts part-way through
a session, at ``RECORDING_CONFIRMED``, and stops before it ends, so the event
log is a superset of the marker stream by construction — 56 rows against 34
markers is a healthy session, not a discrepancy. What is checked is the span
between: an event with no marker *in there* is a marker that was lost while the
recording was running.

Nothing here identifies an event by its timestamp. Arrival stamps are
non-decreasing and a burst delivered in one ``recv()`` shares one, so matching
or deduplicating on time would collapse a burst and report the rest as missing.

Exit codes: 0 the records agree, 1 they do not, 2 the inputs could not be read,
3 the reconciliation window could not be established (no ``RECORDING_CONFIRMED``
in the log, or more than one and no ``--anchor-seq`` to choose between them).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from emorobots.acquisition.session_report import (  # noqa: E402
    DEFAULT_ANCHOR,
    SessionPaths,
    format_report,
    reconcile_session,
)
from emorobots.acquisition.xdf_io import XdfError, summarize  # noqa: E402

EXIT_OK = 0
EXIT_DISAGREEMENT = 1
EXIT_UNREADABLE = 2
EXIT_NO_WINDOW = 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="inspect_session.py",
        description=(
            "Reconcile a session's XDF against its events.jsonl. The counts "
            "are not expected to be equal; see the module docstring."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "session", type=Path, help="The session directory, or the XDF itself."
    )
    parser.add_argument(
        "--events",
        type=Path,
        default=None,
        help="events.jsonl, if it is not beside the recording.",
    )
    parser.add_argument(
        "--xdf",
        type=Path,
        default=None,
        help="The recording, if it is not <session>/session.xdf.",
    )
    parser.add_argument(
        "--marker-stream",
        default=None,
        help="Marker stream name, when the file holds more than one.",
    )
    parser.add_argument(
        "--anchor",
        default=DEFAULT_ANCHOR,
        help="Event that starts the recorded span.",
    )
    parser.add_argument(
        "--anchor-seq",
        type=int,
        default=None,
        help="Which occurrence of that event to anchor at, by seq. Needed when "
        "a session started recording more than once; the tool refuses to pick.",
    )
    parser.add_argument(
        "--timestamp-tolerance",
        type=float,
        default=0.0,
        help="Seconds a marker may differ from its event. Exact by default: the "
        "two are written from one value, so any difference is something having "
        "rewritten one of them.",
    )
    parser.add_argument(
        "--synchronize-clocks",
        action="store_true",
        help="Apply pyxdf's clock synchronisation while loading. Off by "
        "default -- every stream here is stamped on one machine, and the "
        "correction shifts every marker by microseconds, which would make the "
        "reconciliation compare a rewritten number against its own original.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON instead.")
    parser.add_argument(
        "--verbose", action="store_true", help="List every finding, not the first 20."
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.WARNING,
        format="%(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    session = args.session
    directory = session.parent if session.suffix == ".xdf" else session
    default_xdf = session if session.suffix == ".xdf" else directory / "session.xdf"
    paths = SessionPaths(
        directory=directory,
        events=args.events or directory / "events.jsonl",
        xdf=args.xdf or default_xdf,
    )

    try:
        report, _markers, streams = reconcile_session(
            paths,
            marker_stream_name=args.marker_stream,
            anchor_name=args.anchor,
            anchor_seq=args.anchor_seq,
            timestamp_tolerance=args.timestamp_tolerance,
            synchronize_clocks=args.synchronize_clocks,
        )
    except XdfError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_UNREADABLE

    summaries = summarize(streams)

    if args.json:
        print(
            json.dumps(
                {
                    "session": str(paths.directory),
                    "streams": [s.to_dict() for s in summaries],
                    "reconciliation": report.to_dict(),
                },
                indent=2,
            )
        )
    else:
        _print_text(paths, summaries, report, verbose=args.verbose)

    if not report.anchor.is_usable:
        return EXIT_NO_WINDOW
    return EXIT_OK if report.ok else EXIT_DISAGREEMENT


def _print_text(paths, summaries, report, *, verbose: bool) -> None:  # type: ignore[no-untyped-def]
    print(f"session: {paths.directory}")
    print(f"  events: {paths.events}")
    print(f"  xdf:    {paths.xdf}")

    print("\nstreams")
    for summary in summaries:
        rate = (
            "irregular"
            if summary.nominal_rate <= 0
            else f"{summary.nominal_rate:g} Hz nominal"
        )
        measured = (
            "n/a"
            if summary.effective_rate is None
            else f"{summary.effective_rate:.3f} Hz measured"
        )
        completeness = (
            "n/a"
            if summary.completeness is None
            else f"{summary.completeness * 100:.2f}% complete"
        )
        flag = "  RATE MISMATCH" if summary.rate_mismatch else ""
        print(
            f"  {summary.name!r} ({summary.type}): {summary.sample_count} samples, "
            f"{summary.duration_s:.3f}s, {rate}, {measured}, {completeness}{flag}"
        )
        if summary.largest_gap_s is not None:
            print(f"      largest gap: {summary.largest_gap_s * 1000:.2f} ms")

    print("\nreconciliation")
    for line in format_report(report, verbose=verbose):
        print(line)

    print()
    if report.ok:
        print("The two records agree.")
    else:
        for problem in report.problems:
            print(f"PROBLEM: {problem}")


if __name__ == "__main__":
    raise SystemExit(main())
