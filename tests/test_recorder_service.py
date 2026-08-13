"""The marker-stream verification gate, and the recorder thread behind it.

The test that matters here is the one this phase exists for: **the marker
stream fails to resolve inside LabRecorder's settle window while the EEG stream
is already there, and the session is refused rather than started.** That is the
failure that produces an XDF with clean EEG and no markers — unrecoverable, and
invisible until analysis, which is why the gate refuses instead of warning.

Everything blocking is injected, so none of this waits on a network, a
LabRecorder, or a timer. The RCS end is a real TCP server, though: it is the
one part where "we sent the right bytes" is worth asserting for real.
"""

from __future__ import annotations

import socket
import threading
from pathlib import Path

import pytest

from emorobots.acquisition.config import AcquisitionConfig
from emorobots.acquisition.labrecorder import RcsClient
from emorobots.acquisition.marker_outlet import LslMarkerOutlet, MarkerStreamSpec
from emorobots.acquisition.recorder_service import (
    LabRecorderRecorder,
    RecordingRefused,
    RecordingSignal,
    VerificationReport,
)
from emorobots.core.event_bus import EventBus
from helpers import wait_until

MARKER_NAME = "EmorobotsMarkers"
EEG_NAME = "TEST_EEG"


# -- doubles -----------------------------------------------------------------


class FakeInfo:
    """The handful of StreamInfo accessors discovery and metadata use."""

    def __init__(self, name: str, stream_type: str = "EEG", channels: int = 8) -> None:
        self._name = name
        self._type = stream_type
        self._channels = channels

    def name(self) -> str:
        return self._name

    def type(self) -> str:
        return self._type

    def channel_count(self) -> int:
        return self._channels

    def nominal_srate(self) -> float:
        return 250.0

    def source_id(self) -> str:
        return f"{self._name}_src"

    def hostname(self) -> str:
        return "test-host"


class FakeOutlet:
    """A ``pylsl.StreamOutlet`` stand-in that subscribes only while recording.

    This models the behaviour that broke the first gate, measured against
    LabRecorder 1.17.7: selecting a stream opens no inlet, so an outlet gains a
    consumer on ``start`` and not before. A double that reported a consumer
    whenever asked would let the original, unsatisfiable sequence pass its own
    tests — which is exactly what happened.
    """

    def __init__(self, *, subscribes: bool = True) -> None:
        self.subscribes = subscribes
        self.recording = False
        self.pushed: list[tuple[str, float]] = []

    def push_sample(self, sample: list[str], timestamp: float) -> None:
        self.pushed.append((sample[0], timestamp))

    def wait_for_consumers(self, timeout: float) -> bool:
        return self.have_consumers()

    def have_consumers(self) -> bool:
        return self.subscribes and self.recording


class FakeRcs:
    """Records the RCS conversation and lets a test choose what the file does.

    Holds the outlet so ``start`` and ``stop`` move its consumer state, the way
    LabRecorder's own inlets do.
    """

    def __init__(
        self, *, writes: bool = True, outlet: FakeOutlet | None = None
    ) -> None:
        self.sent: list[str] = []
        self.writes = writes
        self.outlet = outlet
        self.path: Path | None = None
        self.flushed = False

    def connect(self) -> FakeRcs:
        self.sent.append("connect")
        return self

    def close(self) -> None:
        self.sent.append("close")

    def update_streams(self, settle_time: float) -> None:
        self.sent.append("update")

    def select_all(self) -> None:
        self.sent.append("select all")

    def set_filename(self, *, root: Path, template: str) -> Path:
        self.sent.append(f"filename {root}/{template}")
        self.path = Path(root) / template
        return self.path

    def start(self) -> None:
        self.sent.append("start")
        if self.outlet is not None:
            self.outlet.recording = True
        if self.writes and self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_bytes(b"XDF:" + b"x" * 64)

    def stop(self) -> None:
        self.sent.append("stop")
        if self.outlet is not None:
            self.outlet.recording = False

    def wait_until_recording(self, path, *, expected_streams, verify_streams, **_):
        missing = list(verify_streams(list(expected_streams)))
        if missing:
            from emorobots.acquisition.labrecorder import LabRecorderError

            raise LabRecorderError(f"missing streams: {missing}")
        target = Path(path)
        if not target.exists():
            from emorobots.acquisition.labrecorder import LabRecorderError

            raise LabRecorderError(f"{target} never appeared")
        return target

    def wait_until_flushed(self, path, **_) -> bool:
        self.flushed = True
        return True


def resolver_for(*names: str):
    """A resolver that only knows about ``names``."""

    def resolve(prop: str, value: str, timeout: float):
        if prop == "name" and value in names:
            return [FakeInfo(value)]
        if prop == "type":
            return [FakeInfo(name) for name in names]
        return []

    return resolve


def build_recorder(
    tmp_path: Path,
    *,
    resolvable: tuple[str, ...] = (EEG_NAME, MARKER_NAME),
    subscribes: bool = True,
    bus: EventBus | None = None,
) -> tuple[LabRecorderRecorder, EventBus, FakeRcs]:
    resolve = resolver_for(*resolvable)
    fake_outlet = FakeOutlet(subscribes=subscribes)
    outlet = LslMarkerOutlet(
        MarkerStreamSpec(name=MARKER_NAME),
        outlet=fake_outlet,
        resolve=resolve,
    )
    event_bus = bus if bus is not None else EventBus()
    fake_rcs = FakeRcs(outlet=fake_outlet)
    ticks = iter(range(1, 100000))
    recorder = LabRecorderRecorder(
        bus=event_bus,
        now=lambda: 1000.0 + next(ticks) * 0.001,
        config=AcquisitionConfig(
            eeg_stream_name=EEG_NAME,
            marker_stream=MarkerStreamSpec(name=MARKER_NAME),
            resolve_timeout_s=0.01,
            settle_time_s=0.01,
            consumer_timeout_s=0.01,
            file_appear_timeout_s=0.2,
            growth_timeout_s=0.2,
            flush_timeout_s=0.2,
            flush_quiet_s=0.01,
            health_check_interval_s=0.05,
        ),
        session_dir=tmp_path,
        marker_outlet=outlet,
        rcs=fake_rcs,  # type: ignore[arg-type]
        resolve=resolve,
    )
    return recorder, event_bus, fake_rcs


def drain_names(bus: EventBus) -> list[str]:
    return [arrival.name for arrival in bus.drain()]


# -- the gate ----------------------------------------------------------------


def test_gate_passes_when_the_probe_recording_captures_the_marker_stream(tmp_path):
    recorder, _, rcs = build_recorder(tmp_path)
    try:
        report = recorder.verify()
    finally:
        recorder.close()

    assert report.ok, report.describe()
    assert recorder.is_verified
    assert [step for step, passed in report.checks if not passed] == []
    # The sequence, in the only order that works: the outlet already exists,
    # then update, then select all, then a recording — because nothing can
    # subscribe to the outlet until LabRecorder is actually recording.
    assert rcs.sent[:3] == ["connect", "update", "select all"]
    assert "start" in rcs.sent
    assert rcs.sent.index("start") < rcs.sent.index("stop")


def test_the_probe_recording_is_stopped_flushed_and_deleted(tmp_path):
    """The gate may never leave LabRecorder recording, or leave a file behind.

    A stray XDF beside a real session is a recording nobody can identify later,
    and a LabRecorder still running would make the session's own start write
    into a file nobody expected.
    """
    recorder, _, rcs = build_recorder(tmp_path)
    try:
        assert recorder.verify().ok
    finally:
        recorder.close()

    assert rcs.sent.count("stop") >= 1
    assert rcs.flushed
    assert not (tmp_path / ".probe").exists()
    assert list(tmp_path.glob("*.xdf")) == []


def test_the_probe_is_stopped_even_when_nothing_subscribes(tmp_path):
    recorder, _, rcs = build_recorder(tmp_path, subscribes=False)
    try:
        report = recorder.verify()
    finally:
        recorder.close()

    assert not report.ok
    assert "start" in rcs.sent
    assert "stop" in rcs.sent
    assert not (tmp_path / ".probe").exists()


def test_session_is_refused_when_the_marker_stream_does_not_resolve(tmp_path):
    """The failure this phase exists to close.

    The EEG stream is on the network and would record perfectly. The marker
    stream is not resolvable, so LabRecorder's ``update`` cannot have seen it
    and ``select all`` cannot have selected it — the recording would contain
    clean EEG and no markers at all.

    The session must be refused. Not warned about, not started with a note in
    the log: a marker-less recording looks healthy in every way until somebody
    tries to epoch it, days later, with nothing left to recover.
    """
    recorder, bus, rcs = build_recorder(tmp_path, resolvable=(EEG_NAME,))
    try:
        report = recorder.verify()

        assert not report.ok
        assert not recorder.is_verified
        assert any("did not resolve" in problem for problem in report.problems)
        assert dict(report.checks)["marker stream resolvable"] is False
        # The EEG stream was fine. That is the whole danger: nothing else in
        # the system would have complained.
        assert dict(report.checks)["EEG stream resolved by name"] is True

        with pytest.raises(RecordingRefused, match="did not resolve"):
            recorder.verify_or_raise()

        # And a caller that ignores the report still cannot start a recording.
        # The gate's own probe start/stop is already on the wire by here, so
        # what this asserts is that nothing was added to it.
        sent_during_gate = list(rcs.sent)
        recorder.request_start("s1", at=1.0)
        assert drain_names(bus) == [RecordingSignal.RECORDING_FAILED.value]
        assert rcs.sent == sent_during_gate
    finally:
        recorder.close()


def test_session_is_refused_when_labrecorder_never_attaches_to_the_markers(tmp_path):
    """Both streams resolve, but LabRecorder did not subscribe to the markers.

    This is the slow-resolution race: the marker outlet is on the network by
    the time we look, and was not by the time LabRecorder's settle window
    closed. Everything except the subscription passes, and the recording would
    still have no markers in it.
    """
    recorder, bus, rcs = build_recorder(tmp_path, subscribes=False)
    try:
        report = recorder.verify()

        assert not report.ok
        assert dict(report.checks)["marker stream resolvable"] is True
        assert dict(report.checks)["update + select all"] is True
        assert (
            dict(report.checks)["LabRecorder records the marker stream (probe)"]
            is False
        )
        assert any("never subscribed" in problem for problem in report.problems)
        assert any("Refusing to start" in problem for problem in report.problems)

        sent_during_gate = list(rcs.sent)
        recorder.request_start("s1", at=1.0)
        assert drain_names(bus) == [RecordingSignal.RECORDING_FAILED.value]
        # No session recording was started: the only `start` on the wire is the
        # gate's own probe, which it stopped again.
        assert rcs.sent == sent_during_gate
    finally:
        recorder.close()


def test_the_real_start_refuses_when_the_marker_stream_has_no_subscriber(tmp_path):
    """The check runs again at the session's own start, not only at the gate.

    Regression for the failure found on hardware: LabRecorder subscribes on
    `start` and never before it, so this is where a session that would record
    EEG alone is actually caught. The gate proved it once, minutes earlier;
    LabRecorder can be restarted in between.
    """
    recorder, bus, rcs = build_recorder(tmp_path)
    try:
        assert recorder.verify().ok

        # LabRecorder comes back without our marker stream in its list.
        rcs.outlet.subscribes = False
        recorder.request_start("s1", at=1.0)

        assert wait_until(lambda: bus.pending > 0)
        arrivals = bus.drain()
        assert [a.name for a in arrivals] == [RecordingSignal.RECORDING_FAILED.value]
        assert "no markers" in arrivals[0].payload["reason"]
        assert not recorder.is_recording()
        # And the half-started recording was not left running.
        assert rcs.sent[-1] == "stop"
    finally:
        recorder.close()


def test_refusal_names_the_missing_eeg_stream(tmp_path):
    recorder, _, _ = build_recorder(tmp_path, resolvable=(MARKER_NAME,))
    try:
        report = recorder.verify()
    finally:
        recorder.close()

    assert not report.ok
    assert any(EEG_NAME in problem for problem in report.problems)


# -- the worker thread -------------------------------------------------------


def test_start_confirms_on_the_bus_without_blocking_the_caller(tmp_path):
    recorder, bus, rcs = build_recorder(tmp_path)
    try:
        assert recorder.verify().ok
        recorder.request_start("s1", at=1.0)  # returns immediately

        assert wait_until(lambda: bus.pending > 0)
        arrivals = bus.drain()
        assert [arrival.name for arrival in arrivals] == [
            RecordingSignal.RECORDING_CONFIRMED.value
        ]
        assert arrivals[0].source == "recorder"
        assert arrivals[0].payload["session_id"] == "s1"
        assert recorder.is_recording()
        assert "start" in rcs.sent
    finally:
        recorder.close()


def test_start_fails_when_an_expected_stream_is_gone(tmp_path):
    """A growing file is not evidence. The streams are checked by name."""
    recorder, bus, rcs = build_recorder(tmp_path)
    try:
        assert recorder.verify().ok
        # The cap drops off the network between the gate and the start.
        recorder._resolve = resolver_for(MARKER_NAME)
        recorder.request_start("s1", at=1.0)

        assert wait_until(lambda: bus.pending > 0)
        arrivals = bus.drain()
        assert [a.name for a in arrivals] == [RecordingSignal.RECORDING_FAILED.value]
        assert EEG_NAME in arrivals[0].payload["reason"]
        assert not recorder.is_recording()
        # LabRecorder was left idle rather than half-running.
        assert rcs.sent.count("stop") >= 1
    finally:
        recorder.close()


def test_stop_always_reports_stopped_even_with_nothing_recording(tmp_path):
    """ABORTING leaves for DONE on RECORDING_STOPPED and on nothing else.

    A stop that could fail to emit it would be an abort that hangs — in exactly
    the situation the abort exists for.
    """
    recorder, bus, _ = build_recorder(tmp_path)
    try:
        recorder.request_stop(at=1.0)
        assert wait_until(lambda: bus.pending > 0)
        arrivals = bus.drain()
        assert [a.name for a in arrivals] == [RecordingSignal.RECORDING_STOPPED.value]
    finally:
        recorder.close()


def test_stop_waits_for_the_flush_before_reporting(tmp_path):
    recorder, bus, rcs = build_recorder(tmp_path)
    try:
        assert recorder.verify().ok
        recorder.request_start("s1", at=1.0)
        assert wait_until(lambda: bus.pending > 0)
        bus.drain()

        recorder.request_stop(at=2.0)
        assert wait_until(lambda: bus.pending > 0)
        stopped = bus.drain()[0]
        assert stopped.name == RecordingSignal.RECORDING_STOPPED.value
        assert stopped.payload["flushed"] is True
        assert rcs.flushed
        assert not recorder.is_recording()
    finally:
        recorder.close()


def test_close_stops_and_flushes_even_when_nobody_asked(tmp_path):
    """Teardown always goes through stop() and a confirmed flush."""
    recorder, bus, rcs = build_recorder(tmp_path)
    assert recorder.verify().ok
    recorder.request_start("s1", at=1.0)
    assert wait_until(lambda: bus.pending > 0)
    bus.drain()

    recorder.close()

    assert "stop" in rcs.sent
    assert rcs.flushed
    assert RecordingSignal.RECORDING_STOPPED.value in drain_names(bus)


def test_a_stalled_recording_is_reported_once_and_changes_nothing(tmp_path):
    recorder, bus, rcs = build_recorder(tmp_path)
    try:
        assert recorder.verify().ok
        stops_after_gate = rcs.sent.count("stop")  # the probe's own stop
        recorder.request_start("s1", at=1.0)
        assert wait_until(lambda: bus.pending > 0)
        bus.drain()

        # The file never grows again; the health check ticks every 50 ms.
        assert wait_until(
            lambda: RecordingSignal.RECORDING_STALLED.value
            in [a.name for a in bus.drain()],
            timeout=2.0,
        )
        # Still recording: STALLED reports, it never acts.
        assert recorder.is_recording()
        assert rcs.sent.count("stop") == stops_after_gate
    finally:
        recorder.close()


# -- the RCS conversation, over a real socket --------------------------------


class _RcsServer:
    """A socket that accepts one client and keeps every line it is sent."""

    def __init__(self) -> None:
        self._server = socket.socket()
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(1)
        self.port = self._server.getsockname()[1]
        self.lines: list[str] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        try:
            connection, _ = self._server.accept()
        except OSError:
            return
        with connection:
            buffer = b""
            while True:
                try:
                    chunk = connection.recv(4096)
                except OSError:
                    return
                if not chunk:
                    return
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    self.lines.append(line.decode("utf-8"))

    def close(self) -> None:
        self._server.close()


def test_the_rcs_client_speaks_plain_text_lines(tmp_path):
    server = _RcsServer()
    client = RcsClient("127.0.0.1", server.port, wait=lambda _s: True)
    try:
        client.connect()
        client.update_streams(0.0)
        client.select_all()
        client.set_filename(root=tmp_path, template="session.xdf")
        client.start()
        client.stop()

        assert wait_until(lambda: len(server.lines) >= 5)
        assert server.lines[0] == "update"
        assert server.lines[1] == "select all"
        assert server.lines[2].startswith("filename {root:")
        assert "{template:session.xdf}" in server.lines[2]
        assert server.lines[3] == "start"
        assert server.lines[4] == "stop"
    finally:
        client.close()
        server.close()


def test_verification_report_survives_json(tmp_path):
    report = VerificationReport(
        ok=False,
        problems=("markers did not resolve",),
        checks=(("marker stream resolvable", False),),
    )
    as_dict = report.to_dict()
    assert as_dict["ok"] is False
    assert as_dict["checks"] == [
        {"step": "marker stream resolvable", "passed": False}
    ]
    assert "markers did not resolve" in report.describe()
