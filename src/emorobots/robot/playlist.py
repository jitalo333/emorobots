"""Playlist loading and seeded milestone generation for the robot simulator.

Owns the answer to "what does trial N look like": how long it runs, and which
milestones fire at which offsets. The count is drawn at random from a
configurable inclusive range whose minimum must be zero, so that a trial with
no milestones at all happens regularly rather than never. The PC is not allowed
to assume a milestone count, and a simulator that always emitted some would let
that assumption creep in unnoticed.

Schedules for *every* trial are generated up front from the seed, not lazily
when a trial starts. That way trial 2 looks the same whether it was played
third, played first, or never played at all — the schedule is a property of the
seed, not of the session's history.

Dependency constraints: standard library plus PyYAML. Imports nothing from
``emorobots``; it is pure configuration and does not know the wire protocol
exists.
"""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

__all__ = [
    "DEFAULT_PLAYLIST_PATH",
    "Milestone",
    "Playlist",
    "PlaylistError",
    "TrialPlan",
    "load_playlist",
]

logger = logging.getLogger(__name__)

DEFAULT_PLAYLIST_PATH = Path("config/playlist.yaml")

#: Milestones are kept this fraction of the duration away from both ends, so a
#: milestone never lands simultaneously with STIMULUS_STARTED or STIMULUS_ENDED
#: and muddies a transcript.
_EDGE_MARGIN_FRACTION = 0.05


class PlaylistError(ValueError):
    """The playlist file is missing, unreadable, or does not make sense."""


@dataclass(frozen=True)
class Milestone:
    """One milestone: when it fires, relative to stimulus start, and its name.

    ``name`` is an opaque string as far as the protocol is concerned. It is
    carried verbatim to the PC, which logs it and never parses it.
    """

    offset_s: float
    name: str


@dataclass(frozen=True)
class TrialPlan:
    """Everything the simulator needs to play one trial."""

    index: int
    stimulus_id: str
    duration_s: float
    milestones: tuple[Milestone, ...]

    @property
    def milestone_count(self) -> int:
        return len(self.milestones)


@dataclass(frozen=True)
class Playlist:
    """A fully resolved playlist: fixed trials with fixed, seeded schedules."""

    robot_id: str
    instruction_delay_s: float
    trials: tuple[TrialPlan, ...]
    seed: int

    @property
    def trial_count(self) -> int:
        return len(self.trials)

    def plan(self, index: int) -> TrialPlan | None:
        """Return the plan for ``index``, or None if there is no such trial."""
        if 0 <= index < len(self.trials):
            return self.trials[index]
        return None

    def is_last(self, index: int) -> bool:
        """Whether ``index`` is the final trial.

        The robot is authoritative on ``is_last``; the PC compares this against
        its own expected count and warns on disagreement without aborting.
        """
        return index == len(self.trials) - 1


def load_playlist(path: str | Path, *, seed: int | None = None) -> Playlist:
    """Read and validate a playlist file, then generate all trial schedules.

    ``seed`` overrides the file's own ``seed`` when given, which is what the
    ``--seed`` command-line flag does.
    """
    playlist_path = Path(path)
    try:
        raw_text = playlist_path.read_text(encoding="utf-8")
    except OSError as error:
        raise PlaylistError(f"Cannot read playlist {playlist_path}: {error}") from error

    try:
        raw = yaml.safe_load(raw_text)
    except yaml.YAMLError as error:
        raise PlaylistError(
            f"Playlist {playlist_path} is not valid YAML: {error}"
        ) from error

    if not isinstance(raw, dict):
        raise PlaylistError(
            f"Playlist {playlist_path} must be a YAML mapping, got {type(raw).__name__}"
        )

    robot_id = _require_str(raw, "robot_id", playlist_path)
    instruction_delay_s = _require_number(raw, "instruction_delay_s", playlist_path)
    if instruction_delay_s < 0:
        raise PlaylistError(
            f"{playlist_path}: instruction_delay_s must not be negative, got "
            f"{instruction_delay_s}"
        )

    resolved_seed = (
        seed if seed is not None else _require_int(raw, "seed", playlist_path)
    )
    count_range, names = _parse_milestone_settings(raw, playlist_path)
    trials = _parse_trials(raw, playlist_path)

    rng = random.Random(resolved_seed)
    plans = tuple(
        TrialPlan(
            index=index,
            stimulus_id=stimulus_id,
            duration_s=duration_s,
            milestones=_generate_milestones(rng, duration_s, count_range, names),
        )
        for index, (stimulus_id, duration_s) in enumerate(trials)
    )

    logger.debug(
        "Loaded playlist %s: %d trials, seed %d, milestone counts %s",
        playlist_path,
        len(plans),
        resolved_seed,
        [plan.milestone_count for plan in plans],
    )
    return Playlist(
        robot_id=robot_id,
        instruction_delay_s=float(instruction_delay_s),
        trials=plans,
        seed=resolved_seed,
    )


def _generate_milestones(
    rng: random.Random,
    duration_s: float,
    count_range: tuple[int, int],
    names: tuple[str, ...],
) -> tuple[Milestone, ...]:
    low, high = count_range
    count = rng.randint(low, high)
    if count == 0:
        return ()

    margin = duration_s * _EDGE_MARGIN_FRACTION
    offsets = sorted(rng.uniform(margin, duration_s - margin) for _ in range(count))

    if count <= len(names):
        chosen = rng.sample(names, count)
    else:
        chosen = [rng.choice(names) for _ in range(count)]

    return tuple(
        Milestone(offset_s=offset, name=name)
        for offset, name in zip(offsets, chosen, strict=True)
    )


def _parse_milestone_settings(
    raw: dict[str, Any], path: Path
) -> tuple[tuple[int, int], tuple[str, ...]]:
    section = raw.get("milestones")
    if not isinstance(section, dict):
        raise PlaylistError(f"{path}: missing or malformed 'milestones' section")

    count_range = section.get("count_range")
    if (
        not isinstance(count_range, list)
        or len(count_range) != 2
        or not all(
            isinstance(item, int) and not isinstance(item, bool) for item in count_range
        )
    ):
        raise PlaylistError(
            f"{path}: milestones.count_range must be a list of two integers, got "
            f"{count_range!r}"
        )

    low, high = count_range
    if low != 0:
        raise PlaylistError(
            f"{path}: milestones.count_range must start at 0, got {low}. A trial "
            f"that emits no milestones is a case the PC has to handle, and a "
            f"simulator that never produces one would let that path rot."
        )
    if high < low:
        raise PlaylistError(
            f"{path}: milestones.count_range is inverted: {low} > {high}"
        )

    names_raw = section.get("names")
    if high > 0 and (
        not isinstance(names_raw, list)
        or not names_raw
        or not all(isinstance(item, str) for item in names_raw)
    ):
        raise PlaylistError(
            f"{path}: milestones.names must be a non-empty list of strings when "
            f"count_range allows more than zero milestones"
        )

    names = tuple(names_raw) if isinstance(names_raw, list) else ()
    return (low, high), names


def _parse_trials(raw: dict[str, Any], path: Path) -> list[tuple[str, float]]:
    trials_raw = raw.get("trials")
    if not isinstance(trials_raw, list) or not trials_raw:
        raise PlaylistError(f"{path}: 'trials' must be a non-empty list")

    trials: list[tuple[str, float]] = []
    for position, entry in enumerate(trials_raw):
        if not isinstance(entry, dict):
            raise PlaylistError(
                f"{path}: trial {position} must be a mapping, got "
                f"{type(entry).__name__}"
            )
        stimulus_id = entry.get("id")
        if not isinstance(stimulus_id, str) or not stimulus_id:
            raise PlaylistError(f"{path}: trial {position} needs a non-empty 'id'")
        duration = entry.get("duration_s")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            raise PlaylistError(
                f"{path}: trial {position} ({stimulus_id}) needs a numeric "
                f"'duration_s', got {duration!r}"
            )
        if duration <= 0:
            raise PlaylistError(
                f"{path}: trial {position} ({stimulus_id}) has a non-positive "
                f"duration_s of {duration}"
            )
        trials.append((stimulus_id, float(duration)))
    return trials


def _require_str(raw: dict[str, Any], key: str, path: Path) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise PlaylistError(f"{path}: '{key}' must be a non-empty string")
    return value


def _require_int(raw: dict[str, Any], key: str, path: Path) -> int:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise PlaylistError(f"{path}: '{key}' must be an integer, got {value!r}")
    return value


def _require_number(raw: dict[str, Any], key: str, path: Path) -> float:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlaylistError(f"{path}: '{key}' must be a number, got {value!r}")
    return float(value)
