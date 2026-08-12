"""Stream discovery refuses to guess.

The prototype took ``resolve_byprop("type", "EEG")[0]``. Two amplifiers on one
network make that a coin flip whose result is a complete, plausible recording
of the wrong subject — and nothing in the XDF says so afterwards. Every test
here is about that refusal.
"""

from __future__ import annotations

import pytest

from emorobots.acquisition.lsl_discovery import (
    AmbiguousStreamError,
    StreamDescription,
    StreamNotFoundError,
    missing_streams,
    resolve_by_name,
    resolve_by_type,
)


class FakeInfo:
    def __init__(self, name: str, stream_type: str = "EEG", source: str = "") -> None:
        self._name = name
        self._type = stream_type
        self._source = source or f"{name}_src"

    def name(self) -> str:
        return self._name

    def type(self) -> str:
        return self._type

    def channel_count(self) -> int:
        return 8

    def nominal_srate(self) -> float:
        return 250.0

    def source_id(self) -> str:
        return self._source

    def hostname(self) -> str:
        return "test-host"


def resolver(*infos: FakeInfo):
    def resolve(prop: str, value: str, timeout: float):
        if prop == "name":
            return [info for info in infos if info.name() == value]
        return [info for info in infos if info.type() == value]

    return resolve


def test_resolve_by_name_returns_the_one_match():
    info = resolve_by_name("CAP_A", timeout=0.01, resolve=resolver(FakeInfo("CAP_A")))
    assert info.name() == "CAP_A"


def test_missing_stream_says_which_name_and_where_to_fix_it():
    with pytest.raises(StreamNotFoundError, match="CAP_A"):
        resolve_by_name("CAP_A", timeout=0.01, resolve=resolver(FakeInfo("CAP_B")))


def test_two_streams_with_one_name_is_an_error_not_a_choice():
    duplicates = resolver(
        FakeInfo("CAP_A", source="one"), FakeInfo("CAP_A", source="two")
    )
    with pytest.raises(AmbiguousStreamError, match="one"):
        resolve_by_name("CAP_A", timeout=0.01, resolve=duplicates)


def test_resolve_by_type_never_silently_takes_the_first():
    """The prototype's ``by_type['EEG'][0]``, refused."""
    two_caps = resolver(FakeInfo("CAP_A"), FakeInfo("CAP_B"))
    with pytest.raises(AmbiguousStreamError, match="Name the one"):
        resolve_by_type("EEG", timeout=0.01, resolve=two_caps)

    # With a name it is unambiguous again.
    info = resolve_by_type("EEG", name="CAP_B", timeout=0.01, resolve=two_caps)
    assert info.name() == "CAP_B"


def test_missing_streams_reports_absent_names_in_order():
    present = resolver(FakeInfo("CAP_A"), FakeInfo("MARKERS", "Markers"))
    assert (
        missing_streams(
            ["CAP_A", "GONE", "MARKERS", "ALSO_GONE"], timeout=0.01, resolve=present
        )
        == ["GONE", "ALSO_GONE"]
    )


def test_stream_description_carries_what_metadata_needs():
    described = StreamDescription.from_info(FakeInfo("CAP_A"))
    assert described.to_dict() == {
        "name": "CAP_A",
        "type": "EEG",
        "channel_count": 8,
        "nominal_srate": 250.0,
        "source_id": "CAP_A_src",
        "hostname": "test-host",
    }
