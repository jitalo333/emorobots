"""Run one experiment session with the researcher's window.

    python scripts/run_robot_sim.py             # in one terminal, first
    python scripts/run_experiment_gui.py        # in another

    python scripts/run_experiment_gui.py --no-lsl      # no outlet, no recording
    python scripts/run_experiment_gui.py --no-eeg-view # no inlet either

SPACE advances, ESC twice inside the configured window aborts, and the
subject's numeric keypad 1/2/3 are the three valences. Closing the window is an
abort, not an exit: the session is stopped properly and the window closes once
the recorder has confirmed its flush.

This is the **GUI composition root**, and like ``scripts/run_experiment.py`` it
is allowed to know about layers that must not know about each other. It is the
one place that imports ``ui/``, ``inputs/``, ``experiment/`` and
``acquisition/`` at once:

* the LSL marker outlet and LabRecorder reach the runner as injected ports,
  because ``experiment/`` may not import ``acquisition/``;
* the EEG inlet reaches the viewer as an injected sample source, because
  ``ui/`` may not either — resolution lives in ``acquisition/lsl_discovery``,
  which resolves by name and refuses to choose between two amplifiers.

Without ``--no-lsl`` the acquisition gate runs first and **refuses** the session
if the marker stream is not confirmed to be recorded. Exit code 3 means that.

``--no-lsl`` does not turn the viewer off. It disables the marker outlet and
the recording, which are outlets; the viewer is an inlet and a passive one.
``--no-eeg-view`` is what skips it.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from PySide6.QtWidgets import QApplication  # noqa: E402

from emorobots.acquisition.config import (  # noqa: E402
    DEFAULT_ACQUISITION_CONFIG_PATH,
    load_acquisition_config,
)
from emorobots.acquisition.recorder_service import (  # noqa: E402
    Acquisition,
    build_live_acquisition,
)
from emorobots.core import clock  # noqa: E402
from emorobots.core.event_bus import EventBus  # noqa: E402
from emorobots.experiment.protocol_def import ExperimentState  # noqa: E402
from emorobots.experiment.runner import (  # noqa: E402
    AutoOperator,
    HandshakeError,
    ManualOperator,
    SessionRefused,
    SessionSetup,
    build_parser,
    prepare_session,
)
from emorobots.experiment.runner import main as run_headless_main  # noqa: E402
from emorobots.inputs.key_map import InputRouter, KeyMapper  # noqa: E402
from emorobots.inputs.qt_key_source import QtKeySource  # noqa: E402
from emorobots.ui.config import (  # noqa: E402
    DEFAULT_UI_CONFIG_PATH,
    UiConfig,
    load_ui_config,
)
from emorobots.ui.main_window import EEGAttachment, MainWindow  # noqa: E402
from emorobots.ui.session_bridge import (  # noqa: E402
    ObservedTransport,
    ObservingEventBus,
    ReplyLatencyTracker,
)

logger = logging.getLogger("run_experiment_gui")


def build_gui_parser() -> argparse.ArgumentParser:
    """The headless runner's options, plus the three the window adds."""
    parser = build_parser()
    parser.prog = "run_experiment_gui.py"
    parser.description = (
        "Run one experiment session with the researcher's window: status "
        "panel, live EEG viewer and event console. SPACE advances, double ESC "
        "aborts, numeric keypad 1/2/3 are the subject's three valences."
    )
    parser.add_argument(
        "--ui-config",
        type=Path,
        default=_REPO_ROOT / DEFAULT_UI_CONFIG_PATH,
        help="UI YAML: window size, font sizes, viewer scale and thresholds. "
        "Machine-specific values belong in the gitignored ui.local.yaml.",
    )
    parser.add_argument(
        "--eeg-stream",
        default=None,
        help="Name of the EEG stream to view. Defaults to streams.eeg_name "
        "from config/acquisition.yaml. Resolved by name; two streams sharing "
        "one name is an error, never a choice.",
    )
    parser.add_argument(
        "--no-eeg-view",
        action="store_true",
        help="Do not open an EEG inlet at all. The status panel and event "
        "console still work. Unrelated to --no-lsl, which is about outlets.",
    )
    parser.add_argument(
        "--auto-operator",
        action="store_true",
        help="DEVELOPMENT ONLY. Let the headless operator press the "
        "researcher's and the subject's keys, so a session can be soaked "
        "without a human. Never use this for a real subject: nothing on "
        "screen would distinguish the resulting recording from one somebody "
        "actually ran.",
    )
    return parser


def build_acquisition(
    bus: EventBus, now: Callable[[], float], session_dir: Path
) -> Acquisition:
    """Create the marker outlet, then the recorder around it.

    The order is load-bearing: LabRecorder can only record a stream that
    already existed when it resolved.
    """
    config = load_acquisition_config(_REPO_ROOT / DEFAULT_ACQUISITION_CONFIG_PATH)
    return build_live_acquisition(
        bus=bus, now=now, session_dir=session_dir, config=config
    )


def attach_eeg(stream_name: str, timeout_s: float) -> EEGAttachment:
    """Resolve the EEG stream and open an inlet on it, or say why not.

    Never fatal. The viewer is a monitor; the thing that refuses a session over
    a missing stream is the acquisition gate, and it is about the recording.
    """
    try:
        from emorobots.acquisition import lsl_discovery
    except Exception as error:  # pylsl absent, or no LSL library on the box
        return EEGAttachment.unavailable(f"LSL is not available here: {error}")

    try:
        info = lsl_discovery.resolve_by_name(stream_name, timeout=timeout_s)
        inlet = lsl_discovery.open_inlet(info)
        full = inlet.info()
        return EEGAttachment(
            source=inlet,
            channel_labels=lsl_discovery.channel_labels(full),
            nominal_srate=float(full.nominal_srate()),
            stream_name=str(full.name()),
        )
    except Exception as error:
        logger.warning("No EEG viewer this session: %s", error)
        return EEGAttachment.unavailable(str(error))


def main(argv: list[str] | None = None) -> int:
    """Exit codes match the headless runner's, plus 0 for a window closed.

    0 the session reached DONE, 1 it did not, 2 bad configuration, 3 the
    acquisition gate refused to start.
    """
    args = build_gui_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    if args.dump_diagram:
        # Inherited from the headless parser, and worth honouring here too:
        # somebody who has the GUI command in their history should not have to
        # remember that the diagram lives behind the other one.
        return run_headless_main(["--dump-diagram", "--config", str(args.config)])

    try:
        ui_config = load_ui_config(args.ui_config)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    # Created before anything Qt-shaped is built, and before the gate: a
    # QApplication is cheap and a widget constructed without one crashes.
    app = QApplication(sys.argv[:1])

    bus = ObservingEventBus()
    latency = ReplyLatencyTracker()
    operator: object = (
        AutoOperator(bus, clock.get_clock().now)
        if args.auto_operator
        else ManualOperator()
    )

    try:
        setup = prepare_session(
            args,
            acquisition_factory=build_acquisition,
            bus=bus,
            operator=operator,
            wrap_transport=lambda inner: ObservedTransport(inner, latency),
        )
    except SessionRefused as error:
        print(f"error: {error}", file=sys.stderr)
        return error.code

    if setup.verification is not None:
        print(setup.verification.describe())
    if args.auto_operator:
        logger.warning(
            "--auto-operator is on. This session presses its own keys and is "
            "a development soak, not a recording of anybody."
        )

    try:
        return _run_window(app, setup, ui_config, bus, latency, args)
    finally:
        setup.close()


def _run_window(
    app: QApplication,
    setup: SessionSetup,
    ui_config: UiConfig,
    bus: ObservingEventBus,
    latency: ReplyLatencyTracker,
    args: argparse.Namespace,
) -> int:
    runner = setup.runner

    # Blocking, by up to handshake_timeout_s, and deliberately done before the
    # event loop starts: a multi-second wait inside a running loop would freeze
    # the window it is supposed to be opening.
    try:
        runner.begin()
    except HandshakeError as error:
        print(f"error: {error}", file=sys.stderr)
        runner.close()
        return 1

    eeg = (
        EEGAttachment.unavailable("--no-eeg-view was given.")
        if args.no_eeg_view
        else attach_eeg(
            args.eeg_stream or _default_eeg_name(),
            ui_config.eeg.resolve_timeout_s,
        )
    )

    key_source = QtKeySource(
        InputRouter(bus, KeyMapper(runner.config.keys)), setup.now
    )
    # Application-wide, so a focused control cannot swallow the subject's
    # answer and SPACE cannot toggle a checkbox instead of advancing.
    app.installEventFilter(key_source)

    window = MainWindow(
        runner,
        ui_config,
        bus=bus,
        latency=latency,
        key_source=key_source,
        eeg=eeg,
        now=setup.now,
        # An unattended soak has to terminate; an attended session must not
        # close the screen the researcher is about to read.
        close_when_done=args.auto_operator,
    )
    window.show()
    window.raise_()
    window.activateWindow()

    app.exec()

    # The window closes its own files, but a window destroyed by something
    # other than its close path would not have. Idempotent either way.
    runner.close()
    final_state = runner.machine.state
    print(f"session {setup.session_id} finished in {final_state}: {setup.session_dir}")
    return 0 if final_state == ExperimentState.DONE.value else 1


def _default_eeg_name() -> str:
    config = load_acquisition_config(_REPO_ROOT / DEFAULT_ACQUISITION_CONFIG_PATH)
    return config.eeg_stream_name


if __name__ == "__main__":
    raise SystemExit(main())
