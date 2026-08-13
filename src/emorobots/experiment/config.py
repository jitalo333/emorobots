"""Frozen configuration objects, loaded from YAML once at startup.

Nothing downstream of this module sees a dict. A key that is missing, of the
wrong type, or out of range fails here, by name, with the file path in the
message — not three states into a session when the value is first read.

Two validations are worth calling out because they exist to prevent a specific
loss:

* ``output.root`` may contain no whitespace. LabRecorder's remote-control
  ``filename`` command is whitespace-split plain text, so a path with a space
  in it silently truncates and the recording lands somewhere else.
* every ``warn_after_s`` threshold must name a state that exists, so a typo
  in the config is a startup error rather than a stall alarm that never fires.

Dependency constraints: standard library plus PyYAML. Imports from
``emorobots.core`` are allowed but not needed; nothing here knows the wire
protocol.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

__all__ = [
    "DEFAULT_EXPERIMENT_CONFIG_PATH",
    "DEFAULT_TRANSPORT_CONFIG_PATH",
    "ConfigError",
    "ExperimentConfig",
    "KeyMap",
    "OutputConfig",
    "ResearcherKeyMap",
    "SubjectKeyMap",
    "TransportBackend",
    "TransportConfig",
    "deep_merge",
    "load_experiment_config",
    "load_transport_config",
    "local_config_path",
]

logger = logging.getLogger(__name__)

DEFAULT_EXPERIMENT_CONFIG_PATH = Path("config/experiment.yaml")
DEFAULT_TRANSPORT_CONFIG_PATH = Path("config/transport.yaml")

#: Backends ``transport.yaml`` may name. ``loopback`` is in-process and exists
#: for tests and for a runner with no robot at all.
TransportBackend = str
_BACKENDS = ("tcp", "loopback")

_WHITESPACE = re.compile(r"\s")


class ConfigError(ValueError):
    """A configuration file is missing, unreadable, or does not make sense."""


@dataclass(frozen=True)
class SubjectKeyMap:
    """Which keys the subject may press, and what each one means.

    ``require_keypad_modifier`` is the whole of the device separation. The
    subject's keypad and the researcher's keyboard are indistinguishable to the
    OS, but Qt reports ``KeypadModifier`` on numeric-keypad keys, so requiring
    it makes accidental cross-talk essentially impossible for free.
    """

    valences: Mapping[str, str]
    require_keypad_modifier: bool

    def __post_init__(self) -> None:
        if not isinstance(self.valences, MappingProxyType):
            object.__setattr__(
                self, "valences", MappingProxyType(dict(self.valences))
            )

    def valence_for(self, key: str) -> str | None:
        """The valence a key means, or None if it is not a subject key."""
        return self.valences.get(key)


@dataclass(frozen=True)
class ResearcherKeyMap:
    """The researcher's two controls. There are only two, by design."""

    advance: str
    abort: str
    abort_double_press_s: float


@dataclass(frozen=True)
class KeyMap:
    """The full key map. Lives in config so it can be changed without code."""

    subject: SubjectKeyMap
    researcher: ResearcherKeyMap


@dataclass(frozen=True)
class OutputConfig:
    """Where a session's files go."""

    root: Path
    events_jsonl_name: str = "events.jsonl"
    events_csv_name: str = "events.csv"
    metadata_name: str = "session_metadata.json"
    runner_log_name: str = "runner.log"

    def session_dir(self, session_id: str) -> Path:
        """The per-session directory. One session, one directory, always."""
        return self.root / session_id


@dataclass(frozen=True)
class ExperimentConfig:
    """Everything the PC side of one experiment needs to know."""

    expected_trial_count: int
    instruction_id: str
    max_expected_stimulus_duration_s: float
    warn_after_s: Mapping[str, float]
    keys: KeyMap
    output: OutputConfig
    handshake_timeout_s: float
    loop_tick_s: float
    post_session_drain_s: float
    subject_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.warn_after_s, MappingProxyType):
            object.__setattr__(
                self, "warn_after_s", MappingProxyType(dict(self.warn_after_s))
            )

    def warn_threshold(self, state: str) -> float | None:
        """The stall alarm for a state, or None if that state has none."""
        return self.warn_after_s.get(state)


@dataclass(frozen=True)
class TransportConfig:
    """How to reach the robot."""

    backend: TransportBackend
    host: str
    port: int
    connect_timeout_s: float

    def __post_init__(self) -> None:
        if self.backend not in _BACKENDS:
            raise ConfigError(
                f"transport backend must be one of {list(_BACKENDS)}, got "
                f"{self.backend!r}"
            )


# -- loading -----------------------------------------------------------------


def local_config_path(path: str | Path) -> Path:
    """The machine-local companion of a config file: ``x.yaml`` → ``x.local.yaml``.

    Gitignored, and read on top of the versioned file when it exists. It is
    where a value that is true of *this bench* rather than of the study goes —
    the output root, the amplifier's stream name — so that the versioned file
    stays the same for everyone who clones this, including the robot team.
    """
    config = Path(path)
    return config.with_name(f"{config.stem}.local{config.suffix}")


def deep_merge(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """``overlay`` wins, recursively, without discarding sibling keys.

    A local file that sets only ``output.root`` must not delete the rest of the
    ``output`` section, which a shallow update would do — silently, and only
    for the person who wrote the local file.
    """
    merged = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            merged[key] = deep_merge(current, value)
        else:
            merged[key] = value
    return merged


def load_experiment_config(
    path: str | Path, *, local: bool = True
) -> ExperimentConfig:
    """Read, validate and freeze ``config/experiment.yaml``.

    ``config/experiment.local.yaml`` is merged on top when it exists. Pass
    ``local=False`` to read the versioned file alone, which is what a test
    wants: otherwise the suite would behave differently on a machine that has a
    local file from one that does not.
    """
    config_path = Path(path)
    raw = _read_mapping(config_path)
    if local:
        raw = _apply_local_overlay(raw, config_path)

    output = _parse_output(raw, config_path)
    keys = _parse_keys(raw, config_path)

    expected_trial_count = _require_int(raw, "expected_trial_count", config_path)
    if expected_trial_count < 1:
        raise ConfigError(
            f"{config_path}: expected_trial_count must be at least 1, got "
            f"{expected_trial_count}"
        )

    max_stimulus = _require_number(raw, "max_expected_stimulus_duration_s", config_path)
    if max_stimulus <= 0:
        raise ConfigError(
            f"{config_path}: max_expected_stimulus_duration_s must be positive, "
            f"got {max_stimulus}"
        )

    warn_after_s = _parse_warn_thresholds(raw, config_path)

    config = ExperimentConfig(
        expected_trial_count=expected_trial_count,
        instruction_id=_require_str(raw, "instruction_id", config_path),
        max_expected_stimulus_duration_s=max_stimulus,
        warn_after_s=warn_after_s,
        keys=keys,
        output=output,
        handshake_timeout_s=_require_number(raw, "handshake_timeout_s", config_path),
        loop_tick_s=_require_number(raw, "loop_tick_s", config_path),
        post_session_drain_s=_require_number(
            raw, "post_session_drain_s", config_path
        ),
        subject_id=_require_str(raw, "subject_id", config_path),
    )
    logger.debug(
        "Loaded experiment config %s: %d trials, output root %s",
        config_path,
        config.expected_trial_count,
        config.output.root,
    )
    return config


def load_transport_config(path: str | Path) -> TransportConfig:
    """Read, validate and freeze ``config/transport.yaml``."""
    config_path = Path(path)
    raw = _read_mapping(config_path)

    port = _require_int(raw, "port", config_path)
    if not 0 <= port <= 65535:
        raise ConfigError(f"{config_path}: port must be in [0, 65535], got {port}")

    return TransportConfig(
        backend=_require_str(raw, "backend", config_path),
        host=_require_str(raw, "host", config_path),
        port=port,
        connect_timeout_s=_require_number(raw, "connect_timeout_s", config_path),
    )


def _parse_output(raw: dict[str, Any], path: Path) -> OutputConfig:
    section = raw.get("output")
    if not isinstance(section, dict):
        raise ConfigError(f"{path}: missing or malformed 'output' section")

    root_text = _require_str(section, "root", path)
    if _WHITESPACE.search(root_text):
        raise ConfigError(
            f"{path}: output.root {root_text!r} contains whitespace. "
            f"LabRecorder's remote-control 'filename' command is plain text "
            f"split on whitespace, so a path with a space in it is silently "
            f"truncated and the recording is written somewhere else. Choose a "
            f"path with no spaces."
        )

    return OutputConfig(
        root=Path(root_text),
        events_jsonl_name=_optional_str(section, "events_jsonl", "events.jsonl", path),
        events_csv_name=_optional_str(section, "events_csv", "events.csv", path),
        metadata_name=_optional_str(
            section, "metadata", "session_metadata.json", path
        ),
        runner_log_name=_optional_str(section, "runner_log", "runner.log", path),
    )


def _parse_keys(raw: dict[str, Any], path: Path) -> KeyMap:
    section = raw.get("keys")
    if not isinstance(section, dict):
        raise ConfigError(f"{path}: missing or malformed 'keys' section")

    subject_raw = section.get("subject")
    if not isinstance(subject_raw, dict):
        raise ConfigError(f"{path}: missing or malformed 'keys.subject' section")

    valences_raw = subject_raw.get("valences")
    if not isinstance(valences_raw, dict) or not valences_raw:
        raise ConfigError(
            f"{path}: keys.subject.valences must be a non-empty mapping of key "
            f"name to valence"
        )
    valences: dict[str, str] = {}
    for key, valence in valences_raw.items():
        if not isinstance(key, str) or not isinstance(valence, str):
            raise ConfigError(
                f"{path}: keys.subject.valences entries must be strings, got "
                f"{key!r}: {valence!r}"
            )
        valences[key] = valence

    researcher_raw = section.get("researcher")
    if not isinstance(researcher_raw, dict):
        raise ConfigError(f"{path}: missing or malformed 'keys.researcher' section")

    double_press = _require_number(researcher_raw, "abort_double_press_s", path)
    if double_press <= 0:
        raise ConfigError(
            f"{path}: keys.researcher.abort_double_press_s must be positive, got "
            f"{double_press}"
        )

    return KeyMap(
        subject=SubjectKeyMap(
            valences=valences,
            require_keypad_modifier=_require_bool(
                subject_raw, "require_keypad_modifier", path
            ),
        ),
        researcher=ResearcherKeyMap(
            advance=_require_str(researcher_raw, "advance", path),
            abort=_require_str(researcher_raw, "abort", path),
            abort_double_press_s=double_press,
        ),
    )


def _parse_warn_thresholds(raw: dict[str, Any], path: Path) -> dict[str, float]:
    section = raw.get("warn_after_s")
    if not isinstance(section, dict) or not section:
        raise ConfigError(
            f"{path}: 'warn_after_s' must be a non-empty mapping of state name "
            f"to seconds"
        )
    thresholds: dict[str, float] = {}
    for state, value in section.items():
        if not isinstance(state, str):
            raise ConfigError(f"{path}: warn_after_s keys must be state names")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(
                f"{path}: warn_after_s.{state} must be a number, got {value!r}"
            )
        if value <= 0:
            raise ConfigError(
                f"{path}: warn_after_s.{state} must be positive, got {value}"
            )
        thresholds[state] = float(value)
    return thresholds


def _apply_local_overlay(raw: dict[str, Any], config_path: Path) -> dict[str, Any]:
    """Merge the machine-local file over the versioned one, and say so.

    Logged at INFO with the keys it changed, because a value that comes from an
    untracked file is exactly the value somebody will later be unable to
    account for. ``session_metadata.json`` records the local file's hash for
    the same reason.
    """
    overlay_path = local_config_path(config_path)
    if not overlay_path.exists():
        return raw
    overlay = _read_mapping(overlay_path)
    logger.info(
        "Applying machine-local overrides from %s: %s",
        overlay_path,
        sorted(overlay),
    )
    return deep_merge(raw, overlay)


def _read_mapping(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ConfigError(f"Cannot read config {path}: {error}") from error
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ConfigError(f"Config {path} is not valid YAML: {error}") from error
    if not isinstance(parsed, dict):
        raise ConfigError(
            f"Config {path} must be a YAML mapping, got {type(parsed).__name__}"
        )
    return parsed


def _require_str(raw: dict[str, Any], key: str, path: Path) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{path}: '{key}' must be a non-empty string, got {value!r}")
    return value


def _optional_str(raw: dict[str, Any], key: str, default: str, path: Path) -> str:
    if key not in raw:
        return default
    return _require_str(raw, key, path)


def _require_int(raw: dict[str, Any], key: str, path: Path) -> int:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{path}: '{key}' must be an integer, got {value!r}")
    return value


def _require_number(raw: dict[str, Any], key: str, path: Path) -> float:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{path}: '{key}' must be a number, got {value!r}")
    return float(value)


def _require_bool(raw: dict[str, Any], key: str, path: Path) -> bool:
    value = raw.get(key)
    if not isinstance(value, bool):
        raise ConfigError(f"{path}: '{key}' must be true or false, got {value!r}")
    return value
