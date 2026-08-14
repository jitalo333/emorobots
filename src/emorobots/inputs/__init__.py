"""Turning physical key presses into the two logical inputs the FSM knows.

Split in two on purpose, and the split is enforced by
``tests/test_architecture.py``:

* :mod:`emorobots.inputs.key_map` is **pure**. It imports no Qt, decides
  everything — which key means what, whether the keypad modifier was required,
  whether two ``ESC`` presses fell inside the abort window — and publishes the
  resulting signal onto the event bus. All of it is unit-tested headlessly.
* :mod:`emorobots.inputs.qt_key_source` is the **shim**. It reads the clock,
  drops auto-repeats, translates one ``QKeyEvent`` into one
  :class:`~emorobots.inputs.key_map.PhysicalKey`, and hands it over. It holds
  no policy, so there is nothing in it a headless test would want to assert.

Nothing in this package is imported by ``core/``, ``experiment/``,
``acquisition/`` or ``robot/``.
"""

from __future__ import annotations
