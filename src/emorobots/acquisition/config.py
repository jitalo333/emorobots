"""Frozen acquisition settings, loaded from ``config/acquisition.yaml``.

Separate from ``experiment/config.py`` because of the dependency direction, not
because the settings are unrelated: ``experiment/`` may not import
``acquisition/``, so a config object shaped by this layer cannot be built by
that one. The split also matches how the two files change — the experiment's
trials and thresholds are the study, while stream names, ports and timeouts are
the bench the study happens to run on.

Every timeout here is a **hard** one in the sense that it can only refuse to
start a session, never interrupt one. Nothing in this file can stop a recording
that is already running; ``warn_after_s`` in ``experiment.yaml`` remains the
only thing watching a session in progress, and it only warns.

Dependency constraints: standard library plus PyYAML.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from emorobots.acquisition.labrecorder import DEFAULT_RCS_PORT
from emorobots.acquisition.marker_outlet import MarkerStreamSpec

__all__ = [
    "DEFAULT_ACQUISITION_CONFIG_PATH",
    "AcquisitionConfig",
    "AcquisitionConfigError",
    "load_acquisition_config",
]

logger = logging.getLogger(__name__)

DEFAULT_ACQUISITION_CONFIG_PATH = Path("config/acquisition.yaml")


class AcquisitionConfigError(ValueError):
    """``config/acquisition.yaml`` is missing, unreadable, or does not parse."""


@dataclass(frozen=True)
class AcquisitionConfig:
    """What the recorder needs to know about this bench.

    Defaults are what a single-amplifier setup on one machine wants. They are
    still written out in the shipped YAML, because a value that only exists in
    Python is a value nobody knows they can change.
    """

    #: Name of the EEG stream. A *name*, never a type: two amplifiers of type
    #: "EEG" are indistinguishable, and picking one silently records the wrong
    #: subject.
    eeg_stream_name: str = "EMOROBOTS_EEG"
    marker_stream: MarkerStreamSpec = field(default_factory=MarkerStreamSpec)

    rcs_host: str = "127.0.0.1"
    rcs_port: int = DEFAULT_RCS_PORT
    rcs_connect_timeout_s: float = 5.0

    #: Name of the XDF inside the session directory.
    recording_name: str = "session.xdf"

    #: The gate's throwaway recording. It lives in a subdirectory of the
    #: session directory and is deleted once the gate has read it, so a probe
    #: can never be mistaken for a session: a stray XDF beside a real one is a
    #: recording nobody can identify later.
    probe_dir_name: str = ".probe"
    probe_recording_name: str = "probe.xdf"

    #: Step 2/3 of the gate: how long a stream gets to resolve, and how long
    #: LabRecorder gets to finish its own resolution after ``update``.
    resolve_timeout_s: float = 5.0
    settle_time_s: float = 2.5
    #: Step 4: how long LabRecorder gets to actually attach to the marker
    #: outlet. Exceeding this refuses the session.
    consumer_timeout_s: float = 10.0

    #: Confirmation after ``start``, with a budget each — never one shared.
    file_appear_timeout_s: float = 10.0
    growth_timeout_s: float = 10.0
    min_growth_bytes: int = 1

    #: Teardown. The flush is waited for; nothing is ever terminated instead.
    flush_timeout_s: float = 15.0
    flush_quiet_s: float = 1.0

    #: Periodic health check while recording. Emits RECORDING_STALLED, which
    #: the FSM logs and shows; it changes no state and stops nothing.
    health_check_interval_s: float = 5.0

    @property
    def expected_stream_names(self) -> tuple[str, ...]:
        """The streams that must be in the recording, by name."""
        return (self.eeg_stream_name, self.marker_stream.name)


def load_acquisition_config(path: str | Path) -> AcquisitionConfig:
    """Read, validate and freeze ``config/acquisition.yaml``.

    A missing file is not an error: every field has a default, and a bench that
    matches them needs no file. A file that exists but is malformed *is* an
    error, because it means somebody tried to change something.
    """
    config_path = Path(path)
    if not config_path.exists():
        logger.info("No %s; using built-in acquisition defaults", config_path)
        return AcquisitionConfig()

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except OSError as error:
        raise AcquisitionConfigError(f"Cannot read {config_path}: {error}") from error
    except yaml.YAMLError as error:
        raise AcquisitionConfigError(
            f"{config_path} is not valid YAML: {error}"
        ) from error
    if raw is None:
        return AcquisitionConfig()
    if not isinstance(raw, dict):
        raise AcquisitionConfigError(
            f"{config_path} must be a YAML mapping, got {type(raw).__name__}"
        )

    defaults = AcquisitionConfig()
    streams = _section(raw, "streams", config_path)
    marker = _section(streams, "markers", config_path)
    labrecorder = _section(raw, "labrecorder", config_path)
    timeouts = _section(raw, "timeouts", config_path)

    config = AcquisitionConfig(
        eeg_stream_name=_text(
            streams, "eeg_name", defaults.eeg_stream_name, config_path
        ),
        marker_stream=MarkerStreamSpec(
            name=_text(marker, "name", defaults.marker_stream.name, config_path),
            source_id=_text(
                marker, "source_id", defaults.marker_stream.source_id, config_path
            ),
            stream_type=_text(
                marker, "type", defaults.marker_stream.stream_type, config_path
            ),
        ),
        rcs_host=_text(labrecorder, "host", defaults.rcs_host, config_path),
        rcs_port=_integer(labrecorder, "port", defaults.rcs_port, config_path),
        rcs_connect_timeout_s=_number(
            labrecorder,
            "connect_timeout_s",
            defaults.rcs_connect_timeout_s,
            config_path,
        ),
        recording_name=_text(
            labrecorder, "recording_name", defaults.recording_name, config_path
        ),
        resolve_timeout_s=_number(
            timeouts, "resolve_s", defaults.resolve_timeout_s, config_path
        ),
        settle_time_s=_number(
            timeouts, "settle_s", defaults.settle_time_s, config_path
        ),
        consumer_timeout_s=_number(
            timeouts, "consumer_s", defaults.consumer_timeout_s, config_path
        ),
        file_appear_timeout_s=_number(
            timeouts, "file_appear_s", defaults.file_appear_timeout_s, config_path
        ),
        growth_timeout_s=_number(
            timeouts, "growth_s", defaults.growth_timeout_s, config_path
        ),
        min_growth_bytes=_integer(
            timeouts, "min_growth_bytes", defaults.min_growth_bytes, config_path
        ),
        flush_timeout_s=_number(
            timeouts, "flush_s", defaults.flush_timeout_s, config_path
        ),
        flush_quiet_s=_number(
            timeouts, "flush_quiet_s", defaults.flush_quiet_s, config_path
        ),
        health_check_interval_s=_number(
            timeouts,
            "health_check_interval_s",
            defaults.health_check_interval_s,
            config_path,
        ),
    )
    if config.recording_name != Path(config.recording_name).name:
        raise AcquisitionConfigError(
            f"{config_path}: labrecorder.recording_name must be a file name, not "
            f"a path, got {config.recording_name!r}"
        )
    logger.debug(
        "Loaded %s: EEG %r, markers %r, RCS %s:%d",
        config_path,
        config.eeg_stream_name,
        config.marker_stream.name,
        config.rcs_host,
        config.rcs_port,
    )
    return config


def _section(raw: dict[str, Any], key: str, path: Path) -> dict[str, Any]:
    value = raw.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise AcquisitionConfigError(f"{path}: '{key}' must be a mapping")
    return value


def _text(raw: dict[str, Any], key: str, default: str, path: Path) -> str:
    value = raw.get(key, default)
    if not isinstance(value, str) or not value:
        raise AcquisitionConfigError(
            f"{path}: '{key}' must be a non-empty string, got {value!r}"
        )
    return value


def _number(raw: dict[str, Any], key: str, default: float, path: Path) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AcquisitionConfigError(f"{path}: '{key}' must be a number, got {value!r}")
    if value <= 0:
        raise AcquisitionConfigError(f"{path}: '{key}' must be positive, got {value!r}")
    return float(value)


def _integer(raw: dict[str, Any], key: str, default: int, path: Path) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise AcquisitionConfigError(
            f"{path}: '{key}' must be an integer, got {value!r}"
        )
    if value <= 0:
        raise AcquisitionConfigError(f"{path}: '{key}' must be positive, got {value!r}")
    return value
