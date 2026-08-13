"""Config loading: frozen objects, and failures at startup rather than mid-session."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
import yaml

from emorobots.experiment.config import (
    ConfigError,
    ExperimentConfig,
    TransportConfig,
    deep_merge,
    load_experiment_config,
    load_transport_config,
    local_config_path,
)
from emorobots.experiment.protocol_def import ExperimentState, build_table

REPO = Path(__file__).resolve().parents[1]
SHIPPED_EXPERIMENT = REPO / "config" / "experiment.yaml"
SHIPPED_TRANSPORT = REPO / "config" / "transport.yaml"


def write_config(tmp_path: Path, **overrides) -> Path:
    raw = yaml.safe_load(SHIPPED_EXPERIMENT.read_text(encoding="utf-8"))
    for key, value in overrides.items():
        if value is None:
            raw.pop(key, None)
        else:
            raw[key] = value
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


# -- the shipped files -------------------------------------------------------


def test_the_shipped_experiment_config_loads_and_builds_a_valid_table():
    config = load_experiment_config(SHIPPED_EXPERIMENT)
    table = build_table(config)

    assert config.expected_trial_count >= 1
    assert table.initial == ExperimentState.IDLE.value
    assert {state.name for state in table.states} == {
        state.value for state in ExperimentState
    }


def test_the_shipped_transport_config_loads():
    config = load_transport_config(SHIPPED_TRANSPORT)

    assert config.backend == "tcp"
    assert 0 < config.port <= 65535


def test_every_awaiting_state_has_a_stall_alarm():
    """A state the runner can sit in indefinitely needs one, or a stall is silent."""
    table = build_table(load_experiment_config(SHIPPED_EXPERIMENT))

    unarmed = [
        state.name
        for state in table.states
        if state.warn_after_s is None
        and not state.terminal
        and state.name != ExperimentState.IDLE.value
    ]
    assert unarmed == []


def test_stimulus_running_takes_its_threshold_from_the_stimulus_duration():
    config = load_experiment_config(SHIPPED_EXPERIMENT)
    table = build_table(config)

    running = table.state(ExperimentState.STIMULUS_RUNNING.value)
    assert running.warn_after_s == config.max_expected_stimulus_duration_s


# -- frozen ------------------------------------------------------------------


def test_config_objects_are_frozen():
    config = load_experiment_config(SHIPPED_EXPERIMENT)

    with pytest.raises(dataclasses.FrozenInstanceError):
        config.expected_trial_count = 99  # type: ignore[misc]
    with pytest.raises(TypeError):
        config.warn_after_s["IDLE"] = 1.0  # type: ignore[index]


def test_the_key_map_survives_the_round_trip():
    config = load_experiment_config(SHIPPED_EXPERIMENT)

    assert config.keys.subject.require_keypad_modifier is True
    assert set(config.keys.subject.valences.values()) == {
        "positive",
        "neutral",
        "negative",
    }
    assert config.keys.subject.valence_for("numpad_2") == "neutral"
    assert config.keys.subject.valence_for("SPACE") is None
    assert config.keys.researcher.advance == "SPACE"
    assert config.keys.researcher.abort_double_press_s > 0


# -- validation --------------------------------------------------------------


def test_an_output_root_with_whitespace_is_refused(tmp_path):
    """LabRecorder's filename command is whitespace-split plain text."""
    path = write_config(tmp_path, output={"root": "C:/My Sessions"})

    with pytest.raises(ConfigError, match="whitespace"):
        load_experiment_config(path)


def test_a_warn_threshold_naming_an_unknown_state_is_refused(tmp_path):
    """A typo must not become a stall alarm that silently never fires."""
    config = load_experiment_config(
        write_config(tmp_path, warn_after_s={"AWAITNIG_RATING": 5.0})
    )

    with pytest.raises(ConfigError, match="do not exist"):
        build_table(config)


def test_a_warn_threshold_for_stimulus_running_is_refused(tmp_path):
    config = load_experiment_config(
        write_config(tmp_path, warn_after_s={"STIMULUS_RUNNING": 5.0})
    )

    with pytest.raises(ConfigError, match="max_expected_stimulus_duration_s"):
        build_table(config)


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"expected_trial_count": 0}, "at least 1"),
        ({"expected_trial_count": "three"}, "integer"),
        ({"max_expected_stimulus_duration_s": -1}, "positive"),
        ({"instruction_id": None}, "instruction_id"),
        ({"warn_after_s": {"INTER_TRIAL": -3}}, "positive"),
        ({"warn_after_s": {}}, "non-empty"),
        ({"keys": None}, "keys"),
        ({"output": None}, "output"),
        ({"subject_id": ""}, "subject_id"),
    ],
    ids=[
        "zero-trials",
        "non-integer-trials",
        "negative-stimulus-duration",
        "missing-instruction",
        "negative-threshold",
        "empty-thresholds",
        "missing-keys",
        "missing-output",
        "empty-subject",
    ],
)
def test_bad_values_fail_at_load_time_with_the_key_named(tmp_path, overrides, match):
    path = write_config(tmp_path, **overrides)

    with pytest.raises(ConfigError, match=match):
        load_experiment_config(path)


def test_an_unreadable_file_names_the_path(tmp_path):
    with pytest.raises(ConfigError, match="Cannot read config"):
        load_experiment_config(tmp_path / "nope.yaml")


def test_a_non_mapping_file_is_refused(tmp_path):
    path = tmp_path / "list.yaml"
    path.write_text("- a\n- b\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="YAML mapping"):
        load_experiment_config(path)


def test_an_unknown_transport_backend_is_refused():
    with pytest.raises(ConfigError, match="backend must be one of"):
        TransportConfig(
            backend="carrier-pigeon", host="127.0.0.1", port=1, connect_timeout_s=1.0
        )


def test_an_out_of_range_port_is_refused(tmp_path):
    path = tmp_path / "transport.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "backend": "tcp",
                "host": "127.0.0.1",
                "port": 70000,
                "connect_timeout_s": 1.0,
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=r"port must be in"):
        load_transport_config(path)


def test_session_dir_is_one_directory_per_session():
    config = load_experiment_config(SHIPPED_EXPERIMENT)

    assert config.output.session_dir("s1") != config.output.session_dir("s2")
    assert config.output.session_dir("s1").name == "s1"


def test_a_config_can_be_retargeted_without_mutation(tmp_path):
    config = load_experiment_config(SHIPPED_EXPERIMENT)

    moved = dataclasses.replace(
        config, output=dataclasses.replace(config.output, root=tmp_path)
    )

    assert isinstance(moved, ExperimentConfig)
    assert moved.output.root == tmp_path
    assert config.output.root != tmp_path


# -- the machine-local overlay ------------------------------------------------


def test_a_local_file_overrides_only_what_it_names(tmp_path):
    """The bench overrides the study's placeholder, and nothing else moves."""
    base = write_config(tmp_path)
    (tmp_path / "experiment.local.yaml").write_text(
        "output:\n  root: D:/eeg-data/sessions\n", encoding="utf-8"
    )

    config = load_experiment_config(base)

    assert config.output.root == Path("D:/eeg-data/sessions")
    # The siblings of the key that was overridden survive. A shallow update
    # would have deleted them, silently, and only for the person who wrote the
    # local file.
    assert config.output.events_jsonl_name == "events.jsonl"
    assert config.output.metadata_name == "session_metadata.json"
    assert config.expected_trial_count == 3


def test_the_local_file_can_be_ignored(tmp_path):
    """What the suite uses, so it does not depend on the machine running it."""
    base = write_config(tmp_path)
    (tmp_path / "experiment.local.yaml").write_text(
        "output:\n  root: D:/eeg-data/sessions\n", encoding="utf-8"
    )

    assert load_experiment_config(base, local=False).output.root == Path(
        "data/sessions"
    )


def test_a_local_override_is_still_validated(tmp_path):
    """Being untracked buys no exemption from the whitespace rule."""
    base = write_config(tmp_path)
    (tmp_path / "experiment.local.yaml").write_text(
        'output:\n  root: "C:/My Recordings"\n', encoding="utf-8"
    )

    with pytest.raises(ConfigError, match="whitespace"):
        load_experiment_config(base)


def test_no_local_file_is_the_normal_case(tmp_path):
    base = write_config(tmp_path)

    assert load_experiment_config(base).output.root == Path("data/sessions")


def test_local_config_path_is_derived_from_the_versioned_one():
    assert local_config_path(Path("config/experiment.yaml")) == Path(
        "config/experiment.local.yaml"
    )


def test_deep_merge_replaces_scalars_and_merges_mappings():
    merged = deep_merge(
        {"a": 1, "keep": {"x": 1, "y": 2}, "scalar": [1, 2]},
        {"a": 2, "keep": {"y": 3, "z": 4}, "scalar": [9]},
    )
    assert merged == {
        "a": 2,
        "keep": {"x": 1, "y": 3, "z": 4},
        # A list is a value, not a mapping: it is replaced whole rather than
        # concatenated. Appending would make "override the key map" impossible.
        "scalar": [9],
    }
