"""The v1 robot wire protocol: envelope, message types, encoding and decoding.

This is the only module the runner and the robot simulator are allowed to
share. Replacing the simulator with the real robot must require no change
outside this protocol layer.

Wire format is newline-delimited JSON, UTF-8, one object per line::

    {"v": 1, "id": "a3f1c2...", "kind": "command", "name": "START_STIMULUS",
     "sender": "pc", "sender_time": 1234.5678,
     "in_reply_to": null, "payload": {"trial_index": 3}}

Two failure modes are deliberately distinguished:

``MessageDecodeError``
    The line is structurally broken — not JSON, not an object, or missing a
    required envelope field. There is nothing to forward-compatibly interpret,
    so the caller (the transport reader thread) logs it and drops the line.

:class:`UnknownMessage`
    The envelope is well formed but names something this runner does not know:
    an unrecognised ``name``, an unrecognised ``kind``, or an envelope version
    other than 1. This never raises. The real robot may be built against a
    newer spec than this runner, and losing the whole session to an unknown
    message would be far worse than logging it and continuing.

Dependency constraints: standard library only. In particular this module does
*not* import :mod:`emorobots.core.clock`. :class:`MessageFactory` takes its
time source as a required argument, so the timestamp on an outbound message is
always something the caller chose deliberately.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, ClassVar

__all__ = [
    "PROTOCOL_VERSION",
    "AnyMessage",
    "BaseMessage",
    "Command",
    "CommandName",
    "Event",
    "EventName",
    "MessageDecodeError",
    "MessageFactory",
    "MessageKind",
    "ProtocolVersionError",
    "UnknownMessage",
    "decode",
    "encode",
    "verify_protocol_version",
]

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1


class MessageKind(StrEnum):
    """The ``kind`` envelope field."""

    COMMAND = "command"
    EVENT = "event"
    UNKNOWN = "unknown"


class CommandName(StrEnum):
    """Commands, PC to robot."""

    HELLO = "HELLO"
    SHOW_INSTRUCTION = "SHOW_INSTRUCTION"
    START_STIMULUS = "START_STIMULUS"
    SHOW_BLANK = "SHOW_BLANK"
    ABORT = "ABORT"
    PING = "PING"


class EventName(StrEnum):
    """Events, robot to PC.

    ``PONG`` is listed in CLAUDE.md only as the expected reply to ``PING`` and
    not in the events table; it is an event by construction and is included
    here.
    """

    READY = "READY"
    INSTRUCTION_SHOWN = "INSTRUCTION_SHOWN"
    STIMULUS_STARTED = "STIMULUS_STARTED"
    STIMULUS_MILESTONE = "STIMULUS_MILESTONE"
    STIMULUS_ENDED = "STIMULUS_ENDED"
    BLANK_SHOWN = "BLANK_SHOWN"
    ABORTED = "ABORTED"
    ERROR = "ERROR"
    PONG = "PONG"


class MessageDecodeError(ValueError):
    """A line could not be interpreted as a v1 envelope at all."""


class ProtocolVersionError(RuntimeError):
    """The peer announced a protocol version this runner cannot speak."""


@dataclass(frozen=True)
class BaseMessage:
    """The envelope shared by every message on the wire.

    ``payload`` is stored as a read-only mapping. Messages are handed across
    module boundaries, never bare dicts, and a frozen message whose payload
    could still be mutated in place would be a lie.
    """

    KIND: ClassVar[MessageKind] = MessageKind.UNKNOWN

    id: str
    name: str
    sender: str
    sender_time: float
    in_reply_to: str | None = None
    # default_factory, not a shared MappingProxyType constant: Python 3.11's
    # dataclasses rejects an unhashable default, and a mapping proxy is
    # unhashable. __post_init__ wraps whatever arrives here anyway.
    payload: Mapping[str, Any] = field(default_factory=dict)
    v: int = PROTOCOL_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.payload, MappingProxyType):
            object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))

    @property
    def kind(self) -> str:
        """The ``kind`` string as it appears on the wire."""
        return self.KIND.value

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-ready envelope, in the documented field order."""
        return {
            "v": self.v,
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "sender": self.sender,
            "sender_time": self.sender_time,
            "in_reply_to": self.in_reply_to,
            "payload": dict(self.payload),
        }

    def to_json(self) -> str:
        """Encode to a single JSON object with no embedded newline."""
        return json.dumps(self.to_dict(), separators=(",", ":"), ensure_ascii=False)

    def to_line(self) -> bytes:
        """Encode to the exact bytes that go on the wire, newline included."""
        return self.to_json().encode("utf-8") + b"\n"

    @classmethod
    def from_json(cls, text: str | bytes) -> AnyMessage:
        """Decode one JSON object. See :func:`decode`."""
        return decode(text)


@dataclass(frozen=True)
class Command(BaseMessage):
    """A command sent by the PC to the robot."""

    KIND: ClassVar[MessageKind] = MessageKind.COMMAND


@dataclass(frozen=True)
class Event(BaseMessage):
    """An event sent by the robot to the PC."""

    KIND: ClassVar[MessageKind] = MessageKind.EVENT


@dataclass(frozen=True)
class UnknownMessage(BaseMessage):
    """A well-formed envelope this runner does not recognise.

    Kept verbatim so it can be logged, re-encoded and inspected afterwards.
    ``reason`` says why it was not recognised.
    """

    KIND: ClassVar[MessageKind] = MessageKind.UNKNOWN

    raw_kind: str = MessageKind.UNKNOWN.value
    reason: str = ""

    @property
    def kind(self) -> str:
        return self.raw_kind


#: Every concrete type :func:`decode` can return. Exhaustive, so callers can
#: match on it without a fallback branch.
AnyMessage = Command | Event | UnknownMessage


@dataclass(frozen=True)
class MessageFactory:
    """Builds outbound messages with a consistent sender, clock and id source.

    ``now`` has no default on purpose. Every ``sender_time`` in this codebase
    must be traceable to a clock somebody chose; there is no ambient default
    that could quietly put a message in the wrong time domain.
    """

    sender: str
    now: Callable[[], float]
    new_id: Callable[[], str] = field(default=lambda: uuid.uuid4().hex)

    def command(
        self,
        name: CommandName,
        payload: Mapping[str, Any] | None = None,
        *,
        in_reply_to: str | None = None,
    ) -> Command:
        """Build a command stamped with the current time."""
        return Command(
            id=self.new_id(),
            name=name.value,
            sender=self.sender,
            sender_time=self.now(),
            in_reply_to=in_reply_to,
            payload=payload or {},
        )

    def event(
        self,
        name: EventName,
        payload: Mapping[str, Any] | None = None,
        *,
        in_reply_to: str | None = None,
    ) -> Event:
        """Build an event stamped with the current time."""
        return Event(
            id=self.new_id(),
            name=name.value,
            sender=self.sender,
            sender_time=self.now(),
            in_reply_to=in_reply_to,
            payload=payload or {},
        )

    def reply_to(
        self,
        command: BaseMessage,
        name: EventName,
        payload: Mapping[str, Any] | None = None,
    ) -> Event:
        """Build the event that answers ``command``, wiring ``in_reply_to``."""
        return self.event(name, payload, in_reply_to=command.id)


def encode(message: BaseMessage) -> bytes:
    """Encode a message to its wire line. Convenience alias for ``to_line``."""
    return message.to_line()


def decode(text: str | bytes) -> AnyMessage:
    """Decode one wire line into a message.

    Raises :class:`MessageDecodeError` when the line is not a usable v1
    envelope. Returns :class:`UnknownMessage` — never raises — when the
    envelope is fine but its ``kind``, ``name`` or ``v`` is unrecognised.
    """
    raw = text.decode("utf-8", errors="replace") if isinstance(text, bytes) else text
    stripped = raw.strip()
    if not stripped:
        raise MessageDecodeError("empty line")

    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as error:
        raise MessageDecodeError(f"not valid JSON: {error}") from error

    if not isinstance(parsed, dict):
        raise MessageDecodeError(
            f"envelope must be a JSON object, got {type(parsed).__name__}"
        )

    version = _require(parsed, "v", int)
    identifier = _require(parsed, "id", str)
    kind = _require(parsed, "kind", str)
    name = _require(parsed, "name", str)
    sender = _require(parsed, "sender", str)
    sender_time = _require_time(parsed)

    in_reply_to = parsed.get("in_reply_to")
    if in_reply_to is not None and not isinstance(in_reply_to, str):
        raise MessageDecodeError(
            f"field 'in_reply_to' must be a string or null, got "
            f"{type(in_reply_to).__name__}"
        )

    payload = parsed.get("payload", {})
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise MessageDecodeError(
            f"field 'payload' must be a JSON object, got {type(payload).__name__}"
        )

    common: dict[str, Any] = {
        "id": identifier,
        "name": name,
        "sender": sender,
        "sender_time": sender_time,
        "in_reply_to": in_reply_to,
        "payload": payload,
        "v": version,
    }

    if version != PROTOCOL_VERSION:
        # Forward compatibility: we cannot assume a future envelope means what
        # a v1 envelope means, so we refuse to interpret it as a Command or an
        # Event — but we do not raise. The explicit HELLO/READY handshake check
        # in verify_protocol_version() is what fails a mismatched session
        # loudly, at a point where a clear message can be shown.
        reason = f"unsupported envelope version {version} (this runner speaks v1)"
        logger.warning("Unknown message from %r: %s", sender, reason)
        return UnknownMessage(raw_kind=kind, reason=reason, **common)

    if kind == MessageKind.COMMAND.value and name in _COMMAND_NAMES:
        return Command(**common)
    if kind == MessageKind.EVENT.value and name in _EVENT_NAMES:
        return Event(**common)

    if kind not in (MessageKind.COMMAND.value, MessageKind.EVENT.value):
        reason = f"unknown kind {kind!r}"
    else:
        reason = f"unknown {kind} name {name!r}"
    logger.warning("Unknown message from %r: %s", sender, reason)
    return UnknownMessage(raw_kind=kind, reason=reason, **common)


def verify_protocol_version(
    message: BaseMessage,
    *,
    expected: int = PROTOCOL_VERSION,
) -> int:
    """Check the ``protocol_version`` a peer announced, and return it.

    Called on the ``READY`` event that answers ``HELLO``. A mismatch raises
    immediately with a message a researcher can act on, rather than letting the
    session misbehave halfway through a trial.
    """
    announced = message.payload.get("protocol_version")
    if announced is None:
        raise ProtocolVersionError(
            f"{message.name} from {message.sender!r} carries no "
            f"'protocol_version'; cannot confirm the peer speaks v{expected}."
        )
    if not isinstance(announced, int) or isinstance(announced, bool):
        raise ProtocolVersionError(
            f"{message.name} from {message.sender!r} announced a non-integer "
            f"protocol_version {announced!r}."
        )
    if announced != expected:
        raise ProtocolVersionError(
            f"Protocol version mismatch: this runner speaks v{expected}, "
            f"{message.sender!r} speaks v{announced}. Refusing to start the "
            f"session — update whichever side is older."
        )
    return announced


_COMMAND_NAMES = frozenset(item.value for item in CommandName)
_EVENT_NAMES = frozenset(item.value for item in EventName)


def _require(parsed: dict[str, Any], key: str, expected: type) -> Any:
    if key not in parsed:
        raise MessageDecodeError(f"missing required envelope field {key!r}")
    value = parsed[key]
    if not isinstance(value, expected) or isinstance(value, bool) != (expected is bool):
        raise MessageDecodeError(
            f"field {key!r} must be {expected.__name__}, got {type(value).__name__}"
        )
    return value


def _require_time(parsed: dict[str, Any]) -> float:
    if "sender_time" not in parsed:
        raise MessageDecodeError("missing required envelope field 'sender_time'")
    value = parsed["sender_time"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MessageDecodeError(
            f"field 'sender_time' must be a number, got {type(value).__name__}"
        )
    return float(value)
