"""In-process transport pair, for tests and for running a session with no robot.

Delivery goes through the real encode/decode path and the same
:class:`~emorobots.core.transport.base.MessageReceiver` the TCP backend uses.
That is deliberate: a loopback that passed objects around directly would not
catch a payload that cannot be serialised, and would let framing bugs survive
until the first run against real hardware.

The one honest difference from TCP: delivery is synchronous, so the arrival
timestamp is taken in the *sender's* thread rather than in a dedicated reading
thread. The guarantee that matters is unchanged — the stamp is taken when the
bytes are handed over, before anything is queued, and never at dequeue time.

Dependency constraints: standard library plus ``emorobots.core.clock``,
``emorobots.core.messages`` and this package's ``base``.
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable

from emorobots.core import clock
from emorobots.core.messages import BaseMessage
from emorobots.core.transport.base import (
    DEFAULT_MAX_LINE_BYTES,
    MessageReceiver,
    NotConnectedError,
    Stamped,
    TransportClosedError,
    drain,
)

__all__ = ["LoopbackTransport", "loopback_pair"]

logger = logging.getLogger(__name__)


class LoopbackTransport:
    """One end of an in-process pair. Build them with :func:`loopback_pair`."""

    def __init__(
        self,
        name: str = "loopback",
        *,
        now: Callable[[], float] | None = None,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    ) -> None:
        self.name = name
        self._now = now if now is not None else clock.now
        self._sink: queue.Queue[Stamped] = queue.Queue()
        self._receiver = MessageReceiver(
            self._sink, self._now, peer=name, max_line_bytes=max_line_bytes
        )
        self._lock = threading.RLock()
        self._peer: LoopbackTransport | None = None
        self._closed = False

    # -- wiring --------------------------------------------------------------

    def attach(self, peer: LoopbackTransport) -> None:
        """Connect this endpoint to ``peer``, in both directions."""
        with self._lock:
            self._peer = peer
        with peer._lock:  # two halves of one logical object
            peer._peer = self

    @property
    def is_connected(self) -> bool:
        return self._peer is not None and not self._closed

    # -- Transport -----------------------------------------------------------

    def send(self, message: BaseMessage) -> None:
        with self._lock:
            if self._closed:
                raise TransportClosedError(f"{self.name} transport is closed")
            peer = self._peer
        if peer is None:
            raise NotConnectedError(
                f"{self.name} transport has no peer attached; cannot send "
                f"{message.kind} {message.name!r}."
            )
        peer.feed_bytes(message.to_line())

    def poll(self, timeout: float = 0.0) -> list[Stamped]:
        return drain(self._sink, timeout)

    def close(self) -> None:
        """Detach from the peer. Anything already received stays pollable."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            peer, self._peer = self._peer, None
        if peer is not None:
            with peer._lock:  # two halves of one logical object
                peer._peer = None

    # -- raw injection -------------------------------------------------------

    def feed_bytes(self, chunk: bytes) -> int:
        """Deliver raw bytes to this endpoint, as a socket read would.

        Public so tests can split a JSON object across two calls and prove that
        line reassembly works on this backend too. Returns the number of
        complete messages that were decoded and queued.
        """
        if self._closed:
            raise TransportClosedError(f"{self.name} transport is closed")
        return self._receiver.feed(chunk)


def loopback_pair(
    *,
    now: Callable[[], float] | None = None,
    names: tuple[str, str] = ("pc", "robot"),
) -> tuple[LoopbackTransport, LoopbackTransport]:
    """Return two attached endpoints sharing one clock."""
    left = LoopbackTransport(names[0], now=now)
    right = LoopbackTransport(names[1], now=now)
    left.attach(right)
    return left, right
