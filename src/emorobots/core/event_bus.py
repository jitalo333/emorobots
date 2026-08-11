"""The one queue the state machine reads, and the uniform item it reads.

Three producers feed the finite state machine, and they run on three different
threads: the transport reader thread (robot events), the recorder worker thread
(recording confirmations and health), and the Qt main thread (key presses).
They all push onto one :class:`EventBus`, and the FSM drains it single-threaded
with no locks.

Everything comes out as an :class:`Arrival`, so the FSM matches on one shape
whether the input came off a socket or off a keyboard.

**Timestamps.** An ``Arrival`` cannot exist without one:

* :meth:`EventBus.publish_message` copies :attr:`Stamped.received_at` verbatim.
  The bus never reads a clock on that path, so routing a message through it
  cannot move a message's timestamp, no matter how long the FSM took to drain.
* :meth:`EventBus.publish_signal` takes ``at`` as a keyword argument with no
  default. A caller that has not already read the clock in its own thread gets
  a ``TypeError``, not a plausible-looking stamp taken at the wrong moment.

Stamps are monotonically **non-decreasing, not strictly increasing**: one
``recv()`` can carry several lines, and every message in that chunk shares the
chunk's stamp. Nothing downstream may deduplicate on the timestamp, and any
ordering of arrivals must be stable.

Dependency constraints: standard library plus ``emorobots.core.messages`` and
``emorobots.core.transport.base``. Knows nothing about any particular
experiment: the *names* of signals are the caller's vocabulary, not this
module's.
"""

from __future__ import annotations

import logging
import math
import queue
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from emorobots.core.messages import AnyMessage
from emorobots.core.transport.base import Stamped, Transport

__all__ = ["Arrival", "ArrivalKind", "EventBus"]

logger = logging.getLogger(__name__)


class ArrivalKind(StrEnum):
    """Where an arrival came from."""

    #: Decoded off the wire, from the robot.
    MESSAGE = "message"
    #: Raised locally: a key press, a recorder callback, a supervisor.
    SIGNAL = "signal"


@dataclass(frozen=True)
class Arrival:
    """One input to the state machine, with the time it actually arrived.

    ``received_at`` is a reading on the process clock (``pylsl.local_clock()``
    in any real session), taken by whoever observed the input, in the thread
    that observed it. It is the timestamp that goes to the marker outlet and to
    ``events.jsonl``, and it must never be recomputed downstream.
    """

    name: str
    kind: ArrivalKind
    source: str
    received_at: float
    payload: Mapping[str, Any] = field(default_factory=dict)
    message: AnyMessage | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.received_at):
            raise ValueError(f"received_at must be finite, got {self.received_at!r}")
        if not isinstance(self.payload, MappingProxyType):
            object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))

    @classmethod
    def from_message(cls, stamped: Stamped) -> Arrival:
        """Wrap an inbound wire message, preserving its arrival stamp exactly."""
        message = stamped.message
        return cls(
            name=message.name,
            kind=ArrivalKind.MESSAGE,
            source=message.sender,
            received_at=stamped.received_at,
            payload=message.payload,
            message=message,
        )

    @property
    def origin_time(self) -> float | None:
        """The sender's own timestamp, for wire messages. None for signals.

        Not comparable with :attr:`received_at` unless both ends share a clock
        domain, which they do not when the robot runs on another machine. It is
        recorded because it is the only trace of when the far side thought the
        event happened.
        """
        return None if self.message is None else self.message.sender_time

    @property
    def message_id(self) -> str | None:
        """The wire message's id — the only correct identity for an event."""
        return None if self.message is None else self.message.id

    @property
    def in_reply_to(self) -> str | None:
        """The id of the command this answers, when it answers one."""
        return None if self.message is None else self.message.in_reply_to


class EventBus:
    """A thread-safe queue of :class:`Arrival` items, drained by the FSM."""

    def __init__(self, maxsize: int = 0) -> None:
        self._queue: queue.Queue[Arrival] = queue.Queue(maxsize=maxsize)
        self.published_count = 0
        self.dropped_count = 0

    def publish(self, arrival: Arrival) -> bool:
        """Enqueue an arrival. Returns False if the queue was full."""
        try:
            self._queue.put_nowait(arrival)
        except queue.Full:
            self.dropped_count += 1
            logger.error(
                "Event bus is full; dropped %s %r from %s. The state machine "
                "is not draining.",
                arrival.kind.value,
                arrival.name,
                arrival.source,
            )
            return False
        self.published_count += 1
        return True

    def publish_message(self, stamped: Stamped) -> Arrival:
        """Enqueue an inbound wire message, keeping its arrival stamp intact."""
        arrival = Arrival.from_message(stamped)
        self.publish(arrival)
        return arrival

    def publish_signal(
        self,
        name: str,
        *,
        at: float,
        source: str,
        payload: Mapping[str, Any] | None = None,
    ) -> Arrival:
        """Enqueue a locally raised input.

        ``at`` has no default on purpose. It is the moment the key was pressed
        or the recorder answered, read in that thread — not the moment the FSM
        happens to dequeue this.
        """
        arrival = Arrival(
            name=name,
            kind=ArrivalKind.SIGNAL,
            source=source,
            received_at=at,
            payload=payload or {},
        )
        self.publish(arrival)
        return arrival

    def pump(self, transport: Transport, timeout: float = 0.0) -> int:
        """Move everything the transport has received onto the bus.

        Returns the number of messages moved. This hop cannot alter a
        timestamp: :meth:`publish_message` copies the stamp the reader thread
        took when the bytes landed.
        """
        moved = 0
        for stamped in transport.poll(timeout):
            self.publish_message(stamped)
            moved += 1
        return moved

    def drain(self, timeout: float = 0.0) -> list[Arrival]:
        """Pop everything available, waiting up to ``timeout`` for the first.

        Order is arrival order and is never re-sorted. Equal timestamps are
        normal traffic — a burst delivered in one chunk shares one stamp — so
        sorting by time here would be free licence to reorder a burst.
        """
        items: list[Arrival] = []
        if timeout > 0:
            try:
                items.append(self._queue.get(timeout=timeout))
            except queue.Empty:
                return items
        while True:
            try:
                items.append(self._queue.get_nowait())
            except queue.Empty:
                return items

    @property
    def pending(self) -> int:
        """Approximate number of arrivals waiting. For instrumentation only."""
        return self._queue.qsize()
