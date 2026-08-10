"""emorobots — PC-side software for EEG acquisition with robot-driven stimulation.

Package layout and dependency direction are defined in ``CLAUDE.md``. The rule
that matters most here: ``emorobots.core`` imports nothing from
``emorobots.experiment``, ``emorobots.ui``, ``emorobots.robot`` or
``emorobots.acquisition``.
"""

from __future__ import annotations

__version__ = "0.1.0"
