"""Finding the streams a session depends on, by name.

The prototype viewer took ``resolve_byprop("type", "EEG")[0]``. On a bench with
one amplifier that is right every time; on a bench with two, or with a
colleague's amplifier still publishing from the next room, it silently records
the wrong subject. There is no way to detect that afterwards from the XDF, so
the rule here is absolute: **a stream is identified by its name, and more than
one candidate is an error rather than a choice.**

Every function takes its resolver as an argument, defaulting to
:func:`pylsl_resolver`. That is what lets the whole gate in
:mod:`emorobots.acquisition.recorder_service` be tested — including the case
this phase exists for, a marker stream that never resolves — without an
amplifier, a network, or a race to lose.

Dependency constraints: standard library plus ``pylsl``. Imports nothing from
``emorobots``; this module knows about streams, not about experiments.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import pylsl

__all__ = [
    "DEFAULT_RESOLVE_TIMEOUT_S",
    "AmbiguousStreamError",
    "DiscoveryError",
    "Resolver",
    "StreamDescription",
    "StreamNotFoundError",
    "channel_labels",
    "describe_streams",
    "missing_streams",
    "open_inlet",
    "pylsl_resolver",
    "resolve_by_name",
    "resolve_by_type",
]

logger = logging.getLogger(__name__)

#: How long to wait for a stream to appear before deciding it is not there.
#: Short on purpose: this runs before a session starts, and a researcher who
#: forgot to switch the amplifier on should be told in seconds.
DEFAULT_RESOLVE_TIMEOUT_S = 5.0

#: ``(property, value, timeout) -> streams``. The seam that makes discovery
#: testable; :func:`pylsl_resolver` is the only implementation that touches the
#: network.
Resolver = Callable[[str, str, float], Sequence[Any]]


class DiscoveryError(RuntimeError):
    """A stream the session needs could not be identified."""


class StreamNotFoundError(DiscoveryError):
    """No stream on the network matched."""


class AmbiguousStreamError(DiscoveryError):
    """More than one stream matched, and the caller did not say which.

    Deliberately fatal. Picking the first is the failure this module exists to
    prevent: it produces a complete, plausible recording of the wrong source.
    """


@dataclass(frozen=True)
class StreamDescription:
    """The summary fields of one LSL stream, as ``session_metadata.json`` wants.

    Recorded so that a session states which streams it actually found, rather
    than which ones somebody meant to configure.
    """

    name: str
    type: str
    channel_count: int
    nominal_srate: float
    source_id: str
    hostname: str

    @classmethod
    def from_info(cls, info: Any) -> StreamDescription:
        return cls(
            name=str(info.name()),
            type=str(info.type()),
            channel_count=int(info.channel_count()),
            nominal_srate=float(info.nominal_srate()),
            source_id=str(info.source_id()),
            hostname=str(info.hostname()),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "channel_count": self.channel_count,
            "nominal_srate": self.nominal_srate,
            "source_id": self.source_id,
            "hostname": self.hostname,
        }


def pylsl_resolver(prop: str, value: str, timeout: float) -> Sequence[Any]:
    """Resolve on the network with ``pylsl``. The only function here that does."""
    found: Sequence[Any] = pylsl.resolve_byprop(prop, value, timeout=timeout)
    return found


def resolve_by_name(
    name: str,
    *,
    timeout: float = DEFAULT_RESOLVE_TIMEOUT_S,
    resolve: Resolver = pylsl_resolver,
) -> Any:
    """Return the one stream called ``name``, or raise.

    Two streams sharing a name cannot be told apart by anything the config can
    express, so that is an error too — and one worth seeing before a session
    rather than during analysis.
    """
    matches = [info for info in resolve("name", name, timeout) if info.name() == name]
    if not matches:
        raise StreamNotFoundError(
            f"No LSL stream named {name!r} appeared within {timeout:g}s. Check "
            f"that the device is publishing, and that the name matches it "
            f"exactly — the amplifier's name belongs in the untracked "
            f"config/acquisition.local.yaml (copy the .example beside it), not "
            f"in the versioned config/acquisition.yaml, which ships a "
            f"placeholder. 'python scripts/list_lsl_streams.py' prints the "
            f"names currently on the network."
        )
    if len(matches) > 1:
        sources = sorted(str(info.source_id()) for info in matches)
        raise AmbiguousStreamError(
            f"{len(matches)} LSL streams are called {name!r} (source ids "
            f"{sources}). A name must identify one stream; stop the duplicate "
            f"publisher or give them distinct names."
        )
    logger.info("Resolved LSL stream %r (%s)", name, matches[0].type())
    return matches[0]


def resolve_by_type(
    stream_type: str,
    *,
    name: str | None = None,
    timeout: float = DEFAULT_RESOLVE_TIMEOUT_S,
    resolve: Resolver = pylsl_resolver,
) -> Any:
    """Return the one stream of ``stream_type``, or raise.

    ``name`` disambiguates. Without it, more than one candidate raises rather
    than taking ``[0]`` — the prototype's ``by_type["EEG"][0]`` is exactly the
    behaviour this refuses to reproduce.
    """
    candidates = list(resolve("type", stream_type, timeout))
    if name is not None:
        candidates = [info for info in candidates if info.name() == name]

    if not candidates:
        detail = "" if name is None else f" named {name!r}"
        raise StreamNotFoundError(
            f"No LSL stream of type {stream_type!r}{detail} appeared within "
            f"{timeout:g}s."
        )
    if len(candidates) > 1:
        names = sorted(str(info.name()) for info in candidates)
        raise AmbiguousStreamError(
            f"{len(candidates)} streams of type {stream_type!r} are on the "
            f"network ({names}). Name the one this session should use; taking "
            f"the first would record a plausible file from the wrong source."
        )
    return candidates[0]


def missing_streams(
    names: Sequence[str],
    *,
    timeout: float = DEFAULT_RESOLVE_TIMEOUT_S,
    resolve: Resolver = pylsl_resolver,
) -> list[str]:
    """Which of ``names`` is not currently on the network, in the order given.

    Used to assert on *expected streams by name* while confirming a recording,
    so "the file is growing" can never stand in for "the streams we need are
    the ones being written".
    """
    absent: list[str] = []
    for name in names:
        try:
            resolve_by_name(name, timeout=timeout, resolve=resolve)
        except StreamNotFoundError:
            absent.append(name)
        except AmbiguousStreamError:
            # Present, but not identifiable. Not "missing"; the caller that
            # resolves it properly will raise with a better message.
            logger.warning("Stream %r is ambiguous while checking presence", name)
    return absent


def describe_streams(wait_time: float = 2.0) -> list[StreamDescription]:
    """Everything visible on the network, for diagnostics and for metadata."""
    return [
        StreamDescription.from_info(info) for info in pylsl.resolve_streams(wait_time)
    ]


def channel_labels(info: Any) -> tuple[str, ...]:
    """Channel labels from a stream's metadata, falling back to indices.

    Requires the *full* info from an open inlet: the summary info returned by
    resolution carries no channel description. Labels are cosmetic, so a stream
    that publishes none still yields one label per channel rather than an
    error.
    """
    count = int(info.channel_count())
    labels = [f"ch_{index}" for index in range(count)]
    try:
        channels = info.desc().child("channels").child("channel")
        for index in range(count):
            if channels.empty():
                break
            label = channels.child_value("label")
            if label:
                labels[index] = str(label)
            channels = channels.next_sibling()
    except Exception:  # metadata is optional and its shape is publisher-defined
        logger.debug("Stream %r has no usable channel metadata", info.name())
    return tuple(labels)


def open_inlet(info: Any, *, max_buflen: int = 8) -> Any:
    """Open an inlet on an already-resolved stream.

    P4's viewer uses this; nothing in P3a consumes EEG samples. The recorder
    never opens an EEG inlet — LabRecorder is the consumer that matters, and a
    second one would only add load.
    """
    return pylsl.StreamInlet(info, max_buflen=max_buflen)
