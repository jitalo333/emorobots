"""The event log: two files, one marker sink, and timestamps that are carried.

The test that matters most here is
``test_the_marker_timestamp_is_the_arrival_stamp_not_the_write_time``. Every
other guarantee in this file is recoverable after the fact; a marker placed at
dequeue time is a silent, uniform bias in the XDF that no later analysis can
detect or undo.
"""

from __future__ import annotations

import csv
import json

import pytest

from emorobots.core.event_log import (
    CSV_COLUMNS,
    EventRecorder,
    LoggedEvent,
    NullMarkerSink,
    RecorderClosedError,
)
from emorobots.core.markers import MarkerCodec
from helpers import FakeClock


@pytest.fixture
def sink() -> NullMarkerSink:
    return NullMarkerSink()


@pytest.fixture
def recorder(tmp_path, sink) -> EventRecorder:
    with EventRecorder(tmp_path / "session", sink=sink) as instance:
        yield instance


def read_jsonl(recorder: EventRecorder) -> list[dict]:
    text = recorder.jsonl_path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line]


def read_csv(recorder: EventRecorder) -> list[dict[str, str]]:
    with recorder.csv_path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


# -- timestamps --------------------------------------------------------------


def test_the_marker_timestamp_is_the_arrival_stamp_not_the_write_time(
    recorder, sink
):
    """The stamp taken when the bytes landed, not the one at push time.

    The clock is read several times between arrival and write, exactly as the
    drain loop would. If the recorder or the sink took its own reading, the
    emitted timestamp would be one of those later values rather than 1000.0.
    """
    clock = FakeClock(start=1000.0, step=0.25)
    arrived_at = clock()  # the reader thread stamps the chunk
    for _ in range(5):
        clock()  # queueing, draining, dispatching -- all after the fact

    recorder.record(
        "STIMULUS_STARTED",
        at=arrived_at,
        kind="message",
        source="robot",
        state="AWAITING_STIMULUS_START",
        payload={"trial_index": 0},
    )

    (_, timestamp) = sink.emitted[0]
    assert timestamp == 1000.0
    assert timestamp != clock.value
    assert read_jsonl(recorder)[0]["at"] == 1000.0


def test_recording_without_a_timestamp_is_a_type_error(recorder):
    with pytest.raises(TypeError):
        recorder.record(  # type: ignore[call-arg]
            "X", kind="local", source="pc", state="IDLE"
        )


def test_emitting_a_marker_without_a_timestamp_is_a_type_error(sink):
    with pytest.raises(TypeError):
        sink.emit('{"e":"X"}')  # type: ignore[call-arg]


def test_events_sharing_one_timestamp_are_n_events_not_one(recorder, sink):
    """A burst arrives on one stamp. It must reconcile as N, in arrival order."""
    for name in ("gaze_shift", "head_tilt", "torso_lean"):
        recorder.record(
            "STIMULUS_MILESTONE",
            at=2000.0,
            kind="message",
            source="robot",
            state="STIMULUS_RUNNING",
            payload={"trial_index": 1, "milestone_name": name},
        )

    rows = read_jsonl(recorder)
    assert recorder.count == 3
    assert len(sink.emitted) == 3
    assert [row["seq"] for row in rows] == [1, 2, 3]
    assert {row["at"] for row in rows} == {2000.0}
    assert [row["payload"]["milestone_name"] for row in rows] == [
        "gaze_shift",
        "head_tilt",
        "torso_lean",
    ]


def test_seq_is_the_identity_and_the_order(recorder):
    for index in range(4):
        recorder.record(
            f"E{index}", at=50.0, kind="local", source="pc", state="IDLE"
        )

    assert [row["seq"] for row in read_jsonl(recorder)] == [1, 2, 3, 4]


# -- file contents -----------------------------------------------------------


def test_jsonl_carries_the_full_payload_and_both_timestamps(recorder):
    recorder.record(
        "STIMULUS_ENDED",
        at=1500.5,
        kind="message",
        source="robot",
        state="STIMULUS_RUNNING",
        payload={"trial_index": 2, "is_last": True},
        origin_time=1499.75,
        message_id="rb-0007",
        in_reply_to="pc-0003",
    )

    (row,) = read_jsonl(recorder)
    assert row == {
        "seq": 1,
        "at": 1500.5,
        "name": "STIMULUS_ENDED",
        "kind": "message",
        "source": "robot",
        "state": "STIMULUS_RUNNING",
        "origin_time": 1499.75,
        "message_id": "rb-0007",
        "in_reply_to": "pc-0003",
        "payload": {"trial_index": 2, "is_last": True},
    }


def test_csv_has_the_declared_columns_and_a_json_payload_cell(recorder):
    recorder.record(
        "STIMULUS_MILESTONE",
        at=10.0,
        kind="message",
        source="robot",
        state="STIMULUS_RUNNING",
        payload={"milestone_name": "gaze_shift"},
    )

    (row,) = read_csv(recorder)
    assert list(row) == list(CSV_COLUMNS)
    assert json.loads(row["payload"]) == {"milestone_name": "gaze_shift"}
    assert row["seq"] == "1"


def test_a_timestamp_survives_the_csv_round_trip_exactly(recorder):
    at = 1234.5678901234567

    recorder.record("X", at=at, kind="local", source="pc", state="IDLE")

    assert float(read_csv(recorder)[0]["at"]) == at


def test_every_line_is_flushed_as_it_is_written(recorder):
    """A crash must not cost the timeline written so far."""
    recorder.record("X", at=1.0, kind="local", source="pc", state="IDLE")

    assert len(read_jsonl(recorder)) == 1


def test_milestone_names_are_written_verbatim(recorder):
    weird = "  Gaze/Shift #2 (left) é  "

    recorder.record(
        "STIMULUS_MILESTONE",
        at=1.0,
        kind="message",
        source="robot",
        state="STIMULUS_RUNNING",
        payload={"milestone_name": weird},
    )

    assert read_jsonl(recorder)[0]["payload"]["milestone_name"] == weird


# -- marker sink -------------------------------------------------------------


def test_every_event_reaches_the_marker_sink(recorder, sink):
    for name in ("A", "B", "C"):
        recorder.record(name, at=1.0, kind="local", source="pc", state="IDLE")

    codec = MarkerCodec()
    assert [codec.decode(text).name for text, _ in sink.emitted] == ["A", "B", "C"]


def test_the_marker_carries_the_payload(recorder, sink):
    recorder.record(
        "STIMULUS_STARTED",
        at=1.0,
        kind="message",
        source="robot",
        state="IDLE",
        payload={"trial_index": 4},
    )

    marker = MarkerCodec().decode(sink.emitted[0][0])
    assert marker.name == "STIMULUS_STARTED"
    assert marker.get("trial_index") == 4


def test_an_unencodable_payload_costs_the_fields_not_the_marker(recorder, sink):
    """A gap in the marker stream is invisible in the XDF. A bare name is not."""
    recorder.record(
        "ODD",
        at=9.0,
        kind="local",
        source="pc",
        state="IDLE",
        payload={"thing": object()},
    )

    marker = MarkerCodec().decode(sink.emitted[0][0])
    assert marker.name == "ODD"
    assert marker.fields == {}
    assert read_jsonl(recorder)[0]["seq"] == 1


# -- lifecycle ---------------------------------------------------------------


def test_closing_is_idempotent_and_closes_the_sink(tmp_path, sink):
    recorder = EventRecorder(tmp_path / "s", sink=sink)
    recorder.close()
    recorder.close()

    assert recorder.is_closed
    assert sink.is_closed


def test_recording_after_close_raises_rather_than_silently_dropping(tmp_path, sink):
    recorder = EventRecorder(tmp_path / "s", sink=sink)
    recorder.close()

    with pytest.raises(RecorderClosedError):
        recorder.record("X", at=1.0, kind="local", source="pc", state="IDLE")


def test_a_non_finite_timestamp_is_refused():
    with pytest.raises(ValueError, match="finite"):
        LoggedEvent(
            seq=1,
            at=float("nan"),
            name="X",
            kind="local",
            source="pc",
            state="IDLE",
        )
