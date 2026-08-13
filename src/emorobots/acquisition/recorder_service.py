"""The recorder thread, and the gate that decides whether a session may start.

Two responsibilities, and the second one is the point of this phase.

**The thread.** Every blocking, hardware-facing call lives here: the ``update``
settle wait, the file-appearance and growth waits, the flush wait on stop, and
the periodic health check. :meth:`LabRecorderRecorder.request_start` and
:meth:`request_stop` only enqueue a job and return, so the FSM — which runs on a
5 ms drain timer and must never block — can ask for a recording without ever
waiting for one. Results come back as ``RECORDING_CONFIRMED`` /
``RECORDING_FAILED`` / ``RECORDING_STALLED`` / ``RECORDING_STOPPED`` on the same
event bus the transport reader thread and the key handler push to, and the FSM
consumes them like any other arrival.

**The gate.** ``update_streams`` followed by ``select_all`` records the streams
LabRecorder happened to resolve inside the settle window. If the *marker*
stream resolves a moment too late it is dropped in silence while the EEG stream
keeps growing — so the file exists, it grows, ``wait_until_recording`` passes,
and you get a clean EEG recording with no markers in it. That recording is
unrecoverable and nobody finds out until analysis.

:meth:`LabRecorderRecorder.verify` therefore runs the full sequence before a
session is allowed to begin:

1. create the marker outlet (the caller does, before constructing this);
2. confirm it is resolvable on the network, and resolve the EEG stream by name;
3. ``update``;
4. ``select all``;
5. take a **throwaway probe recording** — ``start``, confirm LabRecorder
   subscribed to the marker outlet and that a file with both streams grew,
   ``stop``, wait for the flush, delete it.

Step 5 has to record something, because selecting a stream in LabRecorder opens
no inlet: ``select all`` sets a checkbox, and ``lsl::stream_inlet`` is
constructed in ``record_from_streaminfo``, which runs on ``start``. A consumer
cannot exist before then, so asking for one earlier asks for the impossible —
measured against LabRecorder 1.17.7, where the outlet gained its consumer 1.0 s
after ``start`` and none at all before it. The probe is strictly better
evidence anyway: it also proves the output root is writable and that both
streams reach the file.

A failure at 2 or 5 **refuses the session**. It does not warn and continue.
That trade is deliberate and it is not close: a refused session costs the
minutes it takes to fix the stream, and a marker-less recording costs the
session, the subject's time, and the trip.

The same consumer check runs again at the real ``start`` in
:meth:`_start_recording`, because that is a different ``start`` and the answer
can have changed since the gate ran.

The gate cannot be skipped by accident either: :meth:`request_start` before a
passing :meth:`verify` posts ``RECORDING_FAILED`` and starts nothing.

Dependency constraints: standard library, ``pylsl`` via this package, and
``emorobots.core``. Imports nothing from ``emorobots.experiment`` — the FSM's
recording vocabulary is mirrored in :class:`RecordingSignal`, and a test asserts
the two agree. Nothing in this module may be called from the FSM thread except
:meth:`request_start`, :meth:`request_stop` and :meth:`is_recording`.
"""

from __future__ import annotations

import logging
import queue
import shutil
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any

from emorobots.acquisition.config import AcquisitionConfig
from emorobots.acquisition.labrecorder import (
    LabRecorderError,
    RcsClient,
    validate_rcs_path,
)
from emorobots.acquisition.lsl_discovery import (
    DiscoveryError,
    Resolver,
    StreamDescription,
    missing_streams,
    pylsl_resolver,
    resolve_by_name,
)
from emorobots.acquisition.marker_outlet import LslMarkerOutlet, MarkerStreamSpec
from emorobots.core.event_bus import EventBus

__all__ = [
    "Acquisition",
    "LabRecorderRecorder",
    "RecordingRefused",
    "RecordingSignal",
    "VerificationReport",
    "build_live_acquisition",
]

logger = logging.getLogger(__name__)

#: Source label on every arrival this module publishes.
RECORDER_SOURCE = "recorder"


class RecordingSignal(StrEnum):
    """The recorder's half of the FSM's signal vocabulary.

    Mirrored rather than imported: ``acquisition/`` must not depend on
    ``experiment/``, or the recorder would know about this study. The names
    must nevertheless match exactly, so ``tests/test_architecture.py`` asserts
    that every member here exists in ``experiment.protocol_def.Signal``.
    """

    RECORDING_CONFIRMED = "RECORDING_CONFIRMED"
    RECORDING_FAILED = "RECORDING_FAILED"
    RECORDING_STALLED = "RECORDING_STALLED"
    RECORDING_STOPPED = "RECORDING_STOPPED"


class RecordingRefused(RuntimeError):
    """Verification failed, so the session must not start.

    Raised only by :meth:`LabRecorderRecorder.verify_or_raise`, at startup, on
    the caller's thread. Nothing during a session raises this: once a session
    is running there is no failure this layer may act on unilaterally, because
    stopping a recording is the one thing that cannot be undone.
    """


@dataclass(frozen=True)
class VerificationReport:
    """What the gate found. Written into ``session_metadata.json`` verbatim.

    ``ok`` is the whole decision. ``problems`` is what to print to the
    researcher, in the order the checks ran, so the first line is the first
    thing to fix.
    """

    ok: bool
    problems: tuple[str, ...] = ()
    checks: tuple[tuple[str, bool], ...] = ()
    streams: tuple[StreamDescription, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "problems": list(self.problems),
            "checks": [
                {"step": step, "passed": passed} for step, passed in self.checks
            ],
            "streams": [stream.to_dict() for stream in self.streams],
        }

    def describe(self) -> str:
        if self.ok:
            return "marker-stream verification passed"
        lines = ["marker-stream verification FAILED:"]
        lines.extend(f"  - {problem}" for problem in self.problems)
        return "\n".join(lines)


@dataclass(frozen=True)
class _Job:
    """One unit of blocking work for the recorder thread."""

    kind: str
    session_id: str = ""
    at: float = 0.0


class LabRecorderRecorder:
    """A ``RecorderPort`` backed by LabRecorder, with its own worker thread.

    Implements :class:`emorobots.experiment.actions.RecorderPort` structurally:
    ``request_start`` and ``request_stop`` return immediately and confirm
    nothing. ``start`` and ``stop`` are aliases for callers that are not the
    FSM.
    """

    def __init__(
        self,
        *,
        bus: EventBus,
        now: Callable[[], float],
        config: AcquisitionConfig,
        session_dir: Path,
        marker_outlet: LslMarkerOutlet,
        rcs: RcsClient | None = None,
        resolve: Resolver = pylsl_resolver,
    ) -> None:
        self._bus = bus
        self._now = now
        self._config = config
        self._session_dir = Path(session_dir)
        self._outlet = marker_outlet
        self._resolve = resolve

        self._shutdown = threading.Event()
        self._rcs = (
            rcs
            if rcs is not None
            else RcsClient(
                config.rcs_host,
                config.rcs_port,
                timeout=config.rcs_connect_timeout_s,
                # The client's waits are interrupted by our teardown rather
                # than outliving it.
                wait=self._shutdown.wait,
            )
        )

        self._jobs: queue.Queue[_Job] = queue.Queue()
        self._verified = False
        self._report = VerificationReport(ok=False, problems=("not verified yet",))
        self._recording = False
        self._stop_requested = False
        self._path: Path | None = None
        self._last_size = -1
        self._stalled = False
        self._thread = threading.Thread(
            target=self._run, name="recorder-worker", daemon=True
        )
        self._thread.start()

    # -- the gate ------------------------------------------------------------

    def verify(self) -> VerificationReport:
        """Run the five-step sequence. Blocking; call before the session starts.

        Never call this from the FSM thread: it waits for network resolution,
        for LabRecorder's settle window, and for a consumer to attach, which
        together take seconds.
        """
        problems: list[str] = []
        checks: list[tuple[str, bool]] = []
        streams: list[StreamDescription] = []
        marker_name = self._config.marker_stream.name

        # 1. The outlet exists. It was created by the caller before this object,
        #    which is the only order that works: LabRecorder cannot select a
        #    stream that did not exist when it resolved.
        outlet_live = not self._outlet.is_closed
        checks.append(("marker outlet created", outlet_live))
        if not outlet_live:
            problems.append(
                f"The marker outlet {marker_name!r} is closed. It must be open "
                f"for the whole session, and created before LabRecorder updates."
            )
            return self._finish_verification(problems, checks, streams)
        streams.append(self._outlet.describe())

        # 2. It is visible on the network, and the EEG stream is there by name.
        resolvable = self._outlet.is_resolvable(self._config.resolve_timeout_s)
        checks.append(("marker stream resolvable", resolvable))
        if not resolvable:
            problems.append(
                f"The marker stream {marker_name!r} did not resolve on the "
                f"network within {self._config.resolve_timeout_s:g}s. "
                f"LabRecorder resolves the same way, so it would not have found "
                f"it either, and the recording would have contained EEG and no "
                f"markers."
            )

        eeg_found = False
        try:
            info = resolve_by_name(
                self._config.eeg_stream_name,
                timeout=self._config.resolve_timeout_s,
                resolve=self._resolve,
            )
        except DiscoveryError as error:
            problems.append(str(error))
        else:
            eeg_found = True
            streams.append(StreamDescription.from_info(info))
        checks.append(("EEG stream resolved by name", eeg_found))

        # 3 and 4. Let LabRecorder resolve, then select what it found. Attempted
        #    even when step 2 failed, because the consumer check below is the
        #    evidence worth having and it needs these to have run.
        selected = False
        try:
            self._rcs.connect()
            self._rcs.update_streams(self._config.settle_time_s)
            self._rcs.select_all()
            selected = True
        except LabRecorderError as error:
            problems.append(str(error))
        checks.append(("update + select all", selected))

        # 5. The one that matters: LabRecorder actually attached to the marker
        #    outlet. Everything above can pass while this fails, and that is
        #    exactly the silent loss this phase exists to close.
        #
        #    It takes a throwaway recording to establish, because selecting a
        #    stream in LabRecorder opens no inlet: `select all` sets a checkbox,
        #    and `lsl::stream_inlet` is constructed in `record_from_streaminfo`,
        #    which runs on `start`. Asking for a consumer before `start` asks
        #    for something that cannot exist yet. See docs/decisions.md.
        attached = False
        if selected:
            attached, probe_problems = self._probe_recording()
            problems.extend(probe_problems)
        checks.append(("LabRecorder records the marker stream (probe)", attached))

        return self._finish_verification(problems, checks, streams)

    def _probe_recording(self) -> tuple[bool, list[str]]:
        """Record for a moment into a throwaway file, and prove what happened.

        This is the only way to know, before a session, that the marker stream
        will be in the recording — and it proves more than the check it
        replaces. A passing probe means LabRecorder subscribed to the marker
        outlet, the output root is writable, and a file with both streams
        actually grew. All of that is otherwise discovered with a subject in
        the cap.

        The probe is always stopped and flushed, including when the consumer
        check fails, and its file is deleted afterwards. It never lands in the
        session directory: a stray XDF beside a real one is a recording nobody
        can identify later.
        """
        problems: list[str] = []
        marker_name = self._config.marker_stream.name
        probe_dir = self._session_dir / self._config.probe_dir_name
        attached = False
        try:
            probe_dir.mkdir(parents=True, exist_ok=True)
            validate_rcs_path(probe_dir, what="probe directory")
            path = self._rcs.set_filename(
                root=probe_dir, template=self._config.probe_recording_name
            )
            self._rcs.start()
            try:
                attached = self._outlet.wait_for_consumer(
                    self._config.consumer_timeout_s
                )
                if not attached:
                    problems.append(
                        f"LabRecorder started recording but never subscribed to "
                        f"the marker stream {marker_name!r} within "
                        f"{self._config.consumer_timeout_s:g}s. It resolved its "
                        f"stream list without this stream in it, so the session "
                        f"would have recorded EEG alone. Refusing to start."
                    )
                else:
                    self._rcs.wait_until_recording(
                        path,
                        expected_streams=self._config.expected_stream_names,
                        verify_streams=self._missing_streams,
                        appear_timeout_s=self._config.file_appear_timeout_s,
                        growth_timeout_s=self._config.growth_timeout_s,
                        min_growth_bytes=self._config.min_growth_bytes,
                    )
            finally:
                # Whatever the probe found, LabRecorder must not be left
                # recording. A gate that could leave one running would be worse
                # than no gate: the session's own start would then write into a
                # file nobody expected.
                self._rcs.stop()
                if path is not None:
                    self._rcs.wait_until_flushed(
                        path,
                        timeout_s=self._config.flush_timeout_s,
                        quiet_s=self._config.flush_quiet_s,
                    )
        except LabRecorderError as error:
            attached = False
            problems.append(f"The probe recording failed: {error}")
        finally:
            _discard(probe_dir)
        return attached, problems

    def verify_or_raise(self) -> VerificationReport:
        """:meth:`verify`, but a failure raises :class:`RecordingRefused`."""
        report = self.verify()
        if not report.ok:
            raise RecordingRefused(report.describe())
        return report

    @property
    def report(self) -> VerificationReport:
        """The last verification result. ``ok`` is false until one has passed."""
        return self._report

    @property
    def is_verified(self) -> bool:
        return self._verified

    # -- RecorderPort --------------------------------------------------------

    def request_start(self, session_id: str, *, at: float) -> None:
        """Ask for recording to start. Returns immediately; confirms nothing."""
        if not self._verified:
            # Refusing here rather than starting means a caller that skipped
            # the gate gets a session that never leaves STARTING_RECORDING,
            # instead of a recording nobody checked.
            logger.error(
                "request_start(%r) before a passing verification; refusing.",
                session_id,
            )
            self._publish(
                RecordingSignal.RECORDING_FAILED,
                {
                    "session_id": session_id,
                    "reason": "verification did not pass",
                    "problems": list(self._report.problems),
                },
            )
            return
        self._stop_requested = False
        self._jobs.put(_Job("start", session_id=session_id, at=at))

    def request_stop(self, *, at: float) -> None:
        """Ask for recording to stop and flush. Returns immediately.

        Always leads to ``RECORDING_STOPPED``, including when nothing was ever
        recording. ``ABORTING`` leaves for ``DONE`` on that signal, so a stop
        that could fail to emit it would be an abort that hangs — in exactly
        the situation the abort exists for.
        """
        self._stop_requested = True
        self._jobs.put(_Job("stop", at=at))

    #: Plain aliases. The FSM uses the ``request_*`` names through the port.
    start = request_start
    stop = request_stop

    def is_recording(self) -> bool:
        """Whether the worker last saw a confirmed, growing recording."""
        return self._recording

    @property
    def recording_path(self) -> Path | None:
        return self._path

    # -- lifecycle -----------------------------------------------------------

    def close(self) -> None:
        """Stop, flush, then shut the thread down. Safe on the exception path.

        Teardown always goes through ``stop`` and a confirmed flush. Nothing
        here terminates a LabRecorder process: a recorder killed before it has
        written its footer produces an XDF that some readers reject outright.
        """
        if self._recording or not self._stop_requested:
            try:
                self._stop_recording(reason="teardown")
            except Exception:
                logger.exception("Recorder teardown failed; the file may be short")
        self._shutdown.set()
        self._jobs.put(_Job("shutdown"))
        self._thread.join(timeout=self._config.flush_timeout_s + 5.0)
        if self._thread.is_alive():
            logger.error("Recorder thread did not exit; leaving it to the process")
        self._rcs.close()

    def __enter__(self) -> LabRecorderRecorder:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def describe(self) -> dict[str, Any]:
        """Acquisition facts for ``session_metadata.json``."""
        return {
            "recorder": type(self).__name__,
            "labrecorder": {
                "host": self._config.rcs_host,
                "port": self._config.rcs_port,
            },
            "recording_path": None if self._path is None else str(self._path),
            "expected_streams": list(self._config.expected_stream_names),
            "verification": self._report.to_dict(),
        }

    # -- the worker thread ---------------------------------------------------

    def _run(self) -> None:
        """Drain jobs, and check the recording's health between them.

        ``queue.get(timeout=...)`` is both the idle wait and the health-check
        tick, so the thread never sleeps through a stop request.
        """
        while not self._shutdown.is_set():
            try:
                job = self._jobs.get(timeout=self._config.health_check_interval_s)
            except queue.Empty:
                self._check_health()
                continue
            if job.kind == "shutdown":
                return
            try:
                if job.kind == "start":
                    self._start_recording(job.session_id)
                elif job.kind == "stop":
                    self._stop_recording(reason="requested")
            except Exception:
                # A worker that dies takes every future confirmation with it,
                # including the RECORDING_STOPPED an abort is waiting for.
                logger.exception("Recorder job %r failed", job.kind)
                self._publish(
                    RecordingSignal.RECORDING_FAILED,
                    {"reason": f"unexpected error in {job.kind}"},
                )

    def _start_recording(self, session_id: str) -> None:
        directory = self._session_dir
        try:
            # The runner creates this before we are constructed. Creating it
            # again is a cheap guard, not the mechanism: LabRecorder's own
            # handling of missing nested directories is unverified here.
            directory.mkdir(parents=True, exist_ok=True)
            validate_rcs_path(directory, what="session directory")

            path = self._rcs.set_filename(
                root=directory, template=self._config.recording_name
            )
            self._rcs.start()

            # The gate proved this once, minutes ago, with a probe recording.
            # It is checked again here because it is a different `start`, and
            # the answer can have changed: LabRecorder may have been restarted,
            # the stream list re-resolved without the marker outlet in it, or
            # the network changed underneath. This is the check that stands
            # between a session and an XDF with clean EEG and no markers, and
            # it costs a second when it passes.
            if not self._outlet.wait_for_consumer(self._config.consumer_timeout_s):
                raise LabRecorderError(
                    f"LabRecorder is recording but nothing subscribed to the "
                    f"marker stream {self._config.marker_stream.name!r} within "
                    f"{self._config.consumer_timeout_s:g}s of 'start'. This "
                    f"recording would contain EEG and no markers."
                )

            confirmed = self._rcs.wait_until_recording(
                path,
                expected_streams=self._config.expected_stream_names,
                verify_streams=self._missing_streams,
                appear_timeout_s=self._config.file_appear_timeout_s,
                growth_timeout_s=self._config.growth_timeout_s,
                min_growth_bytes=self._config.min_growth_bytes,
            )
        except LabRecorderError as error:
            logger.error("Recording did not start: %s", error)
            # Leave LabRecorder idle rather than half-running: whatever it was
            # writing has been refused, and a file nobody confirmed is worse
            # than no file, because it looks like a session.
            self._quietly_stop()
            self._publish(
                RecordingSignal.RECORDING_FAILED,
                {"session_id": session_id, "reason": str(error)},
            )
            return

        self._path = confirmed
        self._last_size = _size_of(confirmed)
        self._stalled = False
        self._recording = True
        self._publish(
            RecordingSignal.RECORDING_CONFIRMED,
            {
                "session_id": session_id,
                "path": str(confirmed),
                "streams": list(self._config.expected_stream_names),
                "marker_consumers": True,
            },
        )

    def _stop_recording(self, *, reason: str) -> None:
        """Stop, wait for the flush, and always report having stopped."""
        flushed = False
        path = self._path
        try:
            self._rcs.stop()
            if path is not None:
                flushed = self._rcs.wait_until_flushed(
                    path,
                    timeout_s=self._config.flush_timeout_s,
                    quiet_s=self._config.flush_quiet_s,
                )
        except LabRecorderError as error:
            # Reported, never raised. The session is ending either way, and an
            # abort that depended on LabRecorder answering would be broken in
            # the case it exists for.
            logger.error("Stopping the recording failed: %s", error)
        finally:
            self._recording = False
            self._publish(
                RecordingSignal.RECORDING_STOPPED,
                {
                    "reason": reason,
                    "path": None if path is None else str(path),
                    "flushed": flushed,
                    "bytes": None if path is None else _size_of(path),
                },
            )

    def _quietly_stop(self) -> None:
        try:
            self._rcs.stop()
        except LabRecorderError:
            logger.debug(
                "Could not stop LabRecorder after a failed start", exc_info=True
            )

    def _check_health(self) -> None:
        """Notice a recording that has stopped growing. Reports; never acts.

        ``RECORDING_STALLED`` is an internal row in the transition table: it is
        logged, marked and shown, and the state does not change. With only
        advance and abort available there is no recovery to offer, and stopping
        a recording on the strength of a file-size poll would throw away the
        part of the session that was still fine.
        """
        if not self._recording or self._path is None:
            return
        size = _size_of(self._path)
        grew = size > self._last_size
        self._last_size = max(size, self._last_size)
        if grew:
            self._stalled = False
            return
        if self._stalled:
            logger.warning("%s is still not growing", self._path)
            return
        self._stalled = True
        logger.error(
            "%s has not grown in %gs; the recording may have stopped writing",
            self._path,
            self._config.health_check_interval_s,
        )
        self._publish(
            RecordingSignal.RECORDING_STALLED,
            {
                "path": str(self._path),
                "bytes": size,
                "interval_s": self._config.health_check_interval_s,
            },
        )

    # -- helpers -------------------------------------------------------------

    def _missing_streams(self, names: Sequence[str]) -> list[str]:
        return missing_streams(
            names, timeout=self._config.resolve_timeout_s, resolve=self._resolve
        )

    def _finish_verification(
        self,
        problems: list[str],
        checks: list[tuple[str, bool]],
        streams: list[StreamDescription],
    ) -> VerificationReport:
        report = VerificationReport(
            ok=not problems,
            problems=tuple(problems),
            checks=tuple(checks),
            streams=tuple(streams),
        )
        self._report = report
        self._verified = report.ok
        if report.ok:
            logger.info("Marker-stream verification passed: %s", list(checks))
        else:
            logger.error(report.describe())
        return report

    def _publish(self, signal: RecordingSignal, payload: Mapping[str, Any]) -> None:
        """Post a signal onto the bus, stamped in this thread, now.

        The recorder is the origin of these events, so reading the clock here
        is correct — this is not passing on somebody else's timestamp, it is
        taking one at the moment the thing happened, in the thread that
        observed it.
        """
        self._bus.publish_signal(
            signal.value,
            at=self._now(),
            source=RECORDER_SOURCE,
            payload=dict(payload),
        )


#: The hardware-free implementation of the same port — ``NullRecorder`` — is
#: **not** here. It lives in ``experiment/runner.py``, for two reasons that
#: point the same way. Structurally, ``experiment/`` may not import
#: ``acquisition/`` (requirement 3, enforced by ``tests/test_architecture.py``),
#: so a headless session's default recorder cannot come from this module
#: without inverting the dependency or duplicating the class. By precedent,
#: ``core/event_log.py`` keeps ``NullMarkerSink`` beside the ``MarkerSink`` it
#: satisfies, and ``RecorderPort`` lives in ``experiment/actions.py``. The two
#: implementations still answer to one interface, which is what makes the FSM
#: edge identical on both paths.


@dataclass(frozen=True)
class Acquisition:
    """The live acquisition layer, as a composition root hands it to a runner.

    One object so the wiring cannot be assembled half-way: the marker sink and
    the recorder are the same session's, the gate is the one that guards this
    recorder, and closing closes both in the right order.
    """

    recorder: LabRecorderRecorder
    outlet: LslMarkerOutlet
    config: AcquisitionConfig = field(default_factory=AcquisitionConfig)

    @property
    def marker_sink(self) -> LslMarkerOutlet:
        """The sink to inject into the event recorder."""
        return self.outlet

    def verify(self) -> VerificationReport:
        return self.recorder.verify()

    def describe(self) -> dict[str, Any]:
        return self.recorder.describe()

    def close(self) -> None:
        """Recorder first, then the outlet.

        The outlet must outlive the recording: destroying it while LabRecorder
        is still attached ends the marker stream early, and the last markers of
        a session are the ones that say how it ended.
        """
        try:
            self.recorder.close()
        finally:
            self.outlet.close()


def build_live_acquisition(
    *,
    bus: EventBus,
    now: Callable[[], float],
    session_dir: Path,
    config: AcquisitionConfig | None = None,
    marker_spec: MarkerStreamSpec | None = None,
) -> Acquisition:
    """Create the outlet first, then the recorder around it.

    The order is not arbitrary: LabRecorder can only record a stream that
    already existed when it resolved, so the outlet must be live before
    anything asks LabRecorder to update.
    """
    resolved = config if config is not None else AcquisitionConfig()
    outlet = LslMarkerOutlet(
        marker_spec if marker_spec is not None else resolved.marker_stream
    )
    recorder = LabRecorderRecorder(
        bus=bus,
        now=now,
        config=resolved,
        session_dir=session_dir,
        marker_outlet=outlet,
    )
    return Acquisition(recorder=recorder, outlet=outlet, config=resolved)


def _size_of(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return -1


def _discard(directory: Path, *, attempts: int = 2, interval_s: float = 0.25) -> None:
    """Delete the probe directory if it can be, and keep it if it cannot.

    On Windows LabRecorder holds the recording open well past the flush — it
    was still holding it three seconds later on the first hardware run, and the
    file deleted cleanly once the process let go. So this tries twice and stops:
    waiting longer does not work, and it would add the wait to the start of
    every session.

    A kept probe is logged at INFO, not WARNING. It is expected on this
    platform, it is a few kilobytes in a directory named for what it is, and a
    warning that fires on every single session teaches people to ignore
    warnings.
    """
    idle = threading.Event()
    for attempt in range(attempts):
        try:
            shutil.rmtree(directory)
            return
        except FileNotFoundError:
            return
        except OSError as error:
            if attempt == attempts - 1:
                logger.info(
                    "Keeping the probe recording %s: %s. Expected on Windows, "
                    "where LabRecorder holds the file after stopping. It is "
                    "evidence the gate ran and is never mistaken for a session.",
                    directory,
                    error,
                )
            else:
                idle.wait(interval_s)
