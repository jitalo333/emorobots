"""The RCS client: split deadlines, whitespace refusal, evidence over trust.

LabRecorder acknowledges nothing, so every claim this client makes is made by
watching the file system. The tests below pin the three claims that cost a
session when they are wrong.
"""

from __future__ import annotations

import os

import pytest

from emorobots.acquisition.labrecorder import (
    LabRecorderError,
    RcsClient,
    newest_recording,
    validate_rcs_path,
)


class Waiter:
    """A ``wait`` that advances a file instead of advancing the clock.

    Each call runs the next scripted step, so "the file appears on the third
    poll" is expressed without any real waiting and without a race. Once the
    script runs out the last step repeats, so a test that says "and then it
    keeps growing" does not have to count polls.
    """

    def __init__(self, *steps) -> None:
        self.steps = list(steps)
        self.calls = 0

    def __call__(self, seconds: float) -> bool:
        self.calls += 1
        if not self.steps:
            return False
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if step is not None:
            step()
        return False


def client(wait) -> RcsClient:
    return RcsClient("127.0.0.1", 0, wait=wait)


def nothing_missing(names):
    return []


def test_a_path_with_a_space_is_refused_with_the_reason(tmp_path):
    spaced = tmp_path / "My Data"
    with pytest.raises(LabRecorderError, match="whitespace"):
        validate_rcs_path(spaced)


def test_validation_looks_at_the_absolute_path(tmp_path, monkeypatch):
    """A clean relative root under a directory with spaces is still broken.

    ``data/sessions`` looks fine and resolves to something LabRecorder will
    truncate at the first space. The check has to happen on what goes on the
    wire.
    """
    spaced_root = tmp_path / "Aclara Docs"
    spaced_root.mkdir()
    monkeypatch.chdir(spaced_root)
    with pytest.raises(LabRecorderError, match="whitespace"):
        validate_rcs_path("data/sessions")


def test_expected_streams_are_checked_before_the_file_is_believed(tmp_path):
    """A growing file is never on its own evidence of the right recording."""
    target = tmp_path / "session.xdf"
    target.write_bytes(b"growing")
    rcs = client(Waiter())

    with pytest.raises(LabRecorderError, match=r"missing.*EEG_A|not on the network"):
        rcs.wait_until_recording(
            target,
            expected_streams=["EEG_A", "MARKERS"],
            verify_streams=lambda names: ["EEG_A"],
        )


def test_a_late_file_still_gets_a_full_growth_budget(tmp_path):
    """The off-by-one-budget bug from the prototype, pinned.

    The prototype spent one deadline across both waits, so a file that appeared
    late left nothing to confirm growth with and a healthy recording was
    declared failed. Each phase has its own budget now: the file appears on the
    third poll and growth is still confirmed.
    """
    target = tmp_path / "session.xdf"

    def appear():
        target.write_bytes(b"header")

    def grow():
        target.write_bytes(b"header" + b"x" * 32)

    waiter = Waiter(None, None, appear, grow)
    rcs = client(waiter)

    confirmed = rcs.wait_until_recording(
        target,
        expected_streams=["EEG_A"],
        verify_streams=nothing_missing,
        appear_timeout_s=60.0,
        growth_timeout_s=60.0,
    )
    assert confirmed == target


def test_a_file_that_never_grows_is_a_failure(tmp_path):
    target = tmp_path / "session.xdf"
    target.write_bytes(b"header")
    rcs = client(Waiter())

    with pytest.raises(LabRecorderError, match="did not grow"):
        rcs.wait_until_recording(
            target,
            expected_streams=[],
            verify_streams=nothing_missing,
            growth_timeout_s=0.05,
        )


def test_a_diverging_filename_is_a_rescan_not_a_failure(tmp_path):
    """Predicting LabRecorder's filename is best-effort, and it renames files."""
    written = tmp_path / "session_old1.xdf"
    written.write_bytes(b"header")
    size = {"n": 6}

    def grow():
        size["n"] += 8
        written.write_bytes(b"x" * size["n"])

    rcs = client(Waiter(grow))
    confirmed = rcs.wait_until_recording(
        tmp_path / "session.xdf",
        expected_streams=[],
        verify_streams=nothing_missing,
        appear_timeout_s=0.05,
        growth_timeout_s=5.0,
    )
    assert confirmed == written


def test_a_missing_recording_says_what_usually_causes_it(tmp_path):
    rcs = client(Waiter())
    with pytest.raises(LabRecorderError, match="select all"):
        rcs.wait_until_recording(
            tmp_path / "session.xdf",
            expected_streams=[],
            verify_streams=nothing_missing,
            appear_timeout_s=0.05,
        )


def test_the_flush_is_confirmed_by_the_file_going_quiet(tmp_path):
    target = tmp_path / "session.xdf"
    target.write_bytes(b"header")

    def grow():
        target.write_bytes(b"header" + b"x" * 8)

    rcs = client(Waiter(grow))
    assert rcs.wait_until_flushed(target, timeout_s=60.0, quiet_s=0.0) is True


def test_a_file_that_never_settles_reports_false_rather_than_terminating(tmp_path):
    """Never a reason to kill LabRecorder: a footer-less XDF is worse."""
    target = tmp_path / "session.xdf"
    target.write_bytes(b"")
    size = {"n": 0}

    def grow():
        size["n"] += 8
        target.write_bytes(b"x" * size["n"])

    rcs = client(Waiter(grow))
    assert rcs.wait_until_flushed(target, timeout_s=0.2, quiet_s=1.0) is False


def test_set_filename_refuses_whitespace_in_an_option(tmp_path):
    rcs = RcsClient("127.0.0.1", 0, wait=lambda _s: True)
    with pytest.raises(LabRecorderError, match="whitespace"):
        rcs.set_filename(root=tmp_path, template="my session.xdf")


def test_newest_recording_picks_the_most_recent(tmp_path):
    old = tmp_path / "a.xdf"
    new = tmp_path / "b.xdf"
    old.write_bytes(b"1")
    new.write_bytes(b"2")
    os.utime(old, (1, 1))
    assert newest_recording(tmp_path) == new
    assert newest_recording(tmp_path / "nope") is None
