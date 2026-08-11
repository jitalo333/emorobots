"""Compact JSON encoding of the LSL marker stream.

A marker is one short JSON object per sample, e.g.::

    {"e":"STIMULUS_STARTED","trial_index":2}

The ``e`` key carries the event name; every other key is a payload field.

Two rules make the XDF reconcilable with ``events.jsonl``:

* **The event name is written verbatim, never abbreviated.** A second, shorter
  vocabulary on the marker stream would mean ``inspect_session.py`` has to map
  between two name sets to reconcile the two records of the same session, and a
  mapping is a thing that can be wrong. One vocabulary cannot be.
* **Decoding returns fields, not a string to match on.** ``epoch_around_markers``
  filters with :meth:`MarkerCodec.matches` on decoded fields; a
  ``str.startswith`` test would match ``STIMULUS_STARTED`` against
  ``STIMULUS_STARTED_LATE`` and would break the moment a name gains a suffix.

Dependency constraints: **standard library only, and deliberately nothing
else**. This module is pure encode/decode. The live ``pylsl.StreamOutlet``
wrapper is an acquisition-layer concern and is injected into the runner — if it
lived here, ``core/`` would transitively require a working LSL install and the
"developable without hardware" requirement would break.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

__all__ = [
    "EVENT_KEY",
    "Marker",
    "MarkerCodec",
    "MarkerDecodeError",
    "MarkerEncodeError",
]

#: The JSON key holding the event name. Short because it appears in every
#: sample; the *value* is never shortened.
EVENT_KEY = "e"


class MarkerDecodeError(ValueError):
    """A marker string is not a usable marker object."""


class MarkerEncodeError(ValueError):
    """A marker cannot be represented on the wire."""


@dataclass(frozen=True)
class Marker:
    """One marker: an event name plus its payload fields."""

    name: str
    # default_factory, never a shared MappingProxyType constant: a mapping proxy
    # is unhashable and Python 3.11 rejects an unhashable default at
    # class-definition time. See core/messages.py for the same constraint.
    fields: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.fields, MappingProxyType):
            object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))

    def get(self, key: str, default: Any = None) -> Any:
        """Read one payload field."""
        return self.fields.get(key, default)


class MarkerCodec:
    """Stateless encoder/decoder for marker strings.

    An instance rather than module functions so the key naming the event can be
    changed in one place if a future analysis pipeline requires it, without any
    caller learning what the key is.
    """

    def __init__(self, event_key: str = EVENT_KEY) -> None:
        self.event_key = event_key

    def encode(self, marker: Marker) -> str:
        """Render a marker as one compact JSON object, with no newline."""
        if self.event_key in marker.fields:
            raise MarkerEncodeError(
                f"Marker {marker.name!r} has a payload field named "
                f"{self.event_key!r}, which is reserved for the event name."
            )
        body: dict[str, Any] = {self.event_key: marker.name}
        body.update(marker.fields)
        try:
            return json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        except (TypeError, ValueError) as error:
            raise MarkerEncodeError(
                f"Marker {marker.name!r} carries a payload that is not "
                f"JSON-serialisable: {error}"
            ) from error

    def decode(self, text: str) -> Marker:
        """Parse a marker string back into a name and its fields."""
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as error:
            raise MarkerDecodeError(f"Marker is not valid JSON: {error}") from error
        if not isinstance(parsed, dict):
            raise MarkerDecodeError(
                f"Marker must be a JSON object, got {type(parsed).__name__}"
            )
        name = parsed.pop(self.event_key, None)
        if not isinstance(name, str):
            raise MarkerDecodeError(
                f"Marker has no string {self.event_key!r} field naming the event"
            )
        return Marker(name=name, fields=parsed)

    def matches(
        self,
        marker: Marker,
        *,
        name: str | None = None,
        where: Mapping[str, Any] | None = None,
    ) -> bool:
        """Whether ``marker`` has this exact name and these exact field values.

        The filter ``epoch_around_markers`` uses. Names are compared for
        equality, never by prefix: a prefix test silently matches every future
        event name that happens to start with the same letters.
        """
        if name is not None and marker.name != name:
            return False
        if where:
            return all(marker.fields.get(key) == value for key, value in where.items())
        return True
