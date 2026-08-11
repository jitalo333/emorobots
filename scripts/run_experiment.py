"""Run one experiment session, headless.

    python scripts/run_robot_sim.py          # in one terminal, first
    python scripts/run_experiment.py         # in another

    python scripts/run_experiment.py --dump-diagram > docs/session-fsm.mmd

Start the robot simulator first: the robot is the server and this is the
client. Until P4 there is no GUI, so the researcher's advance and the subject's
key presses are supplied automatically by the headless operator.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from emorobots.experiment.runner import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
