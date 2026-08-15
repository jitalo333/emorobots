"""Drive any robot through the v1 protocol acceptance checklist.

    python scripts/conformance_robot.py
    python scripts/conformance_robot.py --host 192.168.1.40 --port 45123

Connects exactly as the experiment runner does, exercises every invariant in
docs/protocol.md section 7, and prints pass or fail per item with the reason.
Needs no EEG hardware, no LabRecorder and no LSL device, and writes no files.

This is what the robot team runs to certify a real robot before it is plugged
into a session. Run it against `scripts/run_robot_sim.py` first to see what a
pass looks like.

Exit codes: 0 nothing failed, 1 at least one check failed, 2 could not connect.

Dependency constraints: standard library plus ``emorobots.core``. Nothing here
imports ``robot/``: the checks are made against the wire protocol, never
against our simulator's internals, or they would certify nothing.
"""

from __future__ import annotations

import argparse
import socket
import sys
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from emorobots.core import clock  # noqa: E402
from emorobots.core.messages import (  # noqa: E402
    PROTOCOL_VERSION,
    BaseMessage,
    Command,
    CommandName,
    EventName,
    ProtocolVersionError,
    UnknownMessage,
    decode,
    verify_protocol_version,
)
from emorobots.core.transport.base import Stamped, TransportError  # noqa: E402
from emorobots.core.transport.tcp_json import DEFAULT_PORT, TcpJsonClient  # noqa: E402

PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"

#: How long to wait for a reply that the robot should produce immediately.
_REPLY_TIMEOUT_S = 5.0

#: How long after ABORT to keep listening for a STIMULUS_ENDED that must not
#: come, when the trial's own duration could not be measured.
_FALLBACK_QUIET_S = 10.0

#: How far into a stimulus to abort. Far enough that the trial is genuinely
#: mid-playback, short enough to leave a long quiet window afterwards.
_ABORT_AFTER_S = 1.0

_COLOR = {PASS: "\033[32m", FAIL: "\033[31m", SKIP: "\033[33m"}
_RESET = "\033[0m"


@dataclass
class Result:
    """One checklist item and how it went."""

    number: int
    title: str
    outcome: str
    detail: str


@dataclass
class TrialObservation:
    """What one trial produced, as seen from the PC."""

    index: int
    started: bool = False
    ended: bool = False
    is_last: Any = None
    milestone_names: list[str] = field(default_factory=list)
    indices_seen: set[Any] = field(default_factory=set)
    duration_s: float | None = None


class Conformance:
    """One conformance run against one robot."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        trials: int,
        trial_timeout_s: float,
        abort_budget_ms: float,
        color: bool,
    ) -> None:
        self.host = host
        self.port = port
        self.trials = trials
        self.trial_timeout_s = trial_timeout_s
        self.abort_budget_ms = abort_budget_ms
        self.color = color

        self._client = TcpJsonClient(host, port)
        self._now = clock.now
        self._results: list[Result] = []
        self._session_events: list[Stamped] = []
        self._observations: list[TrialObservation] = []
        self._ready: Stamped | None = None
        self._hello_id: str | None = None
        self._robot_id: Any = None

    # -- lifecycle -----------------------------------------------------------

    def connect(self) -> bool:
        self._client.start()
        return self._client.wait_until_connected(_REPLY_TIMEOUT_S)

    def close(self) -> None:
        self._client.close()

    # -- the run -------------------------------------------------------------

    def run(self) -> list[Result]:
        """Execute the checklist in order and return every result."""
        self._check_handshake()
        self._check_session()
        self._check_abort_mid_stimulus()
        self._check_abort_while_idle()
        self._check_unknown_name()
        self._check_malformed_line()
        self._check_reconnection()
        self._results.sort(key=lambda result: result.number)
        return self._results

    # -- checks 1, 2 ---------------------------------------------------------

    def _check_handshake(self) -> None:
        command = self._command(
            CommandName.HELLO, {"protocol_version": PROTOCOL_VERSION}
        )
        self._hello_id = command.id
        if not self._send(command):
            self._record(1, "HELLO answered by READY", FAIL, "could not send HELLO")
            self._record(2, "READY correlates to the HELLO id", SKIP, "no HELLO sent")
            return

        ready = self._await(EventName.READY, _REPLY_TIMEOUT_S)
        self._ready = ready
        if ready is None:
            self._record(
                1,
                "HELLO answered by READY",
                FAIL,
                f"no READY within {_REPLY_TIMEOUT_S:g}s. The session cannot start "
                f"without it (docs/protocol.md section 6).",
            )
            self._record(2, "READY correlates to the HELLO id", SKIP, "no READY")
            return

        self._robot_id = ready.message.payload.get("robot_id")
        try:
            version = verify_protocol_version(ready.message)
        except ProtocolVersionError as error:
            self._record(1, "HELLO answered by READY", FAIL, str(error))
        else:
            if not isinstance(self._robot_id, str) or not self._robot_id:
                self._record(
                    1,
                    "HELLO answered by READY",
                    FAIL,
                    f"READY carries protocol_version {version} but robot_id "
                    f"{self._robot_id!r}; it must be a non-empty string.",
                )
            else:
                self._record(
                    1,
                    "HELLO answered by READY",
                    PASS,
                    f"robot_id {self._robot_id!r} speaks v{version}",
                )

        if ready.message.in_reply_to == self._hello_id:
            self._record(
                2, "READY correlates to the HELLO id", PASS, "in_reply_to matches"
            )
        else:
            self._record(
                2,
                "READY correlates to the HELLO id",
                FAIL,
                f"in_reply_to is {ready.message.in_reply_to!r}, expected the "
                f"HELLO id {self._hello_id!r}. Correlation is by id, never by "
                f"name or order (docs/protocol.md section 5).",
            )

    # -- checks 3 to 7, 13 ---------------------------------------------------

    def _check_session(self) -> None:
        if self._ready is None:
            for number, title in (
                (3, "A full session runs end to end"),
                (4, "Every STIMULUS_* echoes its trial_index"),
                (5, "A trial with zero milestones"),
                (6, "A trial with several milestones"),
                (7, "is_last is a boolean, true on the last trial only"),
                (13, "Send order is monotonic"),
            ):
                self._record(number, title, SKIP, "no handshake")
            return

        instruction = self._command(
            CommandName.SHOW_INSTRUCTION, {"instruction_id": "conformance_check"}
        )
        shown = None
        if self._send(instruction):
            shown = self._await(EventName.INSTRUCTION_SHOWN, self.trial_timeout_s)

        for index in range(self.trials):
            self._observations.append(self._play_trial(index))
            if index < self.trials - 1:
                blank = self._command(CommandName.SHOW_BLANK, {})
                if self._send(blank):
                    self._await(EventName.BLANK_SHOWN, _REPLY_TIMEOUT_S)

        self._record_session_result(shown is not None)
        self._record_index_echo()
        self._record_milestone_counts()
        self._record_is_last()
        self._record_monotonic_order()

    def _play_trial(self, index: int) -> TrialObservation:
        """Start one trial and watch it to its end."""
        observation = TrialObservation(index=index)
        command = self._command(CommandName.START_STIMULUS, {"trial_index": index})
        if not self._send(command):
            return observation

        started = self._await(EventName.STIMULUS_STARTED, self.trial_timeout_s)
        if started is None:
            return observation
        observation.started = True
        observation.indices_seen.add(started.message.payload.get("trial_index"))

        deadline = self._now() + self.trial_timeout_s
        while self._now() < deadline:
            for stamped in self._drain(0.05):
                name = stamped.message.name
                if name == EventName.STIMULUS_MILESTONE.value:
                    milestone = stamped.message.payload.get("milestone_name")
                    observation.milestone_names.append(str(milestone))
                    observation.indices_seen.add(
                        stamped.message.payload.get("trial_index")
                    )
                elif name == EventName.STIMULUS_ENDED.value:
                    observation.ended = True
                    observation.is_last = stamped.message.payload.get("is_last")
                    observation.indices_seen.add(
                        stamped.message.payload.get("trial_index")
                    )
                    observation.duration_s = stamped.received_at - started.received_at
                    return observation
        return observation

    def _record_session_result(self, instruction_shown: bool) -> None:
        played = [item for item in self._observations if item.started and item.ended]
        detail = ", ".join(
            f"trial {item.index}: {len(item.milestone_names)} milestone(s)"
            for item in self._observations
        )
        if instruction_shown and len(played) == self.trials:
            self._record(
                3,
                "A full session runs end to end",
                PASS,
                f"INSTRUCTION_SHOWN, then {self.trials} trials. {detail}",
            )
            return
        missing = []
        if not instruction_shown:
            missing.append("INSTRUCTION_SHOWN never arrived")
        for item in self._observations:
            if not item.started:
                missing.append(f"trial {item.index} never started")
            elif not item.ended:
                missing.append(
                    f"trial {item.index} never ended within {self.trial_timeout_s:g}s"
                )
        self._record(3, "A full session runs end to end", FAIL, "; ".join(missing))

    def _record_index_echo(self) -> None:
        wrong = [
            (item.index, sorted(map(repr, item.indices_seen)))
            for item in self._observations
            if item.indices_seen and item.indices_seen != {item.index}
        ]
        if not self._observations or not any(
            item.started for item in self._observations
        ):
            self._record(
                4, "Every STIMULUS_* echoes its trial_index", SKIP, "no trial started"
            )
        elif wrong:
            detail = "; ".join(
                f"trial {index} produced trial_index {seen}" for index, seen in wrong
            )
            self._record(
                4,
                "Every STIMULUS_* echoes its trial_index",
                FAIL,
                f"{detail}. Every STIMULUS_* must carry the index the PC sent "
                f"(docs/protocol.md, I7).",
            )
        else:
            self._record(
                4,
                "Every STIMULUS_* echoes its trial_index",
                PASS,
                "every event carried the index it was asked for",
            )

    def _record_milestone_counts(self) -> None:
        """Report the zero and the several case, or say they did not occur.

        Neither can be forced from the PC: how many milestones a trial emits is
        the robot's business and the PC must never be able to rely on one
        arriving. So a run that happens not to produce a zero-milestone trial
        has not failed -- it has not tested that path, which is a different
        thing and is reported as such.
        """
        played = [item for item in self._observations if item.ended]
        if not played:
            self._record(5, "A trial with zero milestones", SKIP, "no trial completed")
            self._record(
                6, "A trial with several milestones", SKIP, "no trial completed"
            )
            return

        zero = [item.index for item in played if not item.milestone_names]
        several = [item.index for item in played if len(item.milestone_names) >= 2]

        if zero:
            self._record(
                5,
                "A trial with zero milestones",
                PASS,
                f"trial(s) {zero} emitted none and the session continued normally",
            )
        else:
            self._record(
                5,
                "A trial with zero milestones",
                SKIP,
                "every trial in this run emitted at least one milestone, so the "
                "zero case was not exercised. Configure the robot to play a "
                "silent trial and run again -- the PC must never depend on a "
                "milestone arriving (docs/protocol.md, I4).",
            )

        if several:
            names = ", ".join(
                sorted({name for item in played for name in item.milestone_names})
            )
            self._record(
                6,
                "A trial with several milestones",
                PASS,
                f"trial(s) {several} emitted several; names logged verbatim: {names}",
            )
        else:
            self._record(
                6,
                "A trial with several milestones",
                SKIP,
                "no trial in this run emitted two or more milestones, so that "
                "path was not exercised. Run again with a trial that does.",
            )

    def _record_is_last(self) -> None:
        ended = [item for item in self._observations if item.ended]
        if not ended:
            self._record(
                7,
                "is_last is a boolean, true on the last trial only",
                SKIP,
                "no trial ended",
            )
            return

        bad_type = [
            (item.index, item.is_last)
            for item in ended
            if not isinstance(item.is_last, bool)
        ]
        if bad_type:
            detail = "; ".join(
                f"trial {index} sent is_last={value!r}" for index, value in bad_type
            )
            self._record(
                7,
                "is_last is a boolean, true on the last trial only",
                FAIL,
                f"{detail}. is_last must be a JSON boolean: a quoted or numeric "
                f"value silently hands the decision back to the PC "
                f"(docs/protocol.md, I3).",
            )
            return

        true_at = [item.index for item in ended if item.is_last]
        last_index = ended[-1].index
        if true_at == [last_index]:
            self._record(
                7,
                "is_last is a boolean, true on the last trial only",
                PASS,
                f"true on trial {last_index}, false on the rest",
            )
        else:
            self._record(
                7,
                "is_last is a boolean, true on the last trial only",
                FAIL,
                f"is_last was true on trial(s) {true_at}; this run played "
                f"{[item.index for item in ended]}. The robot is authoritative "
                f"here, so the PC will follow whatever it is told -- but a "
                f"session that never sees is_last=true never finishes.",
            )

    def _record_monotonic_order(self) -> None:
        stamps = [
            stamped.message.sender_time
            for stamped in self._session_events
            if stamped.message.sender == "robot"
        ]
        if len(stamps) < 2:
            self._record(13, "Send order is monotonic", SKIP, "too few events")
            return
        backwards = [
            (position, previous, current)
            for position, (previous, current) in enumerate(pairwise(stamps), 1)
            if current < previous
        ]
        if backwards:
            position, previous, current = backwards[0]
            self._record(
                13,
                "Send order is monotonic",
                FAIL,
                f"event {position} carries sender_time {current:.6f}, earlier "
                f"than its predecessor's {previous:.6f}. TCP does not reorder, "
                f"so a queue that lets a delayed event overtake produces an "
                f"order a real link cannot (docs/protocol.md, I5).",
            )
        else:
            self._record(
                13,
                "Send order is monotonic",
                PASS,
                f"{len(stamps)} events arrived in non-decreasing sender_time order",
            )

    # -- checks 8, 12 --------------------------------------------------------

    def _check_abort_mid_stimulus(self) -> None:
        """Abort a trial in flight, then prove nothing claims it completed.

        Check 12 rides along: an invalid command is sent while the robot is
        playing, and the ERROR it produces must not disturb the playback that
        the abort then interrupts.
        """
        if self._ready is None:
            self._record(
                8, "ABORT mid-stimulus, no STIMULUS_ENDED after", SKIP, "no handshake"
            )
            self._record(
                12, "An invalid command produces ERROR only", SKIP, "no handshake"
            )
            return

        command = self._command(CommandName.START_STIMULUS, {"trial_index": 0})
        if (
            not self._send(command)
            or self._await(EventName.STIMULUS_STARTED, self.trial_timeout_s) is None
        ):
            self._record(
                8,
                "ABORT mid-stimulus, no STIMULUS_ENDED after",
                FAIL,
                "could not start a trial to abort",
            )
            self._record(12, "An invalid command produces ERROR only", SKIP, "no trial")
            return

        self._check_invalid_command_while_playing()

        self._sleep(_ABORT_AFTER_S)
        sent_at = self._now()
        abort = self._command(CommandName.ABORT, {"reason": "conformance check"})
        if not self._send(abort):
            self._record(
                8,
                "ABORT mid-stimulus, no STIMULUS_ENDED after",
                FAIL,
                "could not send ABORT",
            )
            return

        aborted = self._await(EventName.ABORTED, _REPLY_TIMEOUT_S)
        if aborted is None:
            self._record(
                8,
                "ABORT mid-stimulus, no STIMULUS_ENDED after",
                FAIL,
                f"no ABORTED within {_REPLY_TIMEOUT_S:g}s. ABORT must be accepted "
                f"in every state, PLAYING included (docs/protocol.md, I1).",
            )
            return

        latency_ms = (aborted.received_at - sent_at) * 1000.0
        quiet_s = self._quiet_window()
        late_end = self._listen_for(EventName.STIMULUS_ENDED, quiet_s)

        if late_end is not None:
            self._record(
                8,
                "ABORT mid-stimulus, no STIMULUS_ENDED after",
                FAIL,
                f"ABORTED came back in {latency_ms:.0f} ms, but a STIMULUS_ENDED "
                f"followed it. ABORT must DISCARD the remaining schedule, not "
                f"pause it: a STIMULUS_ENDED after an abort tells the PC that a "
                f"trial completed which the researcher actually stopped, and "
                f"that lands in the permanent event log (docs/protocol.md, I1).",
            )
        elif latency_ms > self.abort_budget_ms:
            self._record(
                8,
                "ABORT mid-stimulus, no STIMULUS_ENDED after",
                FAIL,
                f"schedule was discarded correctly, but ABORTED took "
                f"{latency_ms:.0f} ms against a {self.abort_budget_ms:.0f} ms "
                f"budget. Playback must be a loop of short ticks, never one "
                f"long sleep (docs/protocol.md, I2). Over a real network this "
                f"figure includes the link; --abort-budget-ms raises it.",
            )
        else:
            self._record(
                8,
                "ABORT mid-stimulus, no STIMULUS_ENDED after",
                PASS,
                f"ABORTED in {latency_ms:.0f} ms and nothing followed in "
                f"{quiet_s:.0f}s of listening",
            )

    def _check_invalid_command_while_playing(self) -> None:
        blank = self._command(CommandName.SHOW_BLANK, {})
        if not self._send(blank):
            self._record(
                12, "An invalid command produces ERROR only", SKIP, "send failed"
            )
            return
        error = self._await(EventName.ERROR, _REPLY_TIMEOUT_S)
        if error is None:
            self._record(
                12,
                "An invalid command produces ERROR only",
                FAIL,
                f"SHOW_BLANK during playback produced no ERROR within "
                f"{_REPLY_TIMEOUT_S:g}s. A command that is invalid in the "
                f"current state must be answered and ignored, not silently "
                f"swallowed (docs/protocol.md, I8).",
            )
            return
        if error.message.in_reply_to != blank.id:
            self._record(
                12,
                "An invalid command produces ERROR only",
                FAIL,
                f"ERROR carries in_reply_to {error.message.in_reply_to!r}, "
                f"expected the SHOW_BLANK id.",
            )
            return
        code = error.message.payload.get("code")
        self._record(
            12,
            "An invalid command produces ERROR only",
            PASS,
            f"code {code!r}; playback was left running and the abort below "
            f"still reached it",
        )

    def _quiet_window(self) -> float:
        """How long to listen for a STIMULUS_ENDED that must never come."""
        measured = [
            item.duration_s
            for item in self._observations
            if item.duration_s is not None
        ]
        if not measured:
            return _FALLBACK_QUIET_S
        return max(measured) - _ABORT_AFTER_S + 1.0

    # -- check 9 -------------------------------------------------------------

    def _check_abort_while_idle(self) -> None:
        if self._ready is None:
            self._record(9, "ABORT while idle is still answered", SKIP, "no handshake")
            return
        abort = self._command(CommandName.ABORT, {"reason": "conformance check, idle"})
        if not self._send(abort):
            self._record(
                9, "ABORT while idle is still answered", FAIL, "could not send"
            )
            return
        aborted = self._await(EventName.ABORTED, _REPLY_TIMEOUT_S)
        if aborted is None:
            self._record(
                9,
                "ABORT while idle is still answered",
                FAIL,
                f"no ABORTED within {_REPLY_TIMEOUT_S:g}s with nothing playing. "
                f"ABORT is valid in EVERY state; a robot that only handles it "
                f"while playing leaves the researcher with no confirmation that "
                f"the abort landed (docs/protocol.md, I1).",
            )
        else:
            self._record(
                9,
                "ABORT while idle is still answered",
                PASS,
                "ABORTED came back with nothing playing",
            )

    # -- check 10 ------------------------------------------------------------

    def _check_unknown_name(self) -> None:
        if self._ready is None:
            self._record(
                10, "An unknown message name is survivable", SKIP, "no handshake"
            )
            return

        unknown = UnknownMessage(
            id=uuid.uuid4().hex,
            name="FUTURE_COMMAND",
            sender="pc",
            sender_time=self._now(),
            payload={"note": "not in v1; the robot must not crash on this"},
            raw_kind="command",
        )
        if not self._send(unknown):
            self._record(
                10, "An unknown message name is survivable", FAIL, "could not send"
            )
            return

        answered = self._ping_answers()
        if answered is None:
            self._record(
                10,
                "An unknown message name is survivable",
                FAIL,
                "the robot stopped answering PING after receiving an "
                "unrecognised name. A well-formed envelope naming something "
                "unknown must be logged and ignored, never raised "
                "(docs/protocol.md, I6).",
            )
        else:
            self._record(
                10,
                "An unknown message name is survivable",
                PASS,
                f"still answering ({answered})",
            )

    # -- checks 11, 14 -------------------------------------------------------

    def _check_malformed_line(self) -> None:
        """Send bytes that are not a v1 envelope, on a raw socket.

        A raw socket is needed because the client cannot be made to send a
        malformed line -- everything it sends went through the encoder.

        The client is closed first, and this is not tidiness. A robot conforming
        to section 2 lets a new connection replace the current one, and the
        client reconnects on its own, so leaving it running makes the two race
        for the socket: the client wins, the raw probe is evicted mid-check, and
        the eviction looks exactly like a robot that hung up on a malformed
        line. Check 14 below then opens a fresh connection, which is the honest
        way to test that the robot takes one.
        """
        self._client.close()

        garbage = [
            b"this is not JSON at all\n",
            b'{"v":1,"id":"x"}\n',
            b'{"not":"an envelope"}\n',
        ]
        try:
            with socket.create_connection((self.host, self.port), timeout=5.0) as raw:
                for line in garbage:
                    raw.sendall(line)
                probe = self._command(CommandName.PING, {"ping_id": "raw-probe"})
                raw.sendall(probe.to_line())
                reply = _read_line(raw, timeout=_REPLY_TIMEOUT_S)
        except OSError as error:
            self._record(
                11,
                "A malformed line is survivable",
                FAIL,
                f"the robot dropped the connection while being sent malformed "
                f"lines: {error}. A broken line must be logged and discarded "
                f"(docs/protocol.md, I6).",
            )
            return

        if reply is None:
            self._record(
                11,
                "A malformed line is survivable",
                FAIL,
                "the robot stopped answering after three malformed lines. It "
                "must drop them and resynchronise at the next newline "
                "(docs/protocol.md section 2).",
            )
            return
        try:
            message = decode(reply)
        except Exception as error:
            self._record(
                11, "A malformed line is survivable", FAIL, f"unreadable reply: {error}"
            )
            return
        if message.name == EventName.PONG.value:
            self._record(
                11,
                "A malformed line is survivable",
                PASS,
                "three malformed lines discarded, the next valid command answered",
            )
        else:
            self._record(
                11,
                "A malformed line is survivable",
                FAIL,
                f"expected PONG after the malformed lines, got {message.name}",
            )

    def _check_reconnection(self) -> None:
        """Connect again after the previous connection was dropped.

        This is the case a researcher creates every time they kill a runner and
        start another one, which happens constantly during setup.
        """
        self._client = TcpJsonClient(self.host, self.port)
        self._client.start()
        if not self._client.wait_until_connected(10.0):
            self._record(
                14,
                "A new connection is accepted after the old one drops",
                FAIL,
                "the PC could not reconnect within 10s. The robot must accept "
                "one client at a time and let a new connection replace the "
                "current one, or a runner killed without closing its socket "
                "locks out its own restart (docs/protocol.md section 2).",
            )
            return
        answered = self._ping_answers()
        if answered is None:
            self._record(
                14,
                "A new connection is accepted after the old one drops",
                FAIL,
                "reconnected, but the robot does not answer on the new connection.",
            )
        else:
            self._record(
                14,
                "A new connection is accepted after the old one drops",
                PASS,
                f"reconnected and answering ({answered})",
            )

    # -- helpers -------------------------------------------------------------

    def _ping_answers(self) -> str | None:
        """Send a PING and report how the robot answered, or None if silent."""
        ping_id = uuid.uuid4().hex[:8]
        command = self._command(CommandName.PING, {"ping_id": ping_id})
        if not self._send(command):
            return None
        pong = self._await(EventName.PONG, _REPLY_TIMEOUT_S)
        if pong is None:
            return None
        echoed = pong.message.payload.get("ping_id")
        if echoed != ping_id:
            return f"PONG echoed ping_id {echoed!r}, expected {ping_id!r}"
        return "PONG, ping_id echoed"

    def _command(self, name: CommandName, payload: Mapping[str, Any]) -> BaseMessage:
        return Command(
            id=uuid.uuid4().hex,
            name=name.value,
            sender="pc",
            sender_time=self._now(),
            payload=payload,
        )

    def _send(self, message: BaseMessage) -> bool:
        try:
            self._client.send(message)
        except TransportError:
            return False
        return True

    def _drain(self, timeout: float) -> list[Stamped]:
        arrivals = self._client.poll(timeout=timeout)
        self._session_events.extend(arrivals)
        return arrivals

    def _await(self, name: EventName, timeout: float) -> Stamped | None:
        """Wait for the next event with this name, keeping everything else."""
        deadline = self._now() + timeout
        while self._now() < deadline:
            for stamped in self._drain(0.05):
                if stamped.message.name == name.value:
                    return stamped
        return None

    def _listen_for(self, name: EventName, seconds: float) -> Stamped | None:
        """Listen for an event that should NOT arrive. None means it did not."""
        return self._await(name, seconds)

    def _sleep(self, seconds: float) -> None:
        """Wait while still collecting anything that arrives."""
        deadline = self._now() + seconds
        while self._now() < deadline:
            self._drain(0.05)

    def _record(self, number: int, title: str, outcome: str, detail: str) -> None:
        self._results.append(Result(number, title, outcome, detail))
        self._print(Result(number, title, outcome, detail))

    def _print(self, result: Result) -> None:
        tag = f"[{result.outcome}]"
        if self.color:
            tag = f"{_COLOR[result.outcome]}{tag}{_RESET}"
        print(f"{tag} {result.number:>2}. {result.title}")
        for line in _wrap(result.detail, 72):
            print(f"          {line}")
        sys.stdout.flush()


def _read_line(connection: socket.socket, *, timeout: float) -> bytes | None:
    """Read one newline-terminated line from a raw socket, or None on timeout."""
    connection.settimeout(timeout)
    buffer = bytearray()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            chunk = connection.recv(4096)
        except TimeoutError:
            return None
        if not chunk:
            return None
        buffer.extend(chunk)
        index = buffer.find(b"\n")
        if index >= 0:
            return bytes(buffer[:index])
    return None


def _wrap(text: str, width: int) -> list[str]:
    """Wrap a detail line without importing textwrap's paragraph handling."""
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if len(candidate) > width and current:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="conformance_robot.py",
        description=(
            "Drive a robot through the v1 protocol acceptance checklist and "
            "report pass or fail per item. See docs/protocol.md."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--host", default="127.0.0.1", help="Robot host.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Robot port.")
    parser.add_argument(
        "--trials",
        type=int,
        default=3,
        help="How many trials to play in the full-session check.",
    )
    parser.add_argument(
        "--trial-timeout-s",
        type=float,
        default=60.0,
        help="How long one trial may take before it counts as never finishing.",
    )
    parser.add_argument(
        "--abort-budget-ms",
        type=float,
        default=50.0,
        help="Round-trip budget for ABORT -> ABORTED. Includes the link, so "
        "raise it when the robot is not on this machine.",
    )
    parser.add_argument(
        "--no-color", action="store_true", help="Never colour the output."
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    color = not args.no_color and sys.stdout.isatty()

    checker = Conformance(
        args.host,
        args.port,
        trials=args.trials,
        trial_timeout_s=args.trial_timeout_s,
        abort_budget_ms=args.abort_budget_ms,
        color=color,
    )

    print(f"emorobots protocol v{PROTOCOL_VERSION} conformance check")
    print(f"robot at {args.host}:{args.port}, clock source {clock.clock_source()}")
    print("-" * 78)

    if not checker.connect():
        print(
            f"error: nothing is listening on {args.host}:{args.port}. The robot "
            f"is the server and must be started first.",
            file=sys.stderr,
        )
        checker.close()
        return 2

    try:
        results = checker.run()
    finally:
        checker.close()

    failed = [result for result in results if result.outcome == FAIL]
    skipped = [result for result in results if result.outcome == SKIP]
    print("-" * 78)
    print(
        f"{len(results) - len(failed) - len(skipped)} passed, "
        f"{len(failed)} failed, {len(skipped)} not exercised"
    )
    if failed:
        print("failed: " + ", ".join(str(result.number) for result in failed))
    if skipped:
        print(
            "not exercised: "
            + ", ".join(str(result.number) for result in skipped)
            + " -- these are untested paths, not passes."
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
