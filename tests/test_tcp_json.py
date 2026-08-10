"""TCP backend: both roles, real sockets, real threads.

The robot is the server and the runner is the client, as decided in CLAUDE.md,
so these tests wire them up that way round. Every test binds port 0 and reads
back the assigned port, so the suite never collides with a real session or with
a parallel test run.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Iterator

import pytest

from emorobots.core.messages import (
    Command,
    CommandName,
    Event,
    EventName,
    MessageFactory,
    ProtocolVersionError,
    UnknownMessage,
    verify_protocol_version,
)
from emorobots.core.transport.base import NotConnectedError, TransportClosedError
from emorobots.core.transport.tcp_json import TcpJsonClient, TcpJsonServer
from helpers import wait_until


@pytest.fixture
def server() -> Iterator[TcpJsonServer]:
    instance = TcpJsonServer("127.0.0.1", 0).start()
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture
def client(server: TcpJsonServer) -> Iterator[TcpJsonClient]:
    instance = TcpJsonClient(
        "127.0.0.1", server.port, retry_initial_s=0.01, retry_max_s=0.05
    ).start()
    try:
        assert instance.wait_until_connected(5.0)
        assert server.wait_for_client(5.0)
        yield instance
    finally:
        instance.close()


def _poll_one(transport, timeout: float = 5.0):
    received = transport.poll(timeout=timeout)
    assert received, "nothing arrived within the timeout"
    return received[0]


def _collect(transport, count: int, timeout: float = 10.0) -> list:
    """Poll until ``count`` messages have accumulated, or fail the test."""
    received: list = []

    def enough() -> bool:
        received.extend(transport.poll(0.05))
        return len(received) >= count

    assert wait_until(enough, timeout), (
        f"expected {count} messages, got {len(received)}"
    )
    return received


# -- round trip --------------------------------------------------------------


def test_command_travels_from_runner_to_robot(
    server: TcpJsonServer, client: TcpJsonClient, pc_factory: MessageFactory
):
    sent = pc_factory.command(CommandName.START_STIMULUS, {"trial_index": 7})

    client.send(sent)

    stamped = _poll_one(server)
    assert isinstance(stamped.message, Command)
    assert stamped.message == sent


def test_event_travels_from_robot_to_runner(
    server: TcpJsonServer, client: TcpJsonClient, robot_factory: MessageFactory
):
    sent = robot_factory.event(
        EventName.STIMULUS_MILESTONE,
        {"trial_index": 0, "milestone_name": "left_arm_up"},
    )

    server.send(sent)

    stamped = _poll_one(client)
    assert isinstance(stamped.message, Event)
    assert stamped.message == sent


def test_handshake_round_trip(
    server: TcpJsonServer,
    client: TcpJsonClient,
    pc_factory: MessageFactory,
    robot_factory: MessageFactory,
):
    hello = pc_factory.command(CommandName.HELLO, {"protocol_version": 1})
    client.send(hello)

    received_hello = _poll_one(server).message
    server.send(
        robot_factory.reply_to(
            received_hello,
            EventName.READY,
            {"protocol_version": 1, "robot_id": "sim-01"},
        )
    )

    ready = _poll_one(client).message
    assert ready.name == "READY"
    assert ready.in_reply_to == hello.id


def test_burst_of_messages_arrives_in_order(
    server: TcpJsonServer, client: TcpJsonClient, robot_factory: MessageFactory
):
    total = 200
    for index in range(total):
        server.send(
            robot_factory.event(
                EventName.STIMULUS_MILESTONE, {"trial_index": 0, "n": index}
            )
        )

    received = _collect(client, total)

    assert [item.message.payload["n"] for item in received] == list(range(total))
    stamps = [item.received_at for item in received]
    assert stamps == sorted(stamps)


# -- framing over real recv() boundaries -------------------------------------


def test_object_split_across_two_sends_decodes_once_complete(
    server: TcpJsonServer, robot_factory: MessageFactory
):
    """A JSON object cut in half at the TCP layer must still decode.

    The halves are written with a poll in between, so the server almost
    certainly sees two separate ``recv()`` calls — which is exactly the
    condition that breaks a naive "one recv, one message" reader.
    """
    line = robot_factory.event(
        EventName.STIMULUS_ENDED, {"trial_index": 3, "is_last": True}
    ).to_line()
    raw = socket.create_connection(("127.0.0.1", server.port), timeout=5.0)
    try:
        assert server.wait_for_client(5.0)
        raw.sendall(line[:15])
        assert server.poll(0.2) == []

        raw.sendall(line[15:])
        stamped = _poll_one(server)
    finally:
        raw.close()

    assert stamped.message.name == "STIMULUS_ENDED"
    assert stamped.message.payload["is_last"] is True


def test_several_objects_in_one_send_all_decode(
    server: TcpJsonServer, robot_factory: MessageFactory
):
    blob = b"".join(
        robot_factory.event(EventName.STIMULUS_MILESTONE, {"n": index}).to_line()
        for index in range(5)
    )
    raw = socket.create_connection(("127.0.0.1", server.port), timeout=5.0)
    try:
        assert server.wait_for_client(5.0)
        raw.sendall(blob)
        received = _collect(server, 5)
    finally:
        raw.close()

    assert [item.message.payload["n"] for item in received] == [0, 1, 2, 3, 4]
    # One recv() means one arrival: these messages share a timestamp, which is
    # non-decreasing rather than strictly increasing. That is correct.
    assert len({item.received_at for item in received}) <= 5


def test_malformed_line_does_not_kill_the_reader(
    server: TcpJsonServer, robot_factory: MessageFactory
):
    good = robot_factory.event(EventName.BLANK_SHOWN).to_line()
    raw = socket.create_connection(("127.0.0.1", server.port), timeout=5.0)
    try:
        assert server.wait_for_client(5.0)
        raw.sendall(b"{ this is not json }\n")
        raw.sendall(good)
        stamped = _poll_one(server)
    finally:
        raw.close()

    assert stamped.message.name == "BLANK_SHOWN"


def test_unknown_name_is_delivered_not_dropped(server: TcpJsonServer):
    line = (
        json.dumps(
            {
                "v": 1,
                "id": "u9",
                "kind": "event",
                "name": "ROBOT_OVERHEATED",
                "sender": "robot",
                "sender_time": 1.0,
                "payload": {"celsius": 91},
            }
        ).encode()
        + b"\n"
    )
    raw = socket.create_connection(("127.0.0.1", server.port), timeout=5.0)
    try:
        assert server.wait_for_client(5.0)
        raw.sendall(line)
        stamped = _poll_one(server)
    finally:
        raw.close()

    assert isinstance(stamped.message, UnknownMessage)
    assert stamped.message.payload["celsius"] == 91


# -- version mismatch at the handshake ---------------------------------------


def test_version_mismatch_at_handshake_fails_loudly(
    server: TcpJsonServer,
    client: TcpJsonClient,
    pc_factory: MessageFactory,
    robot_factory: MessageFactory,
):
    client.send(pc_factory.command(CommandName.HELLO, {"protocol_version": 1}))
    hello = _poll_one(server).message

    # A robot built against a newer spec answers with its own version.
    server.send(
        robot_factory.reply_to(
            hello, EventName.READY, {"protocol_version": 2, "robot_id": "sim-next"}
        )
    )
    ready = _poll_one(client).message

    with pytest.raises(ProtocolVersionError, match="Protocol version mismatch"):
        verify_protocol_version(ready)


# -- disconnection and reconnection ------------------------------------------


def test_client_reconnects_and_keeps_messages_received_before_the_drop(
    robot_factory: MessageFactory,
):
    first = TcpJsonServer("127.0.0.1", 0).start()
    port = first.port
    client = TcpJsonClient(
        "127.0.0.1", port, retry_initial_s=0.01, retry_max_s=0.05
    ).start()
    try:
        assert client.wait_until_connected(5.0)
        assert first.wait_for_client(5.0)

        # Sent before the server dies, and deliberately NOT polled yet.
        first.send(robot_factory.event(EventName.STIMULUS_STARTED, {"trial_index": 0}))
        assert wait_until(lambda: client._sink.qsize() == 1, 5.0)

        first.close()
        assert client.wait_until_disconnected(5.0)

        second = TcpJsonServer("127.0.0.1", port).start()
        try:
            assert wait_until(lambda: client.connect_count >= 2, 10.0)
            assert second.wait_for_client(5.0)
            second.send(
                robot_factory.event(
                    EventName.STIMULUS_ENDED, {"trial_index": 0, "is_last": True}
                )
            )

            received = _collect(client, 2)
        finally:
            second.close()
    finally:
        client.close()

    assert [item.message.name for item in received] == [
        "STIMULUS_STARTED",
        "STIMULUS_ENDED",
    ]
    stamps = [item.received_at for item in received]
    assert stamps == sorted(stamps)


def test_incomplete_line_from_a_dead_connection_is_not_spliced_onto_the_next(
    robot_factory: MessageFactory,
):
    """A truncated line must be discarded, not joined to the next connection.

    Splicing them would produce one syntactically valid but semantically
    fabricated message — the worst possible failure mode for an event log.
    """
    server = TcpJsonServer("127.0.0.1", 0).start()
    port = server.port
    client = TcpJsonClient(
        "127.0.0.1", port, retry_initial_s=0.01, retry_max_s=0.05
    ).start()
    try:
        assert client.wait_until_connected(5.0)
        assert server.wait_for_client(5.0)

        truncated = robot_factory.event(
            EventName.STIMULUS_MILESTONE, {"trial_index": 0, "milestone_name": "x"}
        ).to_line()[:20]
        server._connection.sendall(truncated)  # half a line, then the server dies
        server.close()
        assert client.wait_until_disconnected(5.0)

        replacement = TcpJsonServer("127.0.0.1", port).start()
        try:
            assert wait_until(lambda: client.connect_count >= 2, 10.0)
            assert replacement.wait_for_client(5.0)
            replacement.send(robot_factory.event(EventName.BLANK_SHOWN))

            received = _collect(client, 1)
        finally:
            replacement.close()
    finally:
        client.close()

    assert [item.message.name for item in received] == ["BLANK_SHOWN"]


def test_a_restarted_runner_takes_over_a_stale_connection(
    server: TcpJsonServer, robot_factory: MessageFactory
):
    """A runner that died without closing its socket must not lock out its restart.

    The stale connection is a raw socket that never reads and never closes —
    which is what the server sees when the runner process is killed. The new
    client must be adopted and must receive events.
    """
    stale = socket.create_connection(("127.0.0.1", server.port), timeout=5.0)
    try:
        assert server.wait_for_client(5.0)

        restarted = TcpJsonClient(
            "127.0.0.1", server.port, retry_initial_s=0.01, retry_max_s=0.05
        ).start()
        try:
            assert restarted.wait_until_connected(5.0)
            assert wait_until(lambda: server.accept_count >= 2, 5.0)

            server.send(robot_factory.event(EventName.BLANK_SHOWN))
            assert _poll_one(restarted).message.name == "BLANK_SHOWN"
        finally:
            restarted.close()
    finally:
        stale.close()


def test_send_without_a_client_raises(
    server: TcpJsonServer, robot_factory: MessageFactory
):
    with pytest.raises(NotConnectedError):
        server.send(robot_factory.event(EventName.BLANK_SHOWN))


def test_client_send_before_connecting_raises(pc_factory: MessageFactory):
    client = TcpJsonClient("127.0.0.1", 1, retry_initial_s=0.01, retry_max_s=0.02)
    client.start()
    try:
        with pytest.raises(NotConnectedError):
            client.send(pc_factory.command(CommandName.PING, {"ping_id": "p"}))
    finally:
        client.close()


def test_send_after_close_raises(
    server: TcpJsonServer, client: TcpJsonClient, pc_factory: MessageFactory
):
    client.close()

    with pytest.raises(TransportClosedError):
        client.send(pc_factory.command(CommandName.SHOW_BLANK))


def test_close_is_idempotent(server: TcpJsonServer, client: TcpJsonClient):
    client.close()
    client.close()
    server.close()
    server.close()


def test_client_survives_a_server_that_never_appears():
    client = TcpJsonClient("127.0.0.1", 1, retry_initial_s=0.01, retry_max_s=0.02)
    client.start()
    try:
        assert client.wait_until_connected(0.3) is False
        assert client.poll(0.05) == []
    finally:
        client.close()
