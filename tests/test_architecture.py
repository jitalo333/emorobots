"""Mechanical enforcement of the two structural rules that P0 can already break.

CLAUDE.md requirement 3 says to *enforce* the dependency direction, not merely
to respect it, and requirement 5 says a full simulated session must run with no
hardware. Both are cheap to check by parsing imports, and both get harder to
notice by eye as the package grows — so they are checked here from the start.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "emorobots"
CORE = SRC / "core"
EXPERIMENT = SRC / "experiment"
ACQUISITION = SRC / "acquisition"

#: Layers that sit above core. core may not import any of them, ever.
FORBIDDEN_LAYERS = ("experiment", "ui", "robot", "acquisition", "inputs")

#: Layers the PC-side experiment may not import. ``robot`` is the other
#: independent process: the two share the protocol layer and nothing else, and
#: the real robot has to be a drop-in replacement for the simulator.
#: ``acquisition`` and ``ui`` sit above ``experiment`` and arrive as injected
#: ports, never as imports.
FORBIDDEN_FOR_EXPERIMENT = ("robot", "ui", "acquisition")

#: Layers the acquisition side may not import. ``experiment`` in particular:
#: the recorder and the marker outlet are ports the runner injects, and an
#: import the other way would mean the acquisition layer knew about this study.
#: It is why ``RecordingSignal`` mirrors the FSM's signal names instead of
#: importing them — a duplication that only stays honest because
#: ``test_the_recorder_signals_match_the_fsm_vocabulary`` below checks it.
FORBIDDEN_FOR_ACQUISITION = ("experiment", "ui", "robot")

#: Third-party packages core must stay importable without. pylsl is optional by
#: design (see core/clock.py); everything else is simply not a core concern.
FORBIDDEN_TOP_LEVEL_IMPORTS = ("pylsl", "PySide6", "pyqtgraph", "numpy", "pyxdf")


def _core_modules() -> list[pathlib.Path]:
    modules = sorted(CORE.rglob("*.py"))
    assert modules, f"no modules found under {CORE}"
    return modules


def _experiment_modules() -> list[pathlib.Path]:
    modules = sorted(EXPERIMENT.rglob("*.py"))
    assert modules, f"no modules found under {EXPERIMENT}"
    return modules


def _acquisition_modules() -> list[pathlib.Path]:
    modules = sorted(ACQUISITION.rglob("*.py"))
    assert modules, f"no modules found under {ACQUISITION}"
    return modules


def _imported_names(tree: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.append(node.module)
    return names


@pytest.mark.parametrize("module", _core_modules(), ids=lambda path: path.name)
def test_core_does_not_import_upper_layers(module: pathlib.Path):
    tree = ast.parse(module.read_text(encoding="utf-8"))

    offenders = [
        name
        for name in _imported_names(tree)
        if any(name.startswith(f"emorobots.{layer}") for layer in FORBIDDEN_LAYERS)
    ]

    assert not offenders, (
        f"{module.name} imports {offenders} — core/ must not depend on layers above it."
    )


@pytest.mark.parametrize("module", _core_modules(), ids=lambda path: path.name)
def test_core_has_no_top_level_third_party_imports(module: pathlib.Path):
    """A top-level ``import pylsl`` in core would break the no-hardware rule.

    ``core/clock.py`` reaches for pylsl deliberately, but through
    ``importlib.import_module`` inside a try block, so importing core never
    fails on a machine without LSL.
    """
    tree = ast.parse(module.read_text(encoding="utf-8"))

    offenders = [
        name
        for name in _imported_names(tree)
        if name.split(".")[0] in FORBIDDEN_TOP_LEVEL_IMPORTS
    ]

    assert not offenders, (
        f"{module.name} imports {offenders} at module level; core/ must import "
        f"cleanly with no third-party package installed."
    )


@pytest.mark.parametrize("module", _experiment_modules(), ids=lambda path: path.name)
def test_experiment_does_not_import_the_robot_or_the_layers_above_it(
    module: pathlib.Path,
):
    """The two processes share the protocol layer and nothing else.

    An import of ``emorobots.robot`` from ``experiment/`` would mean the PC's
    model of the session came from the simulator rather than from the wire, and
    swapping in the real robot in P6 would stop being a no-op.
    """
    tree = ast.parse(module.read_text(encoding="utf-8"))

    offenders = [
        name
        for name in _imported_names(tree)
        if any(
            name.startswith(f"emorobots.{layer}") for layer in FORBIDDEN_FOR_EXPERIMENT
        )
    ]

    assert not offenders, (
        f"{module.name} imports {offenders} — experiment/ may import core/ and "
        f"itself, and reaches everything else through an injected port."
    )


@pytest.mark.parametrize("module", _acquisition_modules(), ids=lambda path: path.name)
def test_acquisition_does_not_import_the_layers_it_serves(module: pathlib.Path):
    """``acquisition/`` is injected into the runner, never imported by it.

    An import of ``emorobots.experiment`` from here would put the study's
    vocabulary inside the layer that talks to the hardware, and the recorder
    would stop being something a different experiment could reuse unchanged.
    """
    tree = ast.parse(module.read_text(encoding="utf-8"))

    offenders = [
        name
        for name in _imported_names(tree)
        if any(
            name.startswith(f"emorobots.{layer}")
            for layer in FORBIDDEN_FOR_ACQUISITION
        )
    ]

    assert not offenders, (
        f"{module.name} imports {offenders} — acquisition/ may import core/ and "
        f"itself, and is reached from above only as an injected port."
    )


def test_the_recorder_signals_match_the_fsm_vocabulary():
    """The price of not importing ``experiment`` from ``acquisition``.

    ``RecordingSignal`` restates the four recording signal names the transition
    table listens for. Restating them is the right trade — the alternative is a
    dependency from the hardware layer onto the study — but only while
    something checks that they still agree. A drifted name would not raise
    anywhere: the recorder would publish an arrival no row matches, the FSM
    would log it as unhandled, and ``STARTING_RECORDING`` would simply never
    end.
    """
    from emorobots.acquisition.recorder_service import RecordingSignal
    from emorobots.experiment.protocol_def import Signal

    fsm_names = {signal.value for signal in Signal}
    recorder_names = {signal.value for signal in RecordingSignal}

    assert recorder_names <= fsm_names, (
        f"{sorted(recorder_names - fsm_names)} is published by the recorder but "
        f"no transition in protocol_def.py can be triggered by it."
    )
    # Every RECORDING_* trigger the table knows about must have a publisher.
    assert {name for name in fsm_names if name.startswith("RECORDING_")} == (
        recorder_names
    )


@pytest.mark.parametrize(
    "module",
    _core_modules() + _experiment_modules() + _acquisition_modules(),
    ids=lambda path: path.name,
)
def test_every_module_has_a_docstring(module: pathlib.Path):
    tree = ast.parse(module.read_text(encoding="utf-8"))

    assert ast.get_docstring(tree) is not None, f"{module.name} has no docstring"
