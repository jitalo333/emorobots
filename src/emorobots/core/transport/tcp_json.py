"""TCP transport for the v1 envelope: robot is the server, runner is the client.

Both roles live here because they are two halves of one wire contract, and
because both must assemble lines identically — a JSON object split across two
``recv()`` calls has to decode correctly on either side. They share
:class:`~emorobots.core.transport.base.MessageReceiver` for exactly that
reason.

Threading, per endpoint:

* one reading thread per live connection, which stamps arrival times and pushes
  onto a shared queue;
* one accept thread (server) or one connect/read supervisor thread (client);
* the caller's thread, which only ever calls ``send`` / ``poll`` / ``close``.

The inbound queue is created once per endpoint and never cleared. A client
whose server disappears and comes back keeps every message it had already
received; only the incomplete trailing line of the dead connection is dropped,
which is the only part that could not be interpreted anyway.

There is no ``time.sleep`` here. Waiting is done with ``threading.Event.wait``,
so ``close()`` interrupts a reconnect backoff immediately instead of after it
elapses.

Dependency constraints: standard library plus ``emorobots.core.clock``,
``emorobots.core.messages`` and this package's ``base``.
"""

from __future__ import annotations

import contextlib
import logging
import queue
import select
import socket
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

__all__ = ["DEFAULT_PORT", "TcpJsonClient", "TcpJsonServer"]

logger = logging.getLogger(__name__)

DEFAULT_PORT = 45123

#: How long a reading loop waits on ``select`` before rechecking its stop flag.
#: Sets the worst-case latency of ``close()``, not of message delivery.
_LOOP_TICK_S = 0.2

#: Socket timeout, which in practice only bounds ``sendall``. A send that times
#: out may have written half a line, which would desynchronise the peer's line
#: framing, so it is treated as a lost connection rather than a retryable error.
_SOCKET_TIMEOUT_S = 5.0

_RECV_BYTES = 65536


class TcpJsonServer:
    """Listening endpoint, used by the robot (simulator or real).

    Accepts one client at a time. A new connection *replaces* the current one:
    if the runner crashes without closing its socket cleanly, the server would
    otherwise hold a dead connection and refuse the runner's restart.

    This assumes the protocol's one-runner-one-robot topology. Two *live*
    clients pointed at the same robot would thrash — each
    :class:`TcpJsonClient` reconnects indefinitely, so they would take turns
    evicting each other. That is a misconfiguration, not a supported mode, and
    the "New client ... replaces the existing connection" warning logged on
    every eviction is what makes it visible.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        *,
        now: Callable[[], float] | None = None,
        queue_maxsize: int = 0,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    ) -> None:
        self.host = host
        self._requested_port = port
        self._now = now if now is not None else clock.now
        self._max_line_bytes = max_line_bytes

        self._sink: queue.Queue[Stamped] = queue.Queue(maxsize=queue_maxsize)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._client_connected = threading.Event()
        self._listener: socket.socket | None = None
        self._connection: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._reader_thread: threading.Thread | None = None
        self._closed = False
        self.accept_count = 0

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> TcpJsonServer:
        """Bind, listen and start accepting. Safe to call once."""
        if self._closed:
            raise TransportClosedError("server is closed")
        if self._listener is not None:
            return self

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((self.host, self._requested_port))
            listener.listen(1)
        except OSError:
            listener.close()
            raise
        listener.settimeout(_LOOP_TICK_S)
        self._listener = listener

        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="tcp-json-accept", daemon=True
        )
        self._accept_thread.start()
        logger.info("Robot transport listening on %s:%d", self.host, self.port)
        return self

    @property
    def port(self) -> int:
        """The bound port. Meaningful after :meth:`start`, including port 0."""
        if self._listener is None:
            return self._requested_port
        port: int = self._listener.getsockname()[1]
        return port

    @property
    def is_connected(self) -> bool:
        return self._connection is not None

    def wait_for_client(self, timeout: float = 5.0) -> bool:
        """Block until a client is connected. Returns False on timeout."""
        return self._client_connected.wait(timeout)

    def close(self) -> None:
        """Stop accepting, drop the connection, join threads. Idempotent."""
        if self._closed:
            return
        self._closed = True
        self._stop.set()

        with self._lock:
            listener, self._listener = self._listener, None
        if listener is not None:
            _shutdown_quietly(listener)

        self._drop_connection()

        for thread in (self._accept_thread, self._reader_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=2.0)
        logger.info("Robot transport closed")

    # -- Transport -----------------------------------------------------------

    def send(self, message: BaseMessage) -> None:
        if self._closed:
            raise TransportClosedError("server is closed")
        with self._lock:
            connection = self._connection
            if connection is None:
                raise NotConnectedError(
                    f"No client connected to {self.host}:{self.port}; "
                    f"cannot send {message.kind} {message.name!r}."
                )
            try:
                connection.sendall(message.to_line())
            except OSError as error:
                self._drop_connection()
                raise NotConnectedError(
                    f"Client connection lost while sending {message.name!r}"
                ) from error

    def poll(self, timeout: float = 0.0) -> list[Stamped]:
        return drain(self._sink, timeout)

    # -- internals -----------------------------------------------------------

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            listener = self._listener
            if listener is None:
                return
            try:
                connection, address = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                if not self._stop.is_set():
                    logger.debug("Accept loop ending", exc_info=True)
                return
            self._adopt(connection, address)

    def _adopt(self, connection: socket.socket, address: tuple[str, int]) -> None:
        peer = f"{address[0]}:{address[1]}"
        previous_reader: threading.Thread | None
        with self._lock:
            if self._connection is not None:
                logger.warning("New client %s replaces the existing connection", peer)
            self._drop_connection(keep_flag=True)
            previous_reader = self._reader_thread
            connection.settimeout(_SOCKET_TIMEOUT_S)
            self._connection = connection
            self.accept_count += 1
            self._client_connected.set()
            reader = threading.Thread(
                target=self._read_loop,
                args=(connection, peer),
                name=f"tcp-json-read-{peer}",
                daemon=True,
            )
            self._reader_thread = reader
        if previous_reader is not None and previous_reader.is_alive():
            previous_reader.join(timeout=1.0)
        reader.start()
        logger.info("Client connected: %s", peer)

    def _read_loop(self, connection: socket.socket, peer: str) -> None:
        receiver = MessageReceiver(
            self._sink, self._now, peer=peer, max_line_bytes=self._max_line_bytes
        )
        _pump(connection, receiver, self._stop)
        with self._lock:
            if self._connection is connection:
                self._drop_connection()
        logger.info("Client disconnected: %s", peer)

    def _drop_connection(self, *, keep_flag: bool = False) -> None:
        with self._lock:
            connection, self._connection = self._connection, None
            if not keep_flag:
                self._client_connected.clear()
        if connection is not None:
            _shutdown_quietly(connection)


class TcpJsonClient:
    """Connecting endpoint, used by the experiment runner.

    Reconnects on its own, with exponential backoff, for the whole lifetime of
    the object. The server going away is an expected condition — the robot may
    be restarted mid-setup — and must not cost the runner any message it had
    already received.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        *,
        now: Callable[[], float] | None = None,
        connect_timeout: float = 1.0,
        retry_initial_s: float = 0.05,
        retry_max_s: float = 2.0,
        queue_maxsize: int = 0,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    ) -> None:
        self.host = host
        self.port = port
        self._now = now if now is not None else clock.now
        self._connect_timeout = connect_timeout
        self._retry_initial_s = retry_initial_s
        self._retry_max_s = retry_max_s
        self._max_line_bytes = max_line_bytes

        self._sink: queue.Queue[Stamped] = queue.Queue(maxsize=queue_maxsize)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._connected = threading.Event()
        self._disconnected = threading.Event()
        self._disconnected.set()
        self._socket: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._closed = False
        self.connect_count = 0

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> TcpJsonClient:
        """Start the supervisor thread. Does not block on the first connect."""
        if self._closed:
            raise TransportClosedError("client is closed")
        if self._thread is not None:
            return self
        self._thread = threading.Thread(
            target=self._supervise, name="tcp-json-client", daemon=True
        )
        self._thread.start()
        return self

    @property
    def is_connected(self) -> bool:
        return self._connected.is_set()

    def wait_until_connected(self, timeout: float = 5.0) -> bool:
        """Block until connected. Returns False on timeout."""
        return self._connected.wait(timeout)

    def wait_until_disconnected(self, timeout: float = 5.0) -> bool:
        """Block until not connected. Returns False on timeout."""
        return self._disconnected.wait(timeout)

    def close(self) -> None:
        """Stop reconnecting, close the socket, join the thread. Idempotent."""
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        self._drop_socket()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=3.0)
        logger.info("Runner transport closed")

    # -- Transport -----------------------------------------------------------

    def send(self, message: BaseMessage) -> None:
        if self._closed:
            raise TransportClosedError("client is closed")
        with self._lock:
            connection = self._socket
            if connection is None:
                raise NotConnectedError(
                    f"Not connected to {self.host}:{self.port}; cannot send "
                    f"{message.kind} {message.name!r}."
                )
            try:
                connection.sendall(message.to_line())
            except OSError as error:
                self._drop_socket()
                raise NotConnectedError(
                    f"Connection to {self.host}:{self.port} lost while sending "
                    f"{message.name!r}"
                ) from error

    def poll(self, timeout: float = 0.0) -> list[Stamped]:
        return drain(self._sink, timeout)

    # -- internals -----------------------------------------------------------

    def _supervise(self) -> None:
        backoff = self._retry_initial_s
        while not self._stop.is_set():
            connection = self._try_connect()
            if connection is None:
                self._stop.wait(backoff)
                backoff = min(backoff * 2, self._retry_max_s)
                continue

            backoff = self._retry_initial_s
            peer = f"{self.host}:{self.port}"
            with self._lock:
                self._socket = connection
                self.connect_count += 1
                self._disconnected.clear()
                self._connected.set()
            logger.info("Connected to robot at %s", peer)

            # A fresh receiver per connection: the partial line left over from a
            # dead connection must never be spliced onto the new one. The sink
            # queue is shared and survives, so nothing already received is lost.
            receiver = MessageReceiver(
                self._sink, self._now, peer=peer, max_line_bytes=self._max_line_bytes
            )
            _pump(connection, receiver, self._stop)

            if receiver.pending_bytes:
                logger.warning(
                    "Discarding %d bytes of an incomplete line from %s after "
                    "disconnect",
                    receiver.pending_bytes,
                    peer,
                )
            self._drop_socket()
            if not self._stop.is_set():
                logger.warning("Lost connection to robot at %s; reconnecting", peer)

    def _try_connect(self) -> socket.socket | None:
        try:
            connection = socket.create_connection(
                (self.host, self.port), timeout=self._connect_timeout
            )
        except OSError:
            return None
        connection.settimeout(_SOCKET_TIMEOUT_S)
        return connection

    def _drop_socket(self) -> None:
        with self._lock:
            connection, self._socket = self._socket, None
            self._connected.clear()
            self._disconnected.set()
        if connection is not None:
            _shutdown_quietly(connection)


def _pump(
    connection: socket.socket,
    receiver: MessageReceiver,
    stop: threading.Event,
) -> None:
    """Read until EOF, error or stop, feeding every chunk to ``receiver``.

    The arrival timestamp is taken inside ``receiver.feed``, in this thread,
    before the bytes are parsed or queued. ``select`` rather than a socket
    timeout is what keeps this loop responsive to ``stop``, so the socket's own
    timeout stays long enough to be a sane bound on ``sendall``.
    """
    while not stop.is_set():
        try:
            readable, _, _ = select.select([connection], [], [], _LOOP_TICK_S)
        except (OSError, ValueError):
            return
        if not readable:
            continue
        try:
            chunk = connection.recv(_RECV_BYTES)
        except TimeoutError:
            continue
        except OSError:
            return
        if not chunk:
            return
        receiver.feed(chunk)


def _shutdown_quietly(connection: socket.socket) -> None:
    """Close a socket that may already be dead, in any state, without raising."""
    with contextlib.suppress(OSError):
        connection.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        connection.close()
