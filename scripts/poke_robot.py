"""Drive the robot simulator by hand and watch the events come back.

    python scripts/poke_robot.py
    python scripts/poke_robot.py --port 45123

A minimal stand-in for the experiment runner, for use before the runner exists.
It connects as the PC does, sends whatever you type, and prints every inbound
event as it arrives — including milestones that turn up on their own while you
are not typing.

Reads commands from stdin, so a session can also be scripted:

    type walkthrough.txt | python scripts/poke_robot.py

When stdin is not a terminal each command is echoed before it is sent, so a
piped transcript still shows what was asked for.
"""

from __future__ import annotations

import argparse
import shlex
import sys
import threading
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from emorobots.core import clock  # noqa: E402
from emorobots.core.messages import (  # noqa: E402
    BaseMessage,
    CommandName,
    EventName,
    MessageDecodeError,
    MessageFactory,
    ProtocolVersionError,
    decode,
    verify_protocol_version,
)
from emorobots.core.transport.base import Stamped, TransportError  # noqa: E402
from emorobots.core.transport.tcp_json import DEFAULT_PORT, TcpJsonClient  # noqa: E402

HELP = """\
commands
  hello                     HELLO           handshake; checks the robot's version
  instruction [id]          SHOW_INSTRUCTION  default id: intro
  start <index>             START_STIMULUS  begin trial <index>
  blank                     SHOW_BLANK
  abort [reason]            ABORT           default reason: researcher
  ping [id]                 PING
  raw <json>                send a line verbatim, to poke at malformed input
  wait <seconds>            do nothing and let events arrive
  status                    connection state and counters
  help                      this text
  quit                      leave
"""

_RESET = "\033[0m"
_DIM = "\033[2m"
_CYAN = "\033[36m"
_GREEN = "\033[32m"
_RED = "\033[31m"
_YELLOW = "\033[33m"


class Poker:
    """The interactive session: one client, one reader thread, one prompt."""

    def __init__(self, host: str, port: int) -> None:
        self._client = TcpJsonClient(host, port)
        self._factory = MessageFactory(sender="pc", now=clock.now)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._reader: threading.Thread | None = None
        self._started_at = clock.now()
        self._sent = 0
        self._received = 0
        self._interactive = sys.stdin.isatty()
        self._color = sys.stdout.isatty()
        self.host = host
        self.port = port

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> bool:
        self._client.start()
        self._reader = threading.Thread(
            target=self._read_loop, name="poke-reader", daemon=True
        )
        self._reader.start()

        self._say(f"connecting to {self.host}:{self.port} ...", _DIM)
        if not self._client.wait_until_connected(5.0):
            self._say(
                f"no robot listening on {self.host}:{self.port}. Start it with "
                f"'python scripts/run_robot_sim.py' and try again.",
                _RED,
            )
            return False
        self._say(f"connected. clock source: {clock.clock_source()}", _DIM)
        self._say(HELP.rstrip(), _DIM)
        return True

    def close(self) -> None:
        self._stop.set()
        if self._reader is not None:
            self._reader.join(timeout=2.0)
        self._client.close()

    # -- the loop ------------------------------------------------------------

    def repl(self) -> None:
        while not self._stop.is_set():
            if self._interactive:
                sys.stdout.write("poke> ")
                sys.stdout.flush()
            line = sys.stdin.readline()
            if not line:  # EOF
                return
            # Strip a UTF-8 BOM: Windows editors and PowerShell redirection put
            # one at the head of a piped script, which would otherwise turn the
            # first command into an unrecognised verb.
            line = line.lstrip("﻿").strip()
            if not line or line.startswith("#"):
                continue
            if not self._interactive:
                self._say(f"poke> {line}", _DIM)
            if not self.dispatch(line):
                return

    def dispatch(self, line: str) -> bool:
        """Run one command line. Returns False when the session should end."""
        try:
            parts = shlex.split(line)
        except ValueError as error:
            self._say(f"cannot parse: {error}", _RED)
            return True
        if not parts:
            return True

        verb, arguments = parts[0].lower(), parts[1:]

        if verb in {"quit", "exit"}:
            return False
        if verb in {"help", "?"}:
            self._say(HELP.rstrip(), _DIM)
            return True
        if verb == "status":
            self._say(
                f"connected={self._client.is_connected} "
                f"connects={self._client.connect_count} "
                f"sent={self._sent} received={self._received}",
                _DIM,
            )
            return True
        if verb == "wait":
            seconds = float(arguments[0]) if arguments else 1.0
            time.sleep(seconds)
            return True
        if verb == "raw":
            self._send_raw(" ".join(arguments))
            return True

        builders = {
            "hello": lambda: (
                CommandName.HELLO,
                {"protocol_version": 1},
            ),
            "instruction": lambda: (
                CommandName.SHOW_INSTRUCTION,
                {"instruction_id": arguments[0] if arguments else "intro"},
            ),
            "start": lambda: (
                CommandName.START_STIMULUS,
                {"trial_index": int(arguments[0]) if arguments else 0},
            ),
            "blank": lambda: (CommandName.SHOW_BLANK, {}),
            "abort": lambda: (
                CommandName.ABORT,
                {"reason": " ".join(arguments) if arguments else "researcher"},
            ),
            "ping": lambda: (
                CommandName.PING,
                {"ping_id": arguments[0] if arguments else "p1"},
            ),
        }
        builder = builders.get(verb)
        if builder is None:
            self._say(f"unknown command {verb!r}; try 'help'", _YELLOW)
            return True

        try:
            name, payload = builder()
        except ValueError as error:
            self._say(f"bad argument: {error}", _RED)
            return True

        self._send(self._factory.command(name, payload))
        return True

    # -- sending -------------------------------------------------------------

    def _send(self, message: BaseMessage) -> None:
        try:
            self._client.send(message)
        except TransportError as error:
            self._say(f"not sent: {error}", _RED)
            return
        self._sent += 1
        self._print_message(">>", message, _CYAN)

    def _send_raw(self, text: str) -> None:
        """Send a hand-written envelope verbatim.

        Useful for the forward-compatibility paths the normal verbs cannot
        reach: an unknown event name, or an envelope version the robot does not
        speak. Both decode to UnknownMessage and re-encode unchanged, so what
        the robot receives is exactly what was typed.
        """
        if not text:
            self._say('raw needs a JSON object, e.g. raw {"v":1,...}', _YELLOW)
            return
        try:
            message = decode(text)
        except MessageDecodeError as error:
            self._say(f"not a v1 envelope, nothing sent: {error}", _RED)
            return
        self._send(message)

    # -- receiving -----------------------------------------------------------

    def _read_loop(self) -> None:
        while not self._stop.is_set():
            for stamped in self._client.poll(timeout=0.1):
                self._received += 1
                self._on_event(stamped)

    def _on_event(self, stamped: Stamped) -> None:
        message = stamped.message
        colour = _RED if message.name == EventName.ERROR.value else _GREEN
        self._print_message("<<", message, colour, received_at=stamped.received_at)

        if message.name == EventName.READY.value:
            try:
                version = verify_protocol_version(message)
            except ProtocolVersionError as error:
                self._say(f"HANDSHAKE FAILED: {error}", _RED)
            else:
                self._say(
                    f"handshake ok: robot "
                    f"{message.payload.get('robot_id')!r} speaks v{version}",
                    _DIM,
                )

    # -- output --------------------------------------------------------------

    def _print_message(
        self,
        arrow: str,
        message: BaseMessage,
        colour: str,
        received_at: float | None = None,
    ) -> None:
        when = received_at if received_at is not None else message.sender_time
        payload = (
            "{"
            + ", ".join(f"{key}={value!r}" for key, value in message.payload.items())
            + "}"
            if message.payload
            else "{}"
        )
        reference = (
            f"  re={message.in_reply_to[:8]}"
            if message.in_reply_to
            else f"  id={message.id[:8]}"
        )
        self._say(
            f"[{when - self._started_at:8.3f}] {arrow} "
            f"{message.name:<19} {payload}{reference}",
            colour,
        )

    def _say(self, text: str, colour: str = "") -> None:
        painted = f"{colour}{text}{_RESET}" if colour and self._color else text
        with self._lock:
            if self._interactive:
                # Do not leave the typed prompt stranded above an event line.
                sys.stdout.write("\r")
            print(painted, flush=True)
            if self._interactive:
                sys.stdout.write("poke> ")
                sys.stdout.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="poke_robot.py",
        description="Interactive client for the robot simulator.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--host", default="127.0.0.1", help="Robot host.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Robot port.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    poker = Poker(args.host, args.port)
    try:
        if not poker.start():
            return 1
        poker.repl()
    except KeyboardInterrupt:
        print()
    finally:
        poker.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
