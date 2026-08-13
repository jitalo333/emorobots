"""Acquisition settings, and the machine-local overlay that carries the bench.

The versioned ``config/acquisition.yaml`` ships a placeholder stream name on
purpose: one amplifier in one room publishes one name, and nobody else who
clones this repository has that amplifier. The real name goes in an untracked
``acquisition.local.yaml``, so the file the robot team receives is the file
everyone else has.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from emorobots.acquisition.config import (
    AcquisitionConfig,
    AcquisitionConfigError,
    load_acquisition_config,
    local_config_path,
)

REPO = Path(__file__).resolve().parents[1]
SHIPPED = REPO / "config" / "acquisition.yaml"


def test_the_shipped_config_loads():
    config = load_acquisition_config(SHIPPED, local=False)

    assert config.marker_stream.name
    assert config.rcs_port > 0
    assert config.expected_stream_names == (
        config.eeg_stream_name,
        config.marker_stream.name,
    )


def test_the_shipped_config_ships_a_placeholder_stream_name():
    """A guard against committing this bench's amplifier back into the repo.

    It has happened once already. The name is machine-specific in the same way
    the conda path is, and it belongs in the untracked overlay.
    """
    config = load_acquisition_config(SHIPPED, local=False)

    assert "SET_ME" in config.eeg_stream_name, (
        "config/acquisition.yaml has a real stream name in it. Move it to "
        "config/acquisition.local.yaml and restore the placeholder."
    )


def test_the_example_template_is_versioned_and_names_the_key():
    example = REPO / "config" / "acquisition.local.yaml.example"

    assert example.exists(), "the template a clone copies must be in the repo"
    assert "eeg_name" in example.read_text(encoding="utf-8")


def test_a_local_file_supplies_the_real_stream_name(tmp_path):
    base = tmp_path / "acquisition.yaml"
    base.write_text(
        "streams:\n  eeg_name: PLACEHOLDER\n  markers:\n    name: M\n",
        encoding="utf-8",
    )
    (tmp_path / "acquisition.local.yaml").write_text(
        "streams:\n  eeg_name: X.on-102808-0117\n", encoding="utf-8"
    )

    config = load_acquisition_config(base)

    assert config.eeg_stream_name == "X.on-102808-0117"
    # The marker section is a sibling of the key that was overridden and
    # survives the merge.
    assert config.marker_stream.name == "M"


def test_the_local_file_can_be_ignored(tmp_path):
    base = tmp_path / "acquisition.yaml"
    base.write_text("streams:\n  eeg_name: PLACEHOLDER\n", encoding="utf-8")
    (tmp_path / "acquisition.local.yaml").write_text(
        "streams:\n  eeg_name: REAL\n", encoding="utf-8"
    )

    assert load_acquisition_config(base, local=False).eeg_stream_name == "PLACEHOLDER"


def test_a_local_file_alone_is_enough(tmp_path):
    """The versioned file is optional; the overlay must still be read."""
    (tmp_path / "acquisition.local.yaml").write_text(
        "streams:\n  eeg_name: ONLY_LOCAL\n", encoding="utf-8"
    )

    config = load_acquisition_config(tmp_path / "acquisition.yaml")

    assert config.eeg_stream_name == "ONLY_LOCAL"
    assert config.marker_stream.name == AcquisitionConfig().marker_stream.name


def test_a_malformed_local_file_is_an_error(tmp_path):
    base = tmp_path / "acquisition.yaml"
    base.write_text("streams:\n  eeg_name: PLACEHOLDER\n", encoding="utf-8")
    (tmp_path / "acquisition.local.yaml").write_text(
        "- not: a mapping\n", encoding="utf-8"
    )

    with pytest.raises(AcquisitionConfigError, match="mapping"):
        load_acquisition_config(base)


def test_missing_files_fall_back_to_the_built_in_defaults(tmp_path):
    config = load_acquisition_config(tmp_path / "nothing.yaml")

    assert config == AcquisitionConfig()


def test_local_config_path_is_derived_from_the_versioned_one():
    assert local_config_path(Path("config/acquisition.yaml")) == Path(
        "config/acquisition.local.yaml"
    )
