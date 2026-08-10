"""Playlist loading, validation, and the seeded milestone schedule."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from emorobots.robot.playlist import PlaylistError, load_playlist

VALID = """\
seed: 12345
robot_id: sim-test
instruction_delay_s: 0.5
milestones:
  count_range: [0, 3]
  names: [a, b, c, d, e, f]
trials:
  - id: joy_01
    duration_s: 6.0
  - id: sadness_01
    duration_s: 5.0
  - id: anger_01
    duration_s: 8.0
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "playlist.yaml"
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


@pytest.fixture
def playlist_file(tmp_path: Path) -> Path:
    return _write(tmp_path, VALID)


def test_loads_trials_in_order(playlist_file: Path):
    playlist = load_playlist(playlist_file)

    assert playlist.robot_id == "sim-test"
    assert playlist.instruction_delay_s == 0.5
    assert playlist.trial_count == 3
    assert [plan.stimulus_id for plan in playlist.trials] == [
        "joy_01",
        "sadness_01",
        "anger_01",
    ]
    assert [plan.index for plan in playlist.trials] == [0, 1, 2]


def test_is_last_is_only_true_for_the_final_trial(playlist_file: Path):
    playlist = load_playlist(playlist_file)

    assert playlist.is_last(0) is False
    assert playlist.is_last(1) is False
    assert playlist.is_last(2) is True


def test_plan_returns_none_outside_the_playlist(playlist_file: Path):
    playlist = load_playlist(playlist_file)

    assert playlist.plan(0) is not None
    assert playlist.plan(3) is None
    assert playlist.plan(-1) is None


# -- the seeded schedule -----------------------------------------------------


def test_same_seed_gives_the_same_schedule(playlist_file: Path):
    first = load_playlist(playlist_file, seed=99)
    second = load_playlist(playlist_file, seed=99)

    assert first.trials == second.trials


def test_different_seeds_give_different_schedules(playlist_file: Path):
    counts = {
        seed: tuple(
            plan.milestone_count
            for plan in load_playlist(playlist_file, seed=seed).trials
        )
        for seed in range(30)
    }

    assert len(set(counts.values())) > 1


def test_seed_argument_overrides_the_file(playlist_file: Path):
    from_file = load_playlist(playlist_file)
    overridden = load_playlist(playlist_file, seed=777)

    assert from_file.seed == 12345
    assert overridden.seed == 777


def test_a_trials_schedule_does_not_depend_on_play_order(playlist_file: Path):
    """Trial 2 must look the same whether it is played first, last, or never.

    Schedules are generated for every trial up front, so the schedule is a
    property of the seed alone. Generating them lazily on START_STIMULUS would
    make a session's milestones depend on which trials the researcher happened
    to run, which would be untraceable afterwards.
    """
    playlist = load_playlist(playlist_file, seed=4242)
    again = load_playlist(playlist_file, seed=4242)

    assert playlist.trials[2] == again.trials[2]
    assert playlist.trials[2].index == 2


def test_zero_milestone_trials_actually_occur(playlist_file: Path):
    """The whole point of the random count: the empty case must really happen.

    If this never fired, the PC could grow a quiet dependency on milestones
    always arriving and nothing would catch it until the real robot produced a
    silent trial.
    """
    counts = [
        plan.milestone_count
        for seed in range(60)
        for plan in load_playlist(playlist_file, seed=seed).trials
    ]

    assert 0 in counts, "no seed in 60 produced a trial with zero milestones"
    assert max(counts) > 0


def test_milestone_counts_stay_inside_the_configured_range(playlist_file: Path):
    for seed in range(40):
        for plan in load_playlist(playlist_file, seed=seed).trials:
            assert 0 <= plan.milestone_count <= 3


def test_milestone_offsets_are_sorted_and_inside_the_stimulus(playlist_file: Path):
    for seed in range(40):
        for plan in load_playlist(playlist_file, seed=seed).trials:
            offsets = [milestone.offset_s for milestone in plan.milestones]
            assert offsets == sorted(offsets)
            assert all(0 < offset < plan.duration_s for offset in offsets)


def test_milestone_names_come_from_the_configured_list(playlist_file: Path):
    allowed = {"a", "b", "c", "d", "e", "f"}

    for seed in range(40):
        for plan in load_playlist(playlist_file, seed=seed).trials:
            assert {milestone.name for milestone in plan.milestones} <= allowed


def test_more_milestones_than_names_still_works(tmp_path: Path):
    path = _write(
        tmp_path,
        """\
        seed: 1
        robot_id: sim
        instruction_delay_s: 0.0
        milestones:
          count_range: [0, 5]
          names: [only_one]
        trials:
          - id: t
            duration_s: 4.0
        """,
    )

    for seed in range(20):
        plan = load_playlist(path, seed=seed).trials[0]
        assert all(milestone.name == "only_one" for milestone in plan.milestones)


# -- validation --------------------------------------------------------------


def test_count_range_must_start_at_zero(tmp_path: Path):
    path = _write(tmp_path, VALID.replace("count_range: [0, 3]", "count_range: [1, 3]"))

    with pytest.raises(PlaylistError, match="must start at 0"):
        load_playlist(path)


def test_inverted_count_range_is_rejected(tmp_path: Path):
    path = _write(
        tmp_path, VALID.replace("count_range: [0, 3]", "count_range: [0, -1]")
    )

    with pytest.raises(PlaylistError, match=r"must start at 0|inverted"):
        load_playlist(path)


def test_missing_file_reports_the_path(tmp_path: Path):
    with pytest.raises(PlaylistError, match="Cannot read playlist"):
        load_playlist(tmp_path / "nope.yaml")


def test_empty_trials_are_rejected(tmp_path: Path):
    path = _write(tmp_path, VALID.split("trials:")[0] + "trials: []\n")

    with pytest.raises(PlaylistError, match="non-empty list"):
        load_playlist(path)


def test_non_positive_duration_is_rejected(tmp_path: Path):
    path = _write(tmp_path, VALID.replace("duration_s: 6.0", "duration_s: 0"))

    with pytest.raises(PlaylistError, match="non-positive duration"):
        load_playlist(path)


def test_negative_instruction_delay_is_rejected(tmp_path: Path):
    path = _write(
        tmp_path, VALID.replace("instruction_delay_s: 0.5", "instruction_delay_s: -1")
    )

    with pytest.raises(PlaylistError, match="must not be negative"):
        load_playlist(path)


def test_malformed_yaml_is_reported_clearly(tmp_path: Path):
    path = _write(tmp_path, "seed: [unclosed\n")

    with pytest.raises(PlaylistError, match="not valid YAML"):
        load_playlist(path)


def test_the_repository_playlist_is_valid():
    """The file shipped in config/ must load, or P1 is broken out of the box."""
    repository_playlist = Path(__file__).resolve().parents[1] / "config/playlist.yaml"

    playlist = load_playlist(repository_playlist)

    assert playlist.trial_count >= 3
    assert playlist.robot_id
