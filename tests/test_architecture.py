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
UI = SRC / "ui"
INPUTS = SRC / "inputs"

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
FORBIDDEN_FOR_ACQUISITION = ("experiment", "ui", "robot", "inputs")

#: ``ui/`` sits at the top and may reach down, with one exception:
#: ``acquisition``. The EEG inlet is resolved by the composition root, in
#: ``scripts/run_experiment_gui.py``, and injected — exactly as the recorder
#: and the marker sink are injected into the runner. An import here would put
#: stream resolution back inside the widget, which is where the prototype had
#: it and where its ``by_type["EEG"][0]`` came from.
FORBIDDEN_FOR_UI = ("acquisition", "robot")

#: ``inputs/`` is not a GUI. It translates key presses into the two logical
#: inputs the FSM knows, and a widget import would make it one.
FORBIDDEN_FOR_INPUTS = ("ui", "acquisition", "robot")

#: The testability split of P4, made mechanical.
#:
#: A GUI is the first deliverable here that cannot be fully asserted
#: headlessly, so the decisions were moved out of the widgets and into these
#: modules — the key map and its abort window, the scrolling buffer and its
#: srate == 0 fallback, the loop meters, and everything the status panel
#: displays. Each has a unit test that runs in CI with no display and no Qt
#: installed, and that only stays true while none of them imports a toolkit.
#:
#: The pressure this resists is real and gradual: one ``QColor`` in the buffer
#: to mark a dead channel, one ``QTimer`` in the key map to expire the abort
#: window, and the logic is inside a widget again.
QT_FREE_MODULES = (
    INPUTS / "key_map.py",
    UI / "config.py",
    UI / "eeg_buffer.py",
    UI / "metrics.py",
    UI / "session_bridge.py",
)

#: Toolkits those modules must stay importable without.
GUI_PACKAGES = ("PySide6", "pyqtgraph", "PyQt5", "PyQt6")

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


def _ui_modules() -> list[pathlib.Path]:
    modules = sorted(UI.rglob("*.py"))
    assert modules, f"no modules found under {UI}"
    return modules


def _input_modules() -> list[pathlib.Path]:
    modules = sorted(INPUTS.rglob("*.py"))
    assert modules, f"no modules found under {INPUTS}"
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


@pytest.mark.parametrize("module", _ui_modules(), ids=lambda path: path.name)
def test_ui_does_not_import_the_hardware_layer(module: pathlib.Path):
    """The EEG inlet is injected, exactly as the recorder and the sink are.

    Resolution belongs to ``acquisition/lsl_discovery``, which resolves by name
    and refuses to choose between two amplifiers. An import from here would put
    it back inside the widget, which is where the prototype kept it and where
    its ``resolve_byprop("type", "EEG")[0]`` came from.
    """
    tree = ast.parse(module.read_text(encoding="utf-8"))

    offenders = [
        name
        for name in _imported_names(tree)
        if any(name.startswith(f"emorobots.{layer}") for layer in FORBIDDEN_FOR_UI)
    ]

    assert not offenders, (
        f"{module.name} imports {offenders} — ui/ reaches the hardware only "
        f"through what the composition root injects."
    )


@pytest.mark.parametrize("module", _input_modules(), ids=lambda path: path.name)
def test_inputs_is_not_a_gui(module: pathlib.Path):
    tree = ast.parse(module.read_text(encoding="utf-8"))

    offenders = [
        name
        for name in _imported_names(tree)
        if any(name.startswith(f"emorobots.{layer}") for layer in FORBIDDEN_FOR_INPUTS)
    ]

    assert not offenders, (
        f"{module.name} imports {offenders} — inputs/ turns key presses into "
        f"logical inputs; the window connects to it, not the other way round."
    )


@pytest.mark.parametrize("module", QT_FREE_MODULES, ids=lambda path: path.name)
def test_the_headlessly_tested_modules_import_no_toolkit(module: pathlib.Path):
    """P4's testability split, enforced rather than intended.

    These five modules hold the decisions a GUI would otherwise bury: what a
    key means, whether two ESC presses fell inside the abort window, how a
    stream with no nominal rate is buffered, whether a state has stalled. Each
    is unit-tested in CI with no display. One toolkit import and that stops
    being possible — and the logic would then only be testable by a person
    looking at a screen, which is the outcome this phase was told to avoid.
    """
    tree = ast.parse(module.read_text(encoding="utf-8"))

    offenders = [
        name
        for name in _imported_names(tree)
        if name.split(".")[0] in GUI_PACKAGES
    ]

    assert not offenders, (
        f"{module.name} imports {offenders}. It is one of the modules that "
        f"must stay assertable without a display; move the widget-facing part "
        f"into ui/eeg_view.py, ui/status_panel.py, ui/main_window.py or "
        f"inputs/qt_key_source.py instead."
    )


def test_the_qt_free_modules_really_do_import_without_qt():
    """The import list is one check; actually importing them is the other.

    A transitive import — a pure module reaching a Qt one through a third —
    would pass the AST check above and still fail on a machine with no
    toolkit installed.
    """
    import importlib
    import sys

    for module in QT_FREE_MODULES:
        name = f"emorobots.{module.parent.name}.{module.stem}"
        importlib.import_module(name)

    loaded = sorted(
        package for package in GUI_PACKAGES if any(
            key == package or key.startswith(f"{package}.") for key in sys.modules
        )
    )
    assert not loaded, (
        f"importing the Qt-free modules pulled in {loaded}; something reaches "
        f"a toolkit transitively."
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
    _core_modules()
    + _experiment_modules()
    + _acquisition_modules()
    + _ui_modules()
    + _input_modules(),
    ids=lambda path: path.name,
)
def test_every_module_has_a_docstring(module: pathlib.Path):
    tree = ast.parse(module.read_text(encoding="utf-8"))

    assert ast.get_docstring(tree) is not None, f"{module.name} has no docstring"
