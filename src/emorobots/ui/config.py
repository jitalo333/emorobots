"""Frozen GUI settings, loaded from ``config/ui.yaml``.

Separate from ``experiment.yaml`` for the reason the acquisition settings are
separate: these describe the room and the screen, not the study. Two trials or
two hundred, the panel font that is legible from where the researcher sits is
the same number, and it is a different number in a different room.

That makes this the file with the most business having a machine-local
overlay. ``config/ui.local.yaml`` — gitignored, with a versioned
``.example`` beside it — is where a bench puts its monitor size, its font
scale and whether the window opens full screen. The versioned file carries
values that work on an ordinary 1080p desktop, so a clone runs without one.

The defaults are also all present in Python, so a missing file is not an error.
A file that exists but does not parse *is* an error: it means somebody tried to
change something and it did not take.

Dependency constraints: standard library plus PyYAML. No Qt: these are numbers,
and the widgets that read them are the only things that need a toolkit.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

__all__ = [
    "DEFAULT_UI_CONFIG_PATH",
    "ConsoleConfig",
    "EEGViewConfig",
    "FontConfig",
    "UiConfig",
    "UiConfigError",
    "WindowConfig",
    "load_ui_config",
    "local_config_path",
]

logger = logging.getLogger(__name__)

DEFAULT_UI_CONFIG_PATH = Path("config/ui.yaml")


class UiConfigError(ValueError):
    """``config/ui.yaml`` exists but does not describe a usable window."""


@dataclass(frozen=True)
class WindowConfig:
    """Where the researcher's window opens and how big it is."""

    title: str = "emorobots — session"
    width: int = 1600
    height: int = 950
    fullscreen: bool = False
    #: Which screen to open on, when there is more than one. ``None`` means
    #: wherever the window manager puts it.
    screen_index: int | None = None


@dataclass(frozen=True)
class FontConfig:
    """Point sizes. The one group of settings that is purely about the room.

    ``state_pt`` is deliberately large: the researcher is looking at the
    subject, not at the screen, and the state is the one thing that has to be
    readable out of the corner of an eye from across the room. Everything else
    is a supporting number they will walk over to read.
    """

    state_pt: int = 44
    value_pt: int = 20
    label_pt: int = 11
    console_pt: int = 10


@dataclass(frozen=True)
class EEGViewConfig:
    """The scrolling viewer. Fixed gain in microvolts is the default."""

    #: Whether to open an inlet at all. A session with no amplifier still has
    #: a status panel and an event console worth watching.
    enabled: bool = True
    window_s: float = 5.0
    refresh_ms: int = 30

    #: Microvolts that fill one channel's slot, peak to peak. The per-channel
    #: control adjusts this for one channel at a time; amplitude stays
    #: comparable between any two channels sharing a value.
    default_scale_uv: float = 200.0

    #: The z-score mode is available and off. It reads morphology well and
    #: hides exactly the faults this widget exists to reveal, so it is never
    #: the state the window opens in.
    normalize_by_default: bool = False

    #: How often the per-channel RMS table is recomputed. About a second: a
    #: number that flickers is a number nobody reads.
    rms_interval_s: float = 1.0

    #: Used only when the stream reports ``nominal_srate == 0``, which is what
    #: LSL means by an irregular rate. Sizes the buffer; the time axis then
    #: comes from the samples' own timestamps.
    irregular_rate_estimate_hz: float = 256.0

    #: Cap on one ``pull_chunk``. Bounds the work done inside a single frame,
    #: so a viewer that fell behind catches up over several frames instead of
    #: blocking one of them for an unbounded time.
    max_chunk_samples: int = 1024

    #: Above this peak, a channel is drawn as railing.
    rail_uv: float = 500.0
    #: Below this RMS, a channel is drawn as dead.
    dead_rms_uv: float = 0.5

    #: How long to wait for the EEG stream at startup. Failing is not fatal:
    #: the viewer shows why and the session runs without it.
    resolve_timeout_s: float = 5.0


@dataclass(frozen=True)
class ConsoleConfig:
    """The rolling event feed."""

    max_lines: int = 500
    #: Whether locally raised signals (key presses, recorder confirmations)
    #: appear alongside wire messages. On by default: a key press that did not
    #: reach the FSM is the first thing to check when nothing happens.
    show_signals: bool = True


@dataclass(frozen=True)
class UiConfig:
    """Everything the window needs that is not the experiment."""

    window: WindowConfig = field(default_factory=WindowConfig)
    fonts: FontConfig = field(default_factory=FontConfig)
    eeg: EEGViewConfig = field(default_factory=EEGViewConfig)
    console: ConsoleConfig = field(default_factory=ConsoleConfig)

    #: Period of the timer that drains the bus and steps the FSM. The
    #: concurrency model fixes this at 5 ms and the EEG viewer at 30 ms; they
    #: are separate timers and neither waits for the other.
    drain_interval_ms: int = 5
    #: Period of the status panel repaint. Far slower than the drain loop: the
    #: panel is for a human, and repainting it 200 times a second would cost
    #: more than the loop it is reporting on.
    status_interval_ms: int = 100


def local_config_path(path: str | Path) -> Path:
    """``ui.yaml`` → ``ui.local.yaml``. Gitignored, merged on top."""
    config = Path(path)
    return config.with_name(f"{config.stem}.local{config.suffix}")


def load_ui_config(path: str | Path, *, local: bool = True) -> UiConfig:
    """Read, validate and freeze ``config/ui.yaml``.

    ``local=False`` reads the versioned file alone, which is what the test
    suite wants: otherwise the suite would behave differently on a machine that
    has a local overlay from one that does not.
    """
    config_path = Path(path)
    overlay = _read_optional(local_config_path(config_path)) if local else None

    if not config_path.exists() and overlay is None:
        logger.info("No %s; using built-in UI defaults", config_path)
        return UiConfig()

    raw = _read_optional(config_path) or {}
    if overlay is not None:
        logger.info(
            "Applying machine-local UI overrides from %s: %s",
            local_config_path(config_path),
            sorted(overlay),
        )
        raw = _deep_merge(raw, overlay)
    if not raw:
        return UiConfig()

    defaults = UiConfig()
    window = _section(raw, "window", config_path)
    fonts = _section(raw, "fonts", config_path)
    eeg = _section(raw, "eeg", config_path)
    console = _section(raw, "console", config_path)

    screen_index = window.get("screen_index", defaults.window.screen_index)
    if screen_index is not None and (
        isinstance(screen_index, bool) or not isinstance(screen_index, int)
    ):
        raise UiConfigError(
            f"{config_path}: window.screen_index must be an integer or null, "
            f"got {screen_index!r}"
        )

    return UiConfig(
        window=WindowConfig(
            title=_text(window, "title", defaults.window.title, config_path),
            width=_integer(window, "width", defaults.window.width, config_path),
            height=_integer(window, "height", defaults.window.height, config_path),
            fullscreen=_flag(
                window, "fullscreen", defaults.window.fullscreen, config_path
            ),
            screen_index=screen_index,
        ),
        fonts=FontConfig(
            state_pt=_integer(fonts, "state_pt", defaults.fonts.state_pt, config_path),
            value_pt=_integer(fonts, "value_pt", defaults.fonts.value_pt, config_path),
            label_pt=_integer(fonts, "label_pt", defaults.fonts.label_pt, config_path),
            console_pt=_integer(
                fonts, "console_pt", defaults.fonts.console_pt, config_path
            ),
        ),
        eeg=EEGViewConfig(
            enabled=_flag(eeg, "enabled", defaults.eeg.enabled, config_path),
            window_s=_number(eeg, "window_s", defaults.eeg.window_s, config_path),
            refresh_ms=_integer(
                eeg, "refresh_ms", defaults.eeg.refresh_ms, config_path
            ),
            default_scale_uv=_number(
                eeg, "default_scale_uv", defaults.eeg.default_scale_uv, config_path
            ),
            normalize_by_default=_flag(
                eeg,
                "normalize_by_default",
                defaults.eeg.normalize_by_default,
                config_path,
            ),
            rms_interval_s=_number(
                eeg, "rms_interval_s", defaults.eeg.rms_interval_s, config_path
            ),
            irregular_rate_estimate_hz=_number(
                eeg,
                "irregular_rate_estimate_hz",
                defaults.eeg.irregular_rate_estimate_hz,
                config_path,
            ),
            max_chunk_samples=_integer(
                eeg, "max_chunk_samples", defaults.eeg.max_chunk_samples, config_path
            ),
            rail_uv=_number(eeg, "rail_uv", defaults.eeg.rail_uv, config_path),
            dead_rms_uv=_number(
                eeg, "dead_rms_uv", defaults.eeg.dead_rms_uv, config_path
            ),
            resolve_timeout_s=_number(
                eeg, "resolve_timeout_s", defaults.eeg.resolve_timeout_s, config_path
            ),
        ),
        console=ConsoleConfig(
            max_lines=_integer(
                console, "max_lines", defaults.console.max_lines, config_path
            ),
            show_signals=_flag(
                console, "show_signals", defaults.console.show_signals, config_path
            ),
        ),
        drain_interval_ms=_integer(
            raw, "drain_interval_ms", defaults.drain_interval_ms, config_path
        ),
        status_interval_ms=_integer(
            raw, "status_interval_ms", defaults.status_interval_ms, config_path
        ),
    )


# -- parsing helpers ----------------------------------------------------------


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """``overlay`` wins, recursively, keeping siblings.

    A third near-copy of the same ten lines, beside the ones in
    ``experiment/config.py`` and ``acquisition/config.py``. Deliberate: the
    alternative is an import edge between three layers that are kept apart on
    purpose, and dict walking is the cheaper price.
    """
    merged = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(current, value)
        else:
            merged[key] = value
    return merged


def _read_optional(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise UiConfigError(f"Cannot read {path}: {error}") from error
    except yaml.YAMLError as error:
        raise UiConfigError(f"{path} is not valid YAML: {error}") from error
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise UiConfigError(
            f"{path} must be a YAML mapping, got {type(parsed).__name__}"
        )
    return parsed


def _section(raw: dict[str, Any], key: str, path: Path) -> dict[str, Any]:
    value = raw.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise UiConfigError(f"{path}: '{key}' must be a mapping")
    return value


def _text(raw: dict[str, Any], key: str, default: str, path: Path) -> str:
    value = raw.get(key, default)
    if not isinstance(value, str) or not value:
        raise UiConfigError(
            f"{path}: '{key}' must be a non-empty string, got {value!r}"
        )
    return value


def _flag(raw: dict[str, Any], key: str, default: bool, path: Path) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise UiConfigError(f"{path}: '{key}' must be true or false, got {value!r}")
    return value


def _number(raw: dict[str, Any], key: str, default: float, path: Path) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise UiConfigError(f"{path}: '{key}' must be a number, got {value!r}")
    if value <= 0:
        raise UiConfigError(f"{path}: '{key}' must be positive, got {value!r}")
    return float(value)


def _integer(raw: dict[str, Any], key: str, default: int, path: Path) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise UiConfigError(f"{path}: '{key}' must be an integer, got {value!r}")
    if value <= 0:
        raise UiConfigError(f"{path}: '{key}' must be positive, got {value!r}")
    return value
