"""Reconciling the two records of one session: ``events.jsonl`` and the XDF.

``events.jsonl`` is deliberately redundant with the marker stream. This module
is where that redundancy is cashed in: every event the FSM recorded pushed one
marker, so the two should tell the same story, and a disagreement means one of
them lost something.

**Identity is position and name, never time.** Arrival stamps are non-decreasing
and a burst delivered in one ``recv()`` shares one — the first hardware session
has 17 such adjacent pairs, and three consecutive events at one instant is
ordinary traffic. Matching on timestamps would collapse a burst into a single
event and report the rest as lost. The alignment here walks both sequences in
recorded order, matching on the event name, and uses timestamps only to *check*
a pair it has already made by position.

**The window is bounded at both ends, and neither end is a failure.** Recording
starts part-way through a session, at ``RECORDING_CONFIRMED``, so every event
before that exists only in the log — the first hardware session has 56 rows
against 34 markers and is completely healthy. Recording also stops before the
session ends, so events after the last marker have nowhere to be. What matters
is the span *between*: an event with no marker in there is a marker that was
genuinely lost.

**Undecodable markers are their own category.** A marker whose text will not
decode has no name to match on, so it can neither confirm an event nor be
counted against one. Folding it into "events without a marker" would put two
unrelated root causes — a corrupt marker payload and a dropped marker sample —
in the same line of the report, which is precisely the ambiguity a
reconciliation exists to remove. It consumes its position in the alignment, the
event it lands on is reported as *attributed to an undecodable marker*, and the
count is printed on its own line.

Dependency constraints: standard library, ``numpy`` and ``pyxdf`` through this
package's ``xdf_io``, and ``emorobots.core.markers``. Imports nothing from
``experiment/``, ``robot/`` or ``ui/``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from emorobots.acquisition.xdf_io import (
    DEFAULT_MARKER_TYPE,
    RecordedMarker,
    XdfError,
    decode_markers,
    load_streams,
    select_stream,
)
from emorobots.core.markers import MarkerCodec

__all__ = [
    "DEFAULT_ANCHOR",
    "AnchorResolution",
    "AnchorStatus",
    "LoggedRow",
    "Pairing",
    "ReconciliationReport",
    "SessionPaths",
    "load_events",
    "reconcile",
    "resolve_anchor",
]

logger = logging.getLogger(__name__)

#: The event that marks the start of the recorded span. It is the first thing
#: the FSM writes after the recorder confirms a growing file, so it is the
#: first event that can possibly have a marker in the XDF.
DEFAULT_ANCHOR = "RECORDING_CONFIRMED"


class AnchorStatus(StrEnum):
    """How the reconciliation window's start was determined.

    Three outcomes, all explicit. Neither ``MISSING`` nor ``AMBIGUOUS`` may be
    resolved by guessing: picking the first of several anchors would silently
    reconcile against the wrong recording, and a report that quietly invented
    its own window is worse than no report.
    """

    #: Exactly one anchor event. The normal case.
    OK = "ok"
    #: No anchor event at all. The session never got a confirmed recording, so
    #: there is nothing the XDF could be reconciled against.
    MISSING = "missing"
    #: More than one — a session that stalled and was started again, or that
    #: failed and was retried. Which recording the XDF belongs to is a question
    #: this module refuses to answer on the reader's behalf.
    AMBIGUOUS = "ambiguous"
    #: The caller named one explicitly with ``--anchor-seq``.
    SELECTED = "selected"


@dataclass(frozen=True)
class LoggedRow:
    """One row of ``events.jsonl``, reduced to what reconciliation needs.

    ``seq`` is the row's identity and its order. The timestamp is neither.
    """

    seq: int
    at: float
    name: str
    kind: str
    source: str
    state: str

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> LoggedRow:
        return cls(
            seq=int(raw["seq"]),
            at=float(raw["at"]),
            name=str(raw["name"]),
            kind=str(raw.get("kind", "")),
            source=str(raw.get("source", "")),
            state=str(raw.get("state", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "at": self.at,
            "name": self.name,
            "kind": self.kind,
            "source": self.source,
            "state": self.state,
        }


@dataclass(frozen=True)
class AnchorResolution:
    """Where the recorded span begins, and how confidently.

    ``occurrences`` always lists everything found, including in the ambiguous
    case, so the report can print them and the reader can pick one by ``seq``.
    """

    status: AnchorStatus
    name: str
    row: LoggedRow | None = None
    occurrences: tuple[LoggedRow, ...] = ()

    @property
    def is_usable(self) -> bool:
        """Whether reconciliation can proceed from here."""
        return self.status in (AnchorStatus.OK, AnchorStatus.SELECTED)

    def describe(self) -> str:
        if self.status is AnchorStatus.OK and self.row is not None:
            return f"anchored at {self.name} (seq {self.row.seq})"
        if self.status is AnchorStatus.SELECTED and self.row is not None:
            return (
                f"anchored at the {self.name} you selected (seq {self.row.seq}), "
                f"of {len(self.occurrences)} in the log"
            )
        if self.status is AnchorStatus.MISSING:
            return (
                f"no {self.name} in the event log: this session never had a "
                f"confirmed recording, so there is no span to reconcile"
            )
        listed = ", ".join(
            f"seq {row.seq} at {row.at:.6f}" for row in self.occurrences
        )
        return (
            f"{len(self.occurrences)} {self.name} events in the log ({listed}). "
            f"The recording was started more than once, so which one this XDF "
            f"belongs to is not something this tool will guess. Re-run with "
            f"--anchor-seq to name it."
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "name": self.name,
            "row": None if self.row is None else self.row.to_dict(),
            "occurrences": [row.to_dict() for row in self.occurrences],
        }


@dataclass(frozen=True)
class Pairing:
    """One marker matched to one logged event.

    ``timestamps_agree`` is checked, never used to make the match. The two
    values are written from a single variable in ``EventRecorder.record`` — the
    log line and the marker describe one instant by construction — so a
    disagreement here means something downstream rewrote a timestamp.
    """

    marker: RecordedMarker
    event: LoggedRow
    timestamps_agree: bool

    @property
    def delta(self) -> float:
        """``marker - event``, in seconds. Zero on a healthy session."""
        return self.marker.timestamp - self.event.at

    def to_dict(self) -> dict[str, Any]:
        return {
            "delta_s": self.delta,
            "marker_index": self.marker.index,
            "marker_timestamp": self.marker.timestamp,
            "event_seq": self.event.seq,
            "event_at": self.event.at,
            "name": self.event.name,
            "timestamps_agree": self.timestamps_agree,
        }


@dataclass(frozen=True)
class ReconciliationReport:
    """What the two records agree and disagree about.

    Every category is separate on purpose. A single "mismatches" number would
    put a corrupt marker payload, a dropped marker sample and a rewritten
    timestamp in one bucket, and the reader would have to reconstruct which of
    the three they were looking at.
    """

    anchor: AnchorResolution
    event_count: int
    marker_count: int
    matched: tuple[Pairing, ...] = ()
    timestamp_disagreements: tuple[Pairing, ...] = ()
    #: Events inside the recorded span with no marker. The failure this whole
    #: file exists to detect: a marker that was lost mid-recording.
    events_without_marker: tuple[LoggedRow, ...] = ()
    #: Before the recording was confirmed. Expected, and not a fault.
    events_before_recording: tuple[LoggedRow, ...] = ()
    #: After the last marker — the recording stopped before the session ended.
    #: Also expected.
    events_after_recording: tuple[LoggedRow, ...] = ()
    #: In the XDF but not in the log. Should be impossible: the log line is
    #: written before the marker is pushed.
    markers_without_event: tuple[RecordedMarker, ...] = ()
    #: Markers whose text would not decode. Their own category, never folded
    #: into events_without_marker.
    undecodable_markers: tuple[RecordedMarker, ...] = ()
    #: The events those undecodable markers landed on, by position. Reported so
    #: an event is not also counted as unmatched when the marker for it exists
    #: but cannot be read.
    events_attributed_to_undecodable: tuple[LoggedRow, ...] = ()

    @property
    def problems(self) -> tuple[str, ...]:
        """Everything that should not have happened, in severity order."""
        found: list[str] = []
        if not self.anchor.is_usable:
            found.append(self.anchor.describe())
        if self.events_without_marker:
            found.append(
                f"{len(self.events_without_marker)} events inside the recorded "
                f"span have no marker in the XDF (first: seq "
                f"{self.events_without_marker[0].seq} "
                f"{self.events_without_marker[0].name!r}). Markers were lost "
                f"while the recording was running."
            )
        if self.markers_without_event:
            found.append(
                f"{len(self.markers_without_event)} markers in the XDF have no "
                f"event in events.jsonl. The log line is written before the "
                f"marker is pushed, so this should not be possible."
            )
        if self.timestamp_disagreements:
            worst = max(abs(pair.delta) for pair in self.timestamp_disagreements)
            found.append(
                f"{len(self.timestamp_disagreements)} matched pairs disagree on "
                f"their timestamp, by up to {worst * 1e6:.1f} us. The marker and "
                f"the log line are written from one value, so something rewrote "
                f"one of them — a few microseconds across every pair is pyxdf's "
                f"clock synchronisation, which load_streams leaves off for "
                f"exactly this reason."
            )
        if self.undecodable_markers:
            found.append(
                f"{len(self.undecodable_markers)} markers could not be decoded. "
                f"Their events are identified by position and listed "
                f"separately; this is a payload problem, not a lost marker."
            )
        return tuple(found)

    @property
    def ok(self) -> bool:
        return not self.problems

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "problems": list(self.problems),
            "anchor": self.anchor.to_dict(),
            "counts": {
                "events": self.event_count,
                "markers": self.marker_count,
                "matched": len(self.matched),
                "timestamp_disagreements": len(self.timestamp_disagreements),
                "events_without_marker": len(self.events_without_marker),
                "events_before_recording": len(self.events_before_recording),
                "events_after_recording": len(self.events_after_recording),
                "markers_without_event": len(self.markers_without_event),
                "undecodable_markers": len(self.undecodable_markers),
                "events_attributed_to_undecodable": len(
                    self.events_attributed_to_undecodable
                ),
            },
            "events_without_marker": [
                row.to_dict() for row in self.events_without_marker
            ],
            "markers_without_event": [
                {"index": m.index, "timestamp": m.timestamp, "name": m.name}
                for m in self.markers_without_event
            ],
            "undecodable_markers": [
                {"index": m.index, "timestamp": m.timestamp, "text": m.text}
                for m in self.undecodable_markers
            ],
            "events_attributed_to_undecodable": [
                row.to_dict() for row in self.events_attributed_to_undecodable
            ],
            "timestamp_disagreements": [
                pair.to_dict() for pair in self.timestamp_disagreements
            ],
        }


@dataclass(frozen=True)
class SessionPaths:
    """Where one session's two records live."""

    directory: Path
    events: Path
    xdf: Path

    @classmethod
    def for_session(
        cls,
        directory: str | Path,
        *,
        events_name: str = "events.jsonl",
        recording_name: str = "session.xdf",
    ) -> SessionPaths:
        root = Path(directory)
        return cls(
            directory=root, events=root / events_name, xdf=root / recording_name
        )


def load_events(path: str | Path) -> tuple[LoggedRow, ...]:
    """Read ``events.jsonl`` in file order, which is ``seq`` order.

    Never sorted. ``seq`` is assigned in the order the FSM produced the rows,
    and the timestamps are non-decreasing rather than increasing, so any sort
    would be free licence to reorder a burst.
    """
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as error:
        raise XdfError(f"Cannot read {target}: {error}") from error

    rows: list[LoggedRow] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append(LoggedRow.from_json(json.loads(line)))
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            raise XdfError(
                f"{target} line {number} is not a usable event record: {error}"
            ) from error
    return tuple(rows)


def resolve_anchor(
    events: Sequence[LoggedRow],
    *,
    name: str = DEFAULT_ANCHOR,
    seq: int | None = None,
) -> AnchorResolution:
    """Find the one event the recorded span starts at, or say why there isn't one.

    Missing and ambiguous are both first-class outcomes with their own status,
    never a fallback to "the first one" or to "the start of the file". A
    session that stalled and was restarted has two ``RECORDING_CONFIRMED``
    events and probably two recordings; choosing between them is the reader's
    call, made with ``seq``.
    """
    occurrences = tuple(row for row in events if row.name == name)

    if seq is not None:
        chosen = next((row for row in occurrences if row.seq == seq), None)
        if chosen is None:
            available = [row.seq for row in occurrences]
            raise XdfError(
                f"No {name} event with seq {seq} in the log. Available: "
                f"{available or 'none'}."
            )
        return AnchorResolution(
            status=AnchorStatus.SELECTED,
            name=name,
            row=chosen,
            occurrences=occurrences,
        )

    if not occurrences:
        return AnchorResolution(status=AnchorStatus.MISSING, name=name)
    if len(occurrences) > 1:
        return AnchorResolution(
            status=AnchorStatus.AMBIGUOUS, name=name, occurrences=occurrences
        )
    return AnchorResolution(
        status=AnchorStatus.OK,
        name=name,
        row=occurrences[0],
        occurrences=occurrences,
    )


def reconcile(
    events: Sequence[LoggedRow],
    markers: Sequence[RecordedMarker],
    *,
    anchor_name: str = DEFAULT_ANCHOR,
    anchor_seq: int | None = None,
    timestamp_tolerance: float = 0.0,
    codec: MarkerCodec | None = None,
) -> ReconciliationReport:
    """Align the marker stream against the event log and report every category.

    The alignment is a single forward pass over both sequences in recorded
    order. It never looks up an event by timestamp, and it never reorders
    either side.
    """
    _ = codec  # names come pre-decoded on RecordedMarker; kept for symmetry
    anchor = resolve_anchor(events, name=anchor_name, seq=anchor_seq)
    if not anchor.is_usable:
        # No window means no alignment. Reporting counts alone would invite the
        # reader to compare 56 against 34 and draw a conclusion, which is
        # exactly the arithmetic this file exists to prevent.
        return ReconciliationReport(
            anchor=anchor,
            event_count=len(events),
            marker_count=len(markers),
            undecodable_markers=tuple(m for m in markers if m.marker is None),
        )

    assert anchor.row is not None
    start = next(
        index for index, row in enumerate(events) if row.seq == anchor.row.seq
    )
    window = list(events[start:])

    matched: list[Pairing] = []
    disagreements: list[Pairing] = []
    missing_markers: list[LoggedRow] = []
    markers_without_event: list[RecordedMarker] = []
    undecodable: list[RecordedMarker] = []
    attributed: list[LoggedRow] = []

    cursor = 0
    for marker in markers:
        if marker.marker is None:
            # It occupies a position but cannot claim a name. The event it
            # lands on is attributed to it rather than counted as unmatched:
            # its marker exists, it just cannot be read.
            undecodable.append(marker)
            if cursor < len(window):
                attributed.append(window[cursor])
                cursor += 1
            continue

        ahead = cursor
        while ahead < len(window) and window[ahead].name != marker.name:
            ahead += 1
        if ahead == len(window):
            # Nothing left in the log carries this name. The cursor does not
            # move: a stray marker must not consume an event that a later
            # marker legitimately matches.
            markers_without_event.append(marker)
            continue

        missing_markers.extend(window[cursor:ahead])
        event = window[ahead]
        cursor = ahead + 1
        # Exact by default, because the two values come from one variable in
        # EventRecorder.record. A tolerance is offered for a future setup whose
        # streams genuinely need clock synchronisation, not to paper over a
        # difference that should not exist.
        pair = Pairing(
            marker=marker,
            event=event,
            timestamps_agree=abs(marker.timestamp - event.at) <= timestamp_tolerance,
        )
        matched.append(pair)
        if not pair.timestamps_agree:
            disagreements.append(pair)

    return ReconciliationReport(
        anchor=anchor,
        event_count=len(events),
        marker_count=len(markers),
        matched=tuple(matched),
        timestamp_disagreements=tuple(disagreements),
        events_without_marker=tuple(missing_markers),
        events_before_recording=tuple(events[:start]),
        # Everything after the last event a marker matched. The recording
        # stopped before the session did, so these have nowhere to be.
        events_after_recording=tuple(window[cursor:]),
        markers_without_event=tuple(markers_without_event),
        undecodable_markers=tuple(undecodable),
        events_attributed_to_undecodable=tuple(attributed),
    )


def reconcile_session(
    paths: SessionPaths,
    *,
    marker_stream_name: str | None = None,
    anchor_name: str = DEFAULT_ANCHOR,
    anchor_seq: int | None = None,
    timestamp_tolerance: float = 0.0,
    synchronize_clocks: bool = False,
) -> tuple[ReconciliationReport, tuple[RecordedMarker, ...], list[dict[str, Any]]]:
    """Load both records for one session and reconcile them.

    Timestamps are read as recorded. See :func:`load_streams` for why pyxdf's
    clock synchronisation is off: it rewrites every marker by microseconds, and
    reconciliation would then be comparing a corrected number against the
    original one it was corrected from.
    """
    events = load_events(paths.events)
    streams = load_streams(paths.xdf, synchronize_clocks=synchronize_clocks)
    marker_stream = select_stream(
        streams, name=marker_stream_name, stream_type=DEFAULT_MARKER_TYPE
    )
    markers = decode_markers(marker_stream)
    report = reconcile(
        events,
        markers,
        anchor_name=anchor_name,
        anchor_seq=anchor_seq,
        timestamp_tolerance=timestamp_tolerance,
    )
    return report, markers, streams


def format_report(
    report: ReconciliationReport, *, verbose: bool = False
) -> Iterable[str]:
    """Render the report as lines, with every category on its own line."""
    yield f"  {report.anchor.describe()}"
    yield ""
    yield f"  events.jsonl rows            {report.event_count}"
    yield f"  XDF marker samples           {report.marker_count}"
    yield ""
    yield f"  matched                      {len(report.matched)}"
    yield f"  events before recording      {len(report.events_before_recording)}"
    yield f"  events after recording       {len(report.events_after_recording)}"
    yield f"  events without a marker      {len(report.events_without_marker)}"
    yield f"  markers without an event     {len(report.markers_without_event)}"
    yield f"  markers undecodable          {len(report.undecodable_markers)}"
    yield (
        f"  events behind those markers  "
        f"{len(report.events_attributed_to_undecodable)}"
    )
    yield f"  timestamp disagreements      {len(report.timestamp_disagreements)}"

    if verbose or report.events_without_marker:
        for row in report.events_without_marker[:20]:
            yield f"    no marker: seq {row.seq} {row.name!r} at {row.at:.6f}"
    if verbose or report.undecodable_markers:
        for marker in report.undecodable_markers[:20]:
            yield (
                f"    undecodable: marker {marker.index} at "
                f"{marker.timestamp:.6f}: {marker.text!r}"
            )
    if verbose or report.timestamp_disagreements:
        for pair in report.timestamp_disagreements[:20]:
            yield (
                f"    timestamp: seq {pair.event.seq} {pair.event.name!r} "
                f"log={pair.event.at:.9f} xdf={pair.marker.timestamp:.9f} "
                f"delta={pair.delta * 1e6:+.1f} us"
            )
