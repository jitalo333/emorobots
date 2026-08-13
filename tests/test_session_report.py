"""Reconciling ``events.jsonl`` against the XDF marker stream.

The two cases this file exists for are the ones a reader of the report must
never have to disentangle: an undecodable marker is not a missing marker, and a
window that cannot be established is not a window of zero.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from emorobots.acquisition.session_report import (
    AnchorStatus,
    LoggedRow,
    load_events,
    reconcile,
    resolve_anchor,
)
from emorobots.acquisition.xdf_io import RecordedMarker, XdfError, decode_markers
from emorobots.core.markers import Marker, MarkerCodec

CODEC = MarkerCodec()


def row(seq: int, name: str, at: float) -> LoggedRow:
    return LoggedRow(seq=seq, at=at, name=name, kind="local", source="pc", state="S")


def marker(index: int, name: str | None, at: float, text: str | None = None):
    """A recorded marker; ``name=None`` builds an undecodable one."""
    if name is None:
        return RecordedMarker(
            index=index, timestamp=at, text=text or "{broken", marker=None
        )
    return RecordedMarker(
        index=index,
        timestamp=at,
        text=CODEC.encode(Marker(name=name)),
        marker=Marker(name=name),
    )


def session():
    """A short healthy session: 3 events before recording, 4 recorded, 2 after."""
    events = [
        row(1, "SESSION_STARTED", 100.0),
        row(2, "ADVANCE", 100.1),
        row(3, "SUBJECT_KEY", 100.2),
        row(4, "RECORDING_CONFIRMED", 100.3),
        row(5, "START_STIMULUS", 100.3),
        row(6, "STATE_CHANGED", 100.3),
        row(7, "STIMULUS_STARTED", 100.4),
        row(8, "RECORDING_STOPPED", 100.9),
        row(9, "SESSION_DONE", 101.0),
    ]
    markers = [
        marker(0, "RECORDING_CONFIRMED", 100.3),
        marker(1, "START_STIMULUS", 100.3),
        marker(2, "STATE_CHANGED", 100.3),
        marker(3, "STIMULUS_STARTED", 100.4),
    ]
    return events, markers


# -- the healthy case --------------------------------------------------------


def test_a_healthy_session_reconciles_despite_unequal_counts():
    """9 rows against 4 markers is correct, not a discrepancy.

    Recording starts part-way through and stops before the session ends, so the
    log is a superset by construction. A tool that compared the two totals would
    call every healthy session broken.
    """
    events, markers = session()

    report = reconcile(events, markers)

    assert report.ok, report.problems
    assert report.event_count == 9
    assert report.marker_count == 4
    assert len(report.matched) == 4
    assert len(report.events_before_recording) == 3
    assert len(report.events_after_recording) == 2
    assert report.events_without_marker == ()


def test_a_burst_sharing_one_timestamp_reconciles_as_three_events():
    """The property requirement 6 is about, at the point where it first bites.

    Three events at 100.3 are three events. Anything that deduplicated on the
    timestamp would match one and report the other two as lost markers.
    """
    events, markers = session()

    report = reconcile(events, markers)

    burst = [pair for pair in report.matched if pair.marker.timestamp == 100.3]
    assert len(burst) == 3
    assert [pair.event.seq for pair in burst] == [4, 5, 6]
    assert [pair.event.name for pair in burst] == [
        "RECORDING_CONFIRMED",
        "START_STIMULUS",
        "STATE_CHANGED",
    ]


# -- undecodable markers are their own category ------------------------------


def test_an_undecodable_marker_is_not_reported_as_a_missing_marker():
    """The two failure modes must never share a line in the report.

    A marker whose payload will not decode and a marker that was never recorded
    have different causes and different fixes. Folding the first into
    ``events_without_marker`` would tell the reader that the marker stream lost
    a sample, which is a much more serious claim than the truth.
    """
    events, markers = session()
    markers[1] = marker(1, None, 100.3, text='{"e":')  # START_STIMULUS, corrupted

    report = reconcile(events, markers)

    assert len(report.undecodable_markers) == 1
    assert report.undecodable_markers[0].text == '{"e":'
    # The event behind it is attributed, not counted as unmatched.
    assert [r.seq for r in report.events_attributed_to_undecodable] == [5]
    assert report.events_without_marker == ()
    # It is still a problem, but a problem that names itself correctly.
    assert not report.ok
    assert any("could not be decoded" in problem for problem in report.problems)
    assert not any("no marker in the XDF" in problem for problem in report.problems)


def test_the_alignment_survives_an_undecodable_marker_in_the_middle():
    """The markers after it must still match their own events."""
    events, markers = session()
    markers[1] = marker(1, None, 100.3)

    report = reconcile(events, markers)

    assert [pair.event.seq for pair in report.matched] == [4, 6, 7]
    assert len(report.matched) + len(report.undecodable_markers) == 4


def test_a_trailing_undecodable_marker_is_attributed_to_the_next_event():
    """Attribution is positional, and is labelled as an inference.

    The marker cannot say what it was, so the next unconsumed event is the best
    available answer — reported under its own heading rather than as a match,
    because it is a guess about identity and the report should say so.
    """
    events, markers = session()
    markers.append(marker(4, None, 101.5))

    report = reconcile(events, markers)

    assert len(report.undecodable_markers) == 1
    assert [r.seq for r in report.events_attributed_to_undecodable] == [8]


def test_an_undecodable_marker_with_no_event_left_attributes_nothing():
    events = session()[0][:7]  # the log ends with the last recorded event
    markers = session()[1] + [marker(4, None, 101.5)]

    report = reconcile(events, markers)

    assert len(report.undecodable_markers) == 1
    assert report.events_attributed_to_undecodable == ()


# -- the real failure --------------------------------------------------------


def test_an_event_with_no_marker_inside_the_span_is_the_reported_failure():
    events, markers = session()
    del markers[2]  # STATE_CHANGED never reached the XDF

    report = reconcile(events, markers)

    assert [r.seq for r in report.events_without_marker] == [6]
    assert not report.ok
    assert any("no marker in the XDF" in problem for problem in report.problems)
    assert report.undecodable_markers == ()


def test_a_marker_with_no_event_is_its_own_category():
    events, markers = session()
    markers.append(marker(4, "NEVER_LOGGED", 100.5))

    report = reconcile(events, markers)

    assert [m.name for m in report.markers_without_event] == ["NEVER_LOGGED"]
    assert len(report.matched) == 4
    assert any("no event in events.jsonl" in p for p in report.problems)


def test_a_stray_marker_does_not_consume_an_event_a_later_marker_needs():
    events, markers = session()
    markers.insert(1, marker(9, "NEVER_LOGGED", 100.3))

    report = reconcile(events, markers)

    assert len(report.markers_without_event) == 1
    assert len(report.matched) == 4
    assert report.events_without_marker == ()


def test_a_rewritten_timestamp_is_caught_exactly():
    events, markers = session()
    markers[3] = marker(3, "STIMULUS_STARTED", 100.4 + 1.2e-5)

    report = reconcile(events, markers)

    assert len(report.timestamp_disagreements) == 1
    disagreement = report.timestamp_disagreements[0]
    assert disagreement.delta == pytest.approx(1.2e-5)
    assert any("disagree on" in problem for problem in report.problems)


def test_a_tolerance_is_available_for_a_genuinely_multi_host_setup():
    events, markers = session()
    markers[3] = marker(3, "STIMULUS_STARTED", 100.4 + 1.2e-5)

    report = reconcile(events, markers, timestamp_tolerance=1e-4)

    assert report.timestamp_disagreements == ()
    assert report.ok


# -- the anchor --------------------------------------------------------------


def test_one_anchor_is_the_normal_case():
    events, _ = session()

    anchor = resolve_anchor(events)

    assert anchor.status is AnchorStatus.OK
    assert anchor.is_usable
    assert anchor.row is not None and anchor.row.seq == 4


def test_a_missing_anchor_is_an_explicit_condition_not_an_empty_window():
    """A session that never confirmed a recording has nothing to reconcile.

    Falling back to "start at the top of the file" would produce a report full
    of events without markers, which reads as catastrophic data loss instead of
    as a session that never started recording.
    """
    events = [r for r in session()[0] if r.name != "RECORDING_CONFIRMED"]

    anchor = resolve_anchor(events)
    assert anchor.status is AnchorStatus.MISSING
    assert not anchor.is_usable
    assert "never had a confirmed recording" in anchor.describe()

    report = reconcile(events, session()[1])
    assert not report.ok
    # No alignment was attempted, so nothing is claimed about the markers.
    assert report.matched == ()
    assert report.events_without_marker == ()
    assert any("no RECORDING_CONFIRMED" in problem for problem in report.problems)


def test_two_anchors_refuse_to_be_guessed_between():
    """A session that stalled and was restarted has two, and probably two files."""
    events, markers = session()
    events.insert(7, row(7, "RECORDING_CONFIRMED", 100.45))

    anchor = resolve_anchor(events)

    assert anchor.status is AnchorStatus.AMBIGUOUS
    assert not anchor.is_usable
    assert len(anchor.occurrences) == 2
    assert "--anchor-seq" in anchor.describe()

    report = reconcile(events, markers)
    assert not report.ok
    assert report.matched == ()


def test_naming_the_anchor_resolves_the_ambiguity():
    events, markers = session()
    events.insert(7, row(7, "RECORDING_CONFIRMED", 100.45))

    report = reconcile(events, markers, anchor_seq=4)

    assert report.anchor.status is AnchorStatus.SELECTED
    assert report.anchor.is_usable
    assert report.anchor.row is not None and report.anchor.row.seq == 4
    assert len(report.matched) == 4


def test_naming_an_anchor_that_does_not_exist_is_an_error():
    events, markers = session()

    with pytest.raises(XdfError, match="seq 999"):
        reconcile(events, markers, anchor_seq=999)


def test_undecodable_markers_are_still_reported_without_a_usable_anchor():
    """The count a reader needs most is the one that survives a missing window."""
    events = [r for r in session()[0] if r.name != "RECORDING_CONFIRMED"]
    markers = [marker(0, None, 100.3)]

    report = reconcile(events, markers)

    assert len(report.undecodable_markers) == 1


# -- reading the log ---------------------------------------------------------


def test_events_are_read_in_file_order_and_never_sorted(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(
                {
                    "seq": seq,
                    "at": at,
                    "name": name,
                    "kind": "local",
                    "source": "pc",
                    "state": "S",
                }
            )
            for seq, name, at in [
                (1, "A", 100.5),
                (2, "B", 100.5),
                (3, "C", 100.4),  # out of time order; seq is the order
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rows = load_events(path)

    assert [r.seq for r in rows] == [1, 2, 3]
    assert [r.name for r in rows] == ["A", "B", "C"]


def test_a_malformed_line_names_its_line_number(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text('{"seq": 1, "at": 1.0, "name": "A"}\nnot json\n', encoding="utf-8")

    with pytest.raises(XdfError, match="line 2"):
        load_events(path)


def test_decoded_markers_feed_the_reconciliation_unchanged():
    """The bridge between xdf_io and this module, over a real marker stream."""
    stream = {
        "info": {
            "name": ["M"],
            "type": ["Markers"],
            "channel_count": ["1"],
            "nominal_srate": ["0.0"],
        },
        "time_stamps": np.asarray([100.3, 100.3, 100.3, 100.4]),
        "time_series": [
            [CODEC.encode(Marker(name="RECORDING_CONFIRMED"))],
            [CODEC.encode(Marker(name="START_STIMULUS", fields={"trial_index": 0}))],
            [CODEC.encode(Marker(name="STATE_CHANGED"))],
            [CODEC.encode(Marker(name="STIMULUS_STARTED"))],
        ],
    }
    events, _ = session()

    report = reconcile(events, decode_markers(stream))

    assert report.ok, report.problems
    assert len(report.matched) == 4
