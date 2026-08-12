"""Run one experiment session, headless.

    python scripts/run_robot_sim.py          # in one terminal, first
    python scripts/run_experiment.py         # in another

    python scripts/run_experiment.py --no-lsl        # no outlet, no recording
    python scripts/run_experiment.py --dump-diagram > docs/session-fsm.mmd

Start the robot simulator first: the robot is the server and this is the
client. Until P4 there is no GUI, so the researcher's advance and the subject's
key presses are supplied automatically by the headless operator.

This file is the **composition root**. It is the one place allowed to know
about both ``experiment/`` and ``acquisition/`` at once: the runner reaches the
LSL marker outlet and LabRecorder through injected ports, and requirement 3
forbids ``experiment/`` from importing the layer that provides them. Without
``--no-lsl`` this builds the live acquisition layer and runs its startup gate,
which **refuses** the session if the marker stream is not confirmed to be
recorded. Exit code 3 means exactly that.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from emorobots.acquisition.config import (  # noqa: E402
    DEFAULT_ACQUISITION_CONFIG_PATH,
    load_acquisition_config,
)
from emorobots.acquisition.recorder_service import (  # noqa: E402
    Acquisition,
    build_live_acquisition,
)
from emorobots.core.event_bus import EventBus  # noqa: E402
from emorobots.experiment.runner import main  # noqa: E402


def _build_acquisition(
    bus: EventBus, now: Callable[[], float], session_dir: Path
) -> Acquisition:
    """Create the marker outlet and the LabRecorder-backed recorder.

    The outlet is created first and the recorder is built around it, because
    LabRecorder can only record a stream that already existed when it resolved.
    """
    config = load_acquisition_config(_REPO_ROOT / DEFAULT_ACQUISITION_CONFIG_PATH)
    return build_live_acquisition(
        bus=bus, now=now, session_dir=session_dir, config=config
    )


if __name__ == "__main__":
    raise SystemExit(main(acquisition_factory=_build_acquisition))
