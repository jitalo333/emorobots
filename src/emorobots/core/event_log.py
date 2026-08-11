"""The session's own record of what happened: ``events.jsonl``, ``events.csv``,
and the marker stream.

``events.jsonl`` is deliberately redundant with the XDF. If LabRecorder fails,
or resolves the marker stream too late to record it, the session timeline is
still fully reconstructible from this file.

Three rules hold this together.

**One writer, one order.** Every record gets a ``seq`` assigned here, in the
order the FSM produced it. ``seq`` is the identity and the order; the timestamp
is neither. Arrival stamps are non-decreasing, so a burst delivered in one
``recv()`` shares a single stamp — deduplicating or sorting on time would
collapse or reorder real events, and nothing downstream would notice.

**The timestamp is carried, never taken.** :meth:`EventRecorder.record` reads no
clock. It writes the ``at`` it was given, which traces back to the moment the
bytes landed in the reader thread, and hands that same value to the marker
sink. The marker in the XDF and the line in ``events.jsonl`` therefore describe
the same instant by construction rather than by discipline.

**The sink is injected.** :class:`MarkerSink` is an interface;
:class:`NullMarkerSink` satisfies it with no hardware, which is what ``--no-lsl``
and the whole test suite run on. The live ``pylsl.StreamOutlet`` implementation
belongs to the acquisition layer and arrives in P3 — importing it here would
make ``core/`` require a working LSL install.

Dependency constraints: standard library plus ``emorobots.core.markers``.
"""

from __future__ import annotations

import csv
import json
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import IO, Any, Protocol

from emorobots.core.markers import Marker, MarkerCodec, MarkerEncodeError

__all__ = [
    "CSV_COLUMNS",
    "EventRecorder",
    "LoggedEvent",
    "MarkerSink",
    "NullMarkerSink",
    "RecorderClosedError",
]

logger = logging.getLogger(__name__)

#: Column order of ``events.csv``. ``seq`` first because it, not ``at``, is
#: what orders and identifies a row.
CSV_COLUMNS = (
    "seq",
    "at",
    "name",
    "kind",
    "source",
    "state",
    "origin_time",
    "message_id",
    "in_reply_to",
    "payload",
)


class RecorderClosedError(RuntimeError):
    """The event recorder has been closed and cannot accept more events."""


def _dumps(value: Any) -> str:
    """Serialise for the event log, never raising.

    ``default=repr`` is the whole point. Wire payloads are JSON by
    construction, so a value that cannot be encoded means a locally built
    payload is wrong — and losing the event, and every event after it, is a far
    worse outcome than writing a ``repr`` that makes the anomaly visible in the
    file.
    """
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=repr)


@dataclass(frozen=True)
class LoggedEvent:
    """One line of the session record.

    ``at`` is on the session clock and was taken when the event happened. ``seq``
    is assigned by the recorder and is the row's identity.
    """

    seq: int
    at: float
    name: str
    kind: str
    source: str
    state: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    origin_time: float | None = None
    message_id: str | None = None
    in_reply_to: str | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.at):
            raise ValueError(f"at must be finite, got {self.at!r}")
        if not isinstance(self.payload, MappingProxyType):
            object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))

    def to_dict(self) -> dict[str, Any]:
        """The ``events.jsonl`` object."""
        return {
            "seq": self.seq,
            "at": self.at,
            "name": self.name,
            "kind": self.kind,
            "source": self.source,
            "state": self.state,
            "origin_time": self.origin_time,
            "message_id": self.message_id,
            "in_reply_to": self.in_reply_to,
            "payload": dict(self.payload),
        }

    def to_marker(self) -> Marker:
        """The marker that represents this event on the LSL stream."""
        return Marker(name=self.name, fields=self.payload)


class MarkerSink(Protocol):
    """Where markers go. Implemented by a null sink here, by LSL in P3.

    ``timestamp`` is keyword-only and has no default, on purpose. The value must
    be the stamp taken when the event arrived; a sink that could default it
    would let a caller silently place every marker at push time — tens of
    milliseconds late, jittered by the drain loop, and inconsistent with the
    same event in ``events.jsonl``. Forgetting it has to be a ``TypeError``.
    """

    def emit(self, marker: str, *, timestamp: float) -> None:
        """Push one encoded marker at the given time on the session clock."""
        ...

    def close(self) -> None:
        """Release the outlet. Idempotent."""
        ...


class NullMarkerSink:
    """A sink that records what it was given and pushes nothing anywhere.

    Used under ``--no-lsl``, in every test, and as the whole of P2. It keeps
    what it received so a test can assert on the timestamps that were passed,
    which is the property most worth guarding.
    """

    def __init__(self) -> None:
        self.emitted: list[tuple[str, float]] = []
        self._closed = False

    def emit(self, marker: str, *, timestamp: float) -> None:
        if self._closed:
            raise RecorderClosedError("marker sink is closed")
        self.emitted.append((marker, timestamp))
        logger.debug("marker %s @ %.6f", marker, timestamp)

    def close(self) -> None:
        self._closed = True

    @property
    def is_closed(self) -> bool:
        return self._closed


class EventRecorder:
    """Writes ``events.jsonl`` and ``events.csv``, and feeds the marker sink.

    Every line is flushed as it is written. The rate is a few events per second
    and the cost of a lost tail is the analysable part of a session, so
    buffering would be trading something valuable for something free.
    """

    def __init__(
        self,
        directory: Path,
        *,
        sink: MarkerSink,
        codec: MarkerCodec | None = None,
        jsonl_name: str = "events.jsonl",
        csv_name: str = "events.csv",
    ) -> None:
        self.directory = Path(directory)
        self.jsonl_path = self.directory / jsonl_name
        self.csv_path = self.directory / csv_name
        self._sink = sink
        self._codec = codec if codec is not None else MarkerCodec()
        self._seq = 0
        self._closed = False

        self.directory.mkdir(parents=True, exist_ok=True)
        self._jsonl: IO[str] = self.jsonl_path.open("w", encoding="utf-8", newline="\n")
        self._csv_file: IO[str] = self.csv_path.open("w", encoding="utf-8", newline="")
        self._csv = csv.writer(self._csv_file, lineterminator="\n")
        self._csv.writerow(CSV_COLUMNS)
        self._csv_file.flush()

    # -- writing -------------------------------------------------------------

    def record(
        self,
        name: str,
        *,
        at: float,
        kind: str,
        source: str,
        state: str,
        payload: Mapping[str, Any] | None = None,
        origin_time: float | None = None,
        message_id: str | None = None,
        in_reply_to: str | None = None,
    ) -> LoggedEvent:
        """Write one event to both files and to the marker sink.

        ``at`` is keyword-only with no default for the same reason
        :meth:`MarkerSink.emit` is: this method must never be the place where a
        timestamp is invented. It reads no clock.
        """
        if self._closed:
            raise RecorderClosedError(
                f"Event recorder for {self.directory} is closed; cannot record "
                f"{name!r}."
            )

        self._seq += 1
        event = LoggedEvent(
            seq=self._seq,
            at=at,
            name=name,
            kind=kind,
            source=source,
            state=state,
            payload=payload or {},
            origin_time=origin_time,
            message_id=message_id,
            in_reply_to=in_reply_to,
        )
        self._write(event)
        self._emit_marker(event)
        return event

    def _write(self, event: LoggedEvent) -> None:
        self._jsonl.write(_dumps(event.to_dict()) + "\n")
        self._jsonl.flush()

        payload = _dumps(dict(event.payload))
        self._csv.writerow(
            [
                event.seq,
                repr(event.at),
                event.name,
                event.kind,
                event.source,
                event.state,
                "" if event.origin_time is None else repr(event.origin_time),
                event.message_id or "",
                event.in_reply_to or "",
                payload,
            ]
        )
        self._csv_file.flush()

    def _emit_marker(self, event: LoggedEvent) -> None:
        """Push the event to the marker sink, with the timestamp it arrived at.

        A payload that cannot be encoded costs its fields, never the marker: a
        gap in the marker stream is invisible in the XDF, whereas a marker with
        no fields is still an event at the right time.
        """
        try:
            text = self._codec.encode(event.to_marker())
        except MarkerEncodeError:
            logger.exception(
                "Could not encode the payload of %r (seq %d) as a marker; "
                "emitting the event name alone. events.jsonl still has the "
                "full payload.",
                event.name,
                event.seq,
            )
            text = self._codec.encode(Marker(name=event.name))
        self._sink.emit(text, timestamp=event.at)

    # -- lifecycle -----------------------------------------------------------

    @property
    def count(self) -> int:
        """How many events have been written.

        ``inspect_session.py`` reconciles this against the marker count in the
        XDF. They must agree exactly, including across a burst of events that
        share one timestamp.
        """
        return self._seq

    @property
    def is_closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Flush and close both files and the sink. Idempotent."""
        if self._closed:
            return
        self._closed = True
        for handle in (self._jsonl, self._csv_file):
            try:
                handle.flush()
                handle.close()
            except OSError:
                logger.exception("Failed to close an event log file cleanly")
        self._sink.close()
        logger.info("Event log closed: %d events in %s", self._seq, self.directory)

    def __enter__(self) -> EventRecorder:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()
