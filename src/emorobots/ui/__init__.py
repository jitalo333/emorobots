"""The researcher's window, and the pure logic behind it.

A GUI is the first deliverable here that cannot be fully asserted headlessly,
so the package is split along that line and the split is enforced by
``tests/test_architecture.py`` rather than by intent:

* **No Qt, tested in CI** — :mod:`emorobots.ui.config`,
  :mod:`emorobots.ui.eeg_buffer`, :mod:`emorobots.ui.metrics` and
  :mod:`emorobots.ui.session_bridge`. The scrolling buffer and its
  ``nominal_srate == 0`` fallback, the RMS readout, the drain-loop jitter
  counter, the reply-latency matcher and everything the status panel displays
  are decided in these four modules.
* **Qt, needs a person looking** — :mod:`emorobots.ui.eeg_view`,
  :mod:`emorobots.ui.status_panel`, :mod:`emorobots.ui.event_console` and
  :mod:`emorobots.ui.main_window`. They lay out and render what the modules
  above computed.

This ``__init__`` imports nothing, so the pure half stays importable on a
machine with no Qt installed at all.

``ui/`` imports ``core/``, ``experiment/`` and ``inputs/``. It does **not**
import ``acquisition/``: the EEG inlet is resolved by the composition root in
``scripts/run_experiment_gui.py`` and injected, exactly as the recorder and the
marker sink are injected into the runner.
"""

from __future__ import annotations
