"""Transport interface, the arrival timestamp, and byte-to-message assembly.

Requirement 6 of CLAUDE.md — "timestamps are sacred" — is enforced structurally
here rather than by discipline:

* :class:`Stamped` has no default for ``received_at``. Constructing one without
  a timestamp is a ``TypeError``, not a silent zero.
* :class:`MessageReceiver` is the *only* thing in this package that constructs
  a :class:`Stamped`. Its :meth:`~MessageReceiver.feed` method takes raw bytes
  and its very first statement reads the clock, before any parsing and before
  anything is queued. Backends hand it bytes; they never see a message that has
  not been stamped yet, because a message does not exist until after the stamp
  is taken.
* The timestamp is therefore the moment the *bytes* arrived in the reading
  thread, not the moment the JSON finished parsing, and never the moment the
  state machine dequeued it.

A single ``recv()`` can return several lines at once; every message in one
chunk shares that chunk's arrival timestamp. Stamps are therefore monotonically
non-decreasing, never strictly increasing.

Dependency constraints: standard library plus ``emorobots.core.clock`` and
``emorobots.core.messages``.
"""

from __future__ import annotations

import logging
import math
import queue
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from emorobots.core.messages import AnyMessage, BaseMessage, MessageDecodeError, decode

__all__ = [
    "DEFAULT_MAX_LINE_BYTES",
    "MessageReceiver",
    "NotConnectedError",
    "Stamped",
    "Transport",
    "TransportClosedError",
    "TransportError",
    "drain",
]

logger = logging.getLogger(__name__)

#: A peer that never sends a newline must not be able to exhaust our memory.
DEFAULT_MAX_LINE_BYTES = 1 << 20


class TransportError(RuntimeError):
    """Base class for transport failures."""


class TransportClosedError(TransportError):
    """The transport has been closed and cannot be used again."""


class NotConnectedError(TransportError):
    """There is currently no peer to send to.

    Recoverable: the client reconnects on its own, and the server adopts the
    next inbound connection. Callers decide whether to retry or to give up.
    """


@dataclass(frozen=True)
class Stamped:
    """One inbound message, plus when its bytes arrived.

    ``received_at`` is a reading on the clock returned by
    :mod:`emorobots.core.clock` — ``pylsl.local_clock()`` in any real session.
    It is the timestamp that must be threaded through to the LSL marker outlet
    and to ``events.jsonl``; it must never be recomputed downstream.
    """

    message: AnyMessage
    received_at: float

    def __post_init__(self) -> None:
        if not math.isfinite(self.received_at):
            raise ValueError(f"received_at must be finite, got {self.received_at!r}")

    @property
    def transit_s(self) -> float:
        """Arrival minus the sender's own timestamp.

        Only meaningful when both ends share a clock domain, which they do not
        when the robot runs on another machine. Useful as a sanity check, not
        as a measurement.
        """
        return self.received_at - self.message.sender_time


@runtime_checkable
class Transport(Protocol):
    """A bidirectional channel carrying v1 envelopes.

    Implementations must never block in :meth:`poll` for longer than
    ``timeout``: it is called from the Qt main thread on a 5 ms timer.
    """

    def send(self, message: BaseMessage) -> None:
        """Send one message. Raises :class:`NotConnectedError` if no peer."""
        ...

    def poll(self, timeout: float = 0.0) -> list[Stamped]:
        """Return everything received so far, waiting up to ``timeout`` seconds.

        Waits only for the *first* message; anything already queued behind it
        is returned in the same call without further waiting.
        """
        ...

    def close(self) -> None:
        """Release sockets and stop threads. Idempotent."""
        ...


def drain(sink: queue.Queue[Stamped], timeout: float = 0.0) -> list[Stamped]:
    """Pop everything available from ``sink``, waiting up to ``timeout``.

    Shared by every backend so that ``poll`` semantics cannot drift between
    them.
    """
    items: list[Stamped] = []
    if timeout > 0:
        try:
            items.append(sink.get(timeout=timeout))
        except queue.Empty:
            return items
    while True:
        try:
            items.append(sink.get_nowait())
        except queue.Empty:
            return items


class MessageReceiver:
    """Turns a byte stream into stamped messages on a queue.

    One instance per connection: the partial-line buffer belongs to a
    connection, and reusing it across a reconnect would splice the tail of a
    dead connection onto the head of a new one. The *sink* queue, by contrast,
    is shared and outlives connections, so messages already received are never
    lost when a peer disappears.

    Not thread-safe by design — exactly one reading thread feeds one receiver.
    """

    def __init__(
        self,
        sink: queue.Queue[Stamped],
        now: Callable[[], float],
        *,
        peer: str = "?",
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    ) -> None:
        self._sink = sink
        self._now = now
        self._peer = peer
        self._max_line_bytes = max_line_bytes
        self._buffer = bytearray()
        self._resyncing = False
        self.decoded_count = 0
        self.dropped_count = 0

    @property
    def pending_bytes(self) -> int:
        """Size of the incomplete trailing line, if any."""
        return len(self._buffer)

    def feed(self, chunk: bytes) -> int:
        """Stamp, split, decode and queue. Returns how many messages were queued.

        The clock is read on the first line of this method, before anything
        else happens. Do not move it.
        """
        received_at = self._now()

        if not chunk:
            return 0

        self._buffer.extend(chunk)
        if len(self._buffer) > self._max_line_bytes and b"\n" not in self._buffer:
            logger.error(
                "Peer %s sent %d bytes with no newline; discarding and "
                "resynchronising at the next newline.",
                self._peer,
                len(self._buffer),
            )
            self._buffer.clear()
            self._resyncing = True
            self.dropped_count += 1
            return 0

        queued = 0
        while True:
            index = self._buffer.find(b"\n")
            if index < 0:
                break
            line = bytes(self._buffer[:index])
            del self._buffer[: index + 1]

            if self._resyncing:
                # Tail of an over-long line we already gave up on.
                self._resyncing = False
                continue

            if self._queue_line(line, received_at):
                queued += 1

        return queued

    def _queue_line(self, line: bytes, received_at: float) -> bool:
        line = line.rstrip(b"\r")
        if not line.strip():
            return False
        try:
            message = decode(line)
        except MessageDecodeError as error:
            self.dropped_count += 1
            logger.warning(
                "Dropping malformed line from %s: %s (line=%r)",
                self._peer,
                error,
                line[:200],
            )
            return False

        try:
            self._sink.put_nowait(Stamped(message=message, received_at=received_at))
        except queue.Full:
            self.dropped_count += 1
            logger.error(
                "Inbound queue is full; dropped %s %r from %s. The state "
                "machine is not draining.",
                message.kind,
                message.name,
                self._peer,
            )
            return False

        self.decoded_count += 1
        return True
