"""Experiment-agnostic building blocks: clock, messages, transport, FSM, logging.

Dependency constraint: nothing in ``emorobots.core`` may import from
``emorobots.experiment``, ``emorobots.ui``, ``emorobots.robot`` or
``emorobots.acquisition``. ``core`` must also stay importable with no
third-party package installed at all, so a full simulated session can run in CI
with no EEG cap and no robot.
"""

from __future__ import annotations
