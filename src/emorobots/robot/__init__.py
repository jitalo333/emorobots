"""The robot simulator: a stand-in for the real robot, speaking the same wire.

This package is one of the two independent processes. It may import
``emorobots.core`` — the protocol layer is the only thing the runner and the
robot are allowed to share — and nothing else from this project. Replacing the
simulator with the real robot must require no change anywhere in
``experiment/``, ``core/``, ``ui/`` or ``acquisition/``.
"""

from __future__ import annotations
