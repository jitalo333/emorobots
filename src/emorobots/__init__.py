"""emorobots — PC-side software for EEG acquisition with robot-driven stimulation.

Package layout and dependency direction are defined in ``CLAUDE.md``. The rule
that matters most here: ``emorobots.core`` imports nothing from
``emorobots.experiment``, ``emorobots.ui``, ``emorobots.robot`` or
``emorobots.acquisition``.

Importing this package asserts the interpreter contract (Python 3.11) before
anything else happens, so a session on the wrong interpreter fails at the first
import rather than at some later, more confusing point.
"""

from __future__ import annotations

from emorobots._interpreter import UnsupportedPythonError, check_python_version

check_python_version()

__version__ = "0.1.0"

__all__ = ["UnsupportedPythonError", "check_python_version"]
