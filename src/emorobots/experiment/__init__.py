"""The concrete experiment: its transition table, its actions and its runner.

This package is the PC side of the pair of independent processes. It may import
``emorobots.core`` — the protocol layer, the FSM engine, the event log — and
nothing from ``emorobots.robot``. The runner's model of a session comes from
the wire protocol alone, never from the simulator's playlist, which is what
makes the real robot a drop-in replacement.

Everything hardware-facing arrives as an injected port: the transport, the
marker sink and the recorder. ``acquisition/`` supplies the live
implementations from P3 onwards; nothing in this package imports it.
"""

from __future__ import annotations
