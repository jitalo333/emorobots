"""Transports for the v1 robot envelope, and nothing else.

The LabRecorder Remote Control Server is a second, unrelated protocol —
newline-delimited plain text, no envelope, no acknowledgement — and it lives
entirely in ``emorobots.acquisition.labrecorder``. Routing it through here
would couple ``core`` to acquisition concerns.

Backends: TCP (robot is the server, runner is the client) and loopback (tests).
There is deliberately no stdio backend.
"""

from __future__ import annotations

from emorobots.core.transport.base import (
    MessageReceiver,
    NotConnectedError,
    Stamped,
    Transport,
    TransportClosedError,
    TransportError,
    drain,
)
from emorobots.core.transport.loopback import LoopbackTransport, loopback_pair
from emorobots.core.transport.tcp_json import TcpJsonClient, TcpJsonServer

__all__ = [
    "LoopbackTransport",
    "MessageReceiver",
    "NotConnectedError",
    "Stamped",
    "TcpJsonClient",
    "TcpJsonServer",
    "Transport",
    "TransportClosedError",
    "TransportError",
    "drain",
    "loopback_pair",
]
