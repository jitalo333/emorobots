"""Marker encoding: compact, round-trippable, and filterable on fields."""

from __future__ import annotations

import json

import pytest

from emorobots.core.markers import (
    EVENT_KEY,
    Marker,
    MarkerCodec,
    MarkerDecodeError,
    MarkerEncodeError,
)


@pytest.fixture
def codec() -> MarkerCodec:
    return MarkerCodec()


def test_encodes_the_event_name_under_the_event_key(codec):
    text = codec.encode(Marker("STIMULUS_STARTED", {"trial_index": 3}))

    assert json.loads(text) == {EVENT_KEY: "STIMULUS_STARTED", "trial_index": 3}


def test_encoding_is_compact_and_single_line(codec):
    text = codec.encode(Marker("STIMULUS_MILESTONE", {"milestone_name": "gaze_shift"}))

    assert " " not in text
    assert "\n" not in text


def test_event_name_is_never_abbreviated(codec):
    """One vocabulary across events.jsonl and the XDF, so they reconcile 1:1."""
    marker = codec.decode(codec.encode(Marker("STIMULUS_STARTED")))

    assert marker.name == "STIMULUS_STARTED"


def test_round_trips_payload_fields(codec):
    original = Marker(
        "STIMULUS_ENDED", {"trial_index": 2, "is_last": True, "note": "ünïcode"}
    )

    assert codec.decode(codec.encode(original)) == original


def test_fields_are_read_only():
    marker = Marker("X", {"a": 1})

    with pytest.raises(TypeError):
        marker.fields["a"] = 2  # type: ignore[index]


def test_a_payload_field_colliding_with_the_event_key_is_refused(codec):
    with pytest.raises(MarkerEncodeError, match="reserved"):
        codec.encode(Marker("X", {EVENT_KEY: "shadow"}))


def test_an_unserialisable_payload_is_refused(codec):
    with pytest.raises(MarkerEncodeError, match="JSON-serialisable"):
        codec.encode(Marker("X", {"when": object()}))


@pytest.mark.parametrize(
    "text",
    ["not json", "[1,2]", '{"trial_index":1}', '{"e":7}'],
    ids=["broken", "not-an-object", "no-event-key", "non-string-name"],
)
def test_unusable_markers_raise(codec, text):
    with pytest.raises(MarkerDecodeError):
        codec.decode(text)


def test_matches_filters_on_decoded_fields_not_on_a_prefix(codec):
    """`epoch_around_markers` must not match STIMULUS_STARTED_LATE by prefix."""
    marker = codec.decode(codec.encode(Marker("STIMULUS_STARTED", {"trial_index": 3})))

    assert codec.matches(marker, name="STIMULUS_STARTED")
    assert codec.matches(marker, name="STIMULUS_STARTED", where={"trial_index": 3})
    assert not codec.matches(marker, name="STIMULUS_STARTED_LATE")
    assert not codec.matches(marker, name="STIMULUS_STARTED", where={"trial_index": 4})


def test_matches_with_no_filter_accepts_anything(codec):
    assert codec.matches(Marker("ANYTHING"))
