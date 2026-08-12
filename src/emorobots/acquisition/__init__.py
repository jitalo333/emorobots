"""Everything that touches LSL and LabRecorder.

This layer exists so that ``core/`` and ``experiment/`` never do. It is injected
into the runner as two ports — a :class:`emorobots.core.event_log.MarkerSink`
and an :class:`emorobots.experiment.actions.RecorderPort` — both of which are
structural protocols, so nothing here is imported by the layers it serves.

Dependency constraints: may import ``emorobots.core`` and third-party packages
(``pylsl``, ``PyYAML``). Must import nothing from ``emorobots.experiment``,
``emorobots.robot`` or ``emorobots.ui``; ``tests/test_architecture.py`` checks
it. The FSM's vocabulary of recording signals is mirrored here as
:class:`emorobots.acquisition.recorder_service.RecordingSignal` rather than
imported, and a test asserts the two agree.
"""

from __future__ import annotations
