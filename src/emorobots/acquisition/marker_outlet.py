"""The live ``pylsl.StreamOutlet`` behind :class:`core.event_log.MarkerSink`.

This is the object whose absence from a recording is invisible. An XDF with
clean EEG and no marker stream looks healthy in every way until somebody tries
to epoch it, which is typically days later, and there is nothing to recover.
Two properties here exist because of that:

**The timestamp is passed through, never taken.** :meth:`LslMarkerOutlet.emit`
keeps the keyword-only ``timestamp`` with no default and hands it straight to
``push_sample``. It must never call ``local_clock()``: doing so would place the
marker at push time — tens of milliseconds after the event, jittered by the
drain loop, and inconsistent with the same event in ``events.jsonl``. There is
no code path in this module that reads a clock.

**The outlet can prove it is being recorded.** :meth:`is_resolvable` answers
"can LabRecorder see this stream at all", and :meth:`wait_for_consumer` answers
"did LabRecorder actually attach to it". Both are blocking and both belong to
the startup gate in :mod:`emorobots.acquisition.recorder_service`, never to the
FSM thread.

Only the FSM thread calls :meth:`emit`. ``pylsl`` gives no ordering guarantee
across concurrent writers, and markers that reach the XDF out of order are
silently wrong rather than loudly broken.

Dependency constraints: standard library plus ``pylsl`` and this package.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pylsl

from emorobots.acquisition.lsl_discovery import (
    DEFAULT_RESOLVE_TIMEOUT_S,
    Resolver,
    StreamDescription,
    pylsl_resolver,
    resolve_by_name,
)

__all__ = [
    "LslMarkerOutlet",
    "MarkerStreamSpec",
    "OutletClosedError",
]

logger = logging.getLogger(__name__)


class OutletClosedError(RuntimeError):
    """The marker outlet was closed and cannot push, resolve or wait.

    The prototype set ``self.outlet = None`` on close, so a later push failed
    with ``AttributeError: 'NoneType' object has no attribute 'push_sample'``.
    Closing must leave a usable object that says what happened.
    """


@dataclass(frozen=True)
class MarkerStreamSpec:
    """How the marker stream announces itself on the network.

    ``source_id`` is what makes the stream recoverable across a restart, and
    what LabRecorder uses to recognise it as the same stream. Keep it stable
    per study, not per session.
    """

    name: str = "EmorobotsMarkers"
    source_id: str = "emorobots_markers_v1"
    stream_type: str = "Markers"

    def to_info(self) -> Any:
        return pylsl.StreamInfo(
            name=self.name,
            type=self.stream_type,
            channel_count=1,
            nominal_srate=pylsl.IRREGULAR_RATE,
            channel_format=pylsl.cf_string,
            source_id=self.source_id,
        )


class LslMarkerOutlet:
    """A ``MarkerSink`` that publishes to LSL, so LabRecorder can record it.

    The outlet is created in the constructor, on purpose: it must exist before
    LabRecorder runs ``update`` and ``select all``, or the marker stream is not
    in the recording at all.
    """

    def __init__(
        self,
        spec: MarkerStreamSpec | None = None,
        *,
        outlet: Any | None = None,
        outlet_factory: Callable[[MarkerStreamSpec], Any] | None = None,
        resolve: Resolver = pylsl_resolver,
    ) -> None:
        self.spec = spec if spec is not None else MarkerStreamSpec()
        self._resolve = resolve
        self._lock = threading.Lock()
        self._closed = False
        self.pushed_count = 0

        if outlet is not None:
            self._outlet: Any | None = outlet
        else:
            factory = outlet_factory or (
                lambda spec: pylsl.StreamOutlet(spec.to_info())
            )
            self._outlet = factory(self.spec)
        logger.info(
            "Marker outlet %r is live (source_id %r)",
            self.spec.name,
            self.spec.source_id,
        )

    # -- MarkerSink ----------------------------------------------------------

    def emit(self, marker: str, *, timestamp: float) -> None:
        """Push one encoded marker at the time the event actually happened.

        ``timestamp`` is the stamp the reader thread took on arrival, threaded
        all the way through the bus, the FSM and the event recorder to here. It
        is not defaulted and it is not recomputed.
        """
        outlet = self._require_outlet()
        outlet.push_sample([marker], timestamp)
        self.pushed_count += 1
        logger.debug("marker %s @ %.6f", marker, timestamp)

    def close(self) -> None:
        """Release the outlet, leaving an object that still answers. Idempotent.

        Call this only after LabRecorder has stopped: destroying the outlet
        while it is being recorded ends the marker stream early, and the last
        markers of the session are the ones that say how it ended.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._outlet = None
        logger.info(
            "Marker outlet %r closed after %d markers",
            self.spec.name,
            self.pushed_count,
        )

    @property
    def is_closed(self) -> bool:
        return self._closed

    # -- the verification gate -----------------------------------------------

    def is_resolvable(self, timeout: float = DEFAULT_RESOLVE_TIMEOUT_S) -> bool:
        """Whether this outlet can be discovered on the network by its name.

        Step 2 of the marker-verification sequence. An outlet that exists in
        this process but is not resolvable — a firewall, a multicast-less
        interface, a network the machine just changed — cannot be recorded, and
        this is where that is cheap to notice.
        """
        self._require_outlet()
        try:
            resolve_by_name(self.spec.name, timeout=timeout, resolve=self._resolve)
        except Exception as error:
            logger.error("Marker stream %r did not resolve: %s", self.spec.name, error)
            return False
        return True

    def wait_for_consumer(self, timeout: float = 10.0) -> bool:
        """Whether anything has actually subscribed to this outlet.

        Step 4, and the strongest evidence available before a session that the
        markers are going somewhere. LabRecorder subscribes when the stream is
        selected for recording, so a false here means the stream was resolved
        too late for ``select all`` and would have been dropped silently.

        Blocking. The recorder's own thread or the startup gate calls this; the
        FSM thread never does.
        """
        outlet = self._require_outlet()
        return bool(outlet.wait_for_consumers(timeout))

    def has_consumer(self) -> bool:
        """Whether a consumer is attached right now. Does not block."""
        return bool(self._require_outlet().have_consumers())

    def describe(self) -> StreamDescription:
        """The stream's summary fields, for ``session_metadata.json``."""
        return StreamDescription(
            name=self.spec.name,
            type=self.spec.stream_type,
            channel_count=1,
            nominal_srate=0.0,
            source_id=self.spec.source_id,
            hostname="",
        )

    # -- internals -----------------------------------------------------------

    def _require_outlet(self) -> Any:
        outlet = self._outlet
        if self._closed or outlet is None:
            raise OutletClosedError(
                f"Marker outlet {self.spec.name!r} is closed. It is closed once "
                f"per session, after the recording has stopped; anything that "
                f"still needs to emit a marker is running too late."
            )
        return outlet
