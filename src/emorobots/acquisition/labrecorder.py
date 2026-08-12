"""Remote control of LabRecorder: a second, unrelated protocol.

LabRecorder is a Qt application, not a library. Its Remote Control Server is a
plain TCP socket carrying newline-terminated **text**, with no envelope, no
message id, no version and — the property that shapes this whole module — **no
acknowledgement of any kind**. The PC is the client here, the opposite of the
robot link.

None of that goes through ``core/transport/``, which owns the v1 robot envelope
and nothing else. Routing one protocol through the other's machinery would
couple ``core/`` to acquisition and buy nothing: they share only the word
"socket".

Because commands are never acknowledged, every claim this module makes about
the recorder is established by observation instead:

* the output file appears, and then grows — with **its own deadline for each**,
  because a single shared budget lets a slow-appearing file consume the time
  that was supposed to confirm growth, and fail a recording that was fine;
* the streams that must be in the file are confirmed present **by name**, so
  "some file is growing" can never be mistaken for "the right streams are being
  written";
* stopping waits for the file to stop growing before anything is allowed to
  terminate a process, because a truncated XDF footer costs the session.

Timing here uses ``time.monotonic``: these are durations, never timestamps, and
they never reach the event log. The session clock is untouched by this module.

Dependency constraints: standard library only. Imports nothing from
``emorobots`` — not even ``core`` — so the RCS protocol stays separable from
everything it is used with.
"""

from __future__ import annotations

import logging
import os
import re
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import TracebackType

__all__ = [
    "DEFAULT_RCS_PORT",
    "TEMPLATE_PLACEHOLDERS",
    "LabRecorderError",
    "RcsClient",
    "is_rcs_available",
    "launch_labrecorder",
    "newest_recording",
    "validate_rcs_path",
]

logger = logging.getLogger(__name__)

DEFAULT_RCS_PORT = 22345

#: LabRecorder's filename-template placeholders, mapped to the ``filename``
#: option that fills them.
TEMPLATE_PLACEHOLDERS: Mapping[str, str] = {
    "%p": "participant",
    "%s": "session",
    "%b": "task",
    "%n": "run",
    "%a": "acquisition",
    "%m": "modality",
}

_WHITESPACE = re.compile(r"\s")

#: How often to look at the file while waiting for it to appear or grow.
_POLL_INTERVAL_S = 0.2


class LabRecorderError(RuntimeError):
    """LabRecorder could not be reached, controlled, or confirmed."""


def validate_rcs_path(path: Path | str, *, what: str = "recording path") -> Path:
    """Reject a path the RCS cannot carry, with the reason spelled out.

    The ``filename`` command is plain text split on whitespace, so a single
    space anywhere in the path truncates the option silently and the recording
    is written somewhere else entirely — with no error, and no way to tell from
    the running session.

    This checks the **absolute** path, which is the one that goes on the wire.
    A relative root with no spaces in it is not enough: ``data/sessions`` under
    a home directory like ``C:\\Users\\me\\OneDrive - Org`` resolves to a path
    full of them.
    """
    resolved = Path(path).resolve()
    if _WHITESPACE.search(str(resolved)):
        raise LabRecorderError(
            f"The {what} {str(resolved)!r} contains whitespace. LabRecorder's "
            f"remote-control 'filename' command is plain text split on "
            f"whitespace, so the path would be silently truncated and the "
            f"recording written elsewhere. Choose an output root whose "
            f"absolute path has no spaces in it (note that a relative root "
            f"inherits the spaces in the directory it is resolved against)."
        )
    return resolved


def is_rcs_available(
    host: str = "127.0.0.1",
    port: int = DEFAULT_RCS_PORT,
    timeout: float = 1.0,
) -> bool:
    """Whether something is listening on the RCS port."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def newest_recording(directory: Path, *, suffix: str = ".xdf") -> Path | None:
    """The most recently modified recording in ``directory``, if any.

    Used when the predicted path does not appear. Predicting LabRecorder's
    filename in Python is best-effort — its own construction can diverge, and
    it renames an existing file rather than overwriting it — so a mismatch is a
    warning plus a rescan, never a failed session.
    """
    try:
        candidates = [item for item in directory.iterdir() if item.suffix == suffix]
    except OSError:
        return None
    if not candidates:
        return None
    return max(candidates, key=lambda item: item.stat().st_mtime)


class RcsClient:
    """A client for the LabRecorder Remote Control Server.

    Every method that waits does so on an :class:`threading.Event`, not on
    ``time.sleep``: the recorder thread passes its own shutdown event, so a
    teardown interrupts a wait instead of outliving it.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = DEFAULT_RCS_PORT,
        *,
        timeout: float = 5.0,
        wait: Callable[[float], bool] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._idle = threading.Event()
        self._wait: Callable[[float], bool] = (
            wait if wait is not None else self._idle.wait
        )
        self._socket: socket.socket | None = None
        self._expected_path: Path | None = None
        self.sent: list[str] = []

    # -- connection ----------------------------------------------------------

    def connect(self) -> RcsClient:
        if self._socket is not None:
            return self
        try:
            self._socket = socket.create_connection(
                (self.host, self.port), timeout=self.timeout
            )
        except OSError as error:
            raise LabRecorderError(
                f"Cannot reach LabRecorder's remote control at {self.host}:"
                f"{self.port}: {error}. Is LabRecorder running, and is RCS "
                f"enabled (RCSEnabled=1 in LabRecorder.cfg, or the checkbox in "
                f"the GUI)?"
            ) from error
        logger.info("Connected to LabRecorder RCS at %s:%d", self.host, self.port)
        return self

    def close(self) -> None:
        """Drop the control connection. Does not stop a recording."""
        self._idle.set()
        if self._socket is not None:
            try:
                self._socket.close()
            except OSError:
                logger.debug("RCS socket close failed", exc_info=True)
            finally:
                self._socket = None

    def __enter__(self) -> RcsClient:
        return self.connect()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def is_connected(self) -> bool:
        return self._socket is not None

    @property
    def expected_path(self) -> Path | None:
        """The path :meth:`set_filename` predicted, if it has been called."""
        return self._expected_path

    # -- commands ------------------------------------------------------------

    def send_command(self, command: str) -> None:
        """Send one newline-terminated command. Nothing answers; nothing waits."""
        if self._socket is None:
            self.connect()
        assert self._socket is not None
        try:
            self._socket.sendall((command.rstrip("\n") + "\n").encode("utf-8"))
        except OSError as error:
            raise LabRecorderError(
                f"Failed to send {command!r} to LabRecorder: {error}"
            ) from error
        self.sent.append(command)
        logger.debug("RCS >> %s", command)

    def update_streams(self, settle_time: float = 2.5) -> None:
        """Refresh LabRecorder's stream list, and wait for it to settle.

        Streams created after the last update are invisible to ``select all``,
        and resolution is a network round trip that takes roughly two seconds.
        A stream that resolves after this window is dropped from the recording
        without a word — which is why nothing in this codebase treats
        ``update`` plus ``select all`` as sufficient on its own.
        """
        self.send_command("update")
        self._wait(settle_time)

    def select_all(self) -> None:
        self.send_command("select all")

    def select_none(self) -> None:
        self.send_command("select none")

    def set_filename(
        self,
        *,
        root: Path | str | None = None,
        template: str | None = None,
        participant: str | None = None,
        session: str | None = None,
        task: str | None = None,
        run: str | None = None,
        acquisition: str | None = None,
        modality: str | None = None,
    ) -> Path | None:
        """Configure the output path, and return the path we expect to be written.

        The directory is **not** created here. The runner creates it before
        this is called: LabRecorder's willingness to create nested template
        subdirectories is unverified on the target machine, and a recording
        that fails because a directory was missing fails after the subject is
        already in the cap.
        """
        values: Mapping[str, object] = {
            "root": root,
            "template": template,
            "participant": participant,
            "session": session,
            "task": task,
            "run": run,
            "acquisition": acquisition,
            "modality": modality,
        }

        options: list[str] = []
        for key, value in values.items():
            if value is None:
                continue
            if key == "root":
                text = str(validate_rcs_path(str(value), what="output root")) + os.sep
            else:
                text = str(value)
                if _WHITESPACE.search(text):
                    raise LabRecorderError(
                        f"The RCS option {key!r} must not contain whitespace "
                        f"(got {text!r}); the command parser splits on it."
                    )
            options.append("{" + f"{key}:{text}" + "}")

        if not options:
            return None

        self.send_command("filename " + " ".join(options))
        self._expected_path = _predict_path(root, template, values)
        if self._expected_path is not None:
            logger.info("Expecting LabRecorder to write %s", self._expected_path)
        return self._expected_path

    def start(self) -> None:
        """Start recording. Fire and forget; confirm it with
        :meth:`wait_until_recording`.
        """
        self.send_command("start")

    def stop(self) -> None:
        """Stop recording. Confirm the flush with :meth:`wait_until_flushed`."""
        self.send_command("stop")

    # -- confirmation --------------------------------------------------------

    def wait_until_recording(
        self,
        path: Path | str | None = None,
        *,
        expected_streams: Sequence[str],
        verify_streams: Callable[[Sequence[str]], Sequence[str]],
        appear_timeout_s: float = 10.0,
        growth_timeout_s: float = 10.0,
        min_growth_bytes: int = 1,
    ) -> Path:
        """Confirm a real recording of the *expected* streams, or raise.

        Three separate claims, in order, each with its own budget:

        1. every stream in ``expected_streams`` is on the network, by name;
        2. the output file exists — within ``appear_timeout_s``;
        3. the output file grows — within ``growth_timeout_s``.

        Splitting 2 and 3 is deliberate. The prototype spent one budget across
        both, so a file that appeared late left nothing to confirm growth with
        and the recording was declared failed while it was in fact running.
        """
        target = Path(path) if path is not None else self._expected_path
        if target is None:
            raise LabRecorderError(
                "No expected path is known. Call set_filename() with a template, "
                "or pass the path explicitly."
            )

        missing = list(verify_streams(list(expected_streams)))
        if missing:
            raise LabRecorderError(
                f"These streams are not on the network and therefore cannot be "
                f"in the recording: {missing}. A growing file proves only that "
                f"something is being written, never that the streams this "
                f"session needs are the ones being written."
            )

        target = self._wait_for_file(target, appear_timeout_s)
        self._wait_for_growth(target, growth_timeout_s, min_growth_bytes)
        logger.info("Recording confirmed: %s is growing", target)
        return target

    def wait_until_flushed(
        self,
        path: Path | str,
        *,
        timeout_s: float = 15.0,
        quiet_s: float = 1.0,
    ) -> bool:
        """Wait until the file has stopped growing, i.e. the flush is done.

        Returns whether it settled inside the timeout. A ``False`` here is
        worth logging loudly and is *never* a reason to terminate LabRecorder
        anyway: a process killed mid-write leaves an XDF with no footer.
        """
        target = Path(path)
        deadline = time.monotonic() + timeout_s
        last_size = _size_of(target)
        quiet_since: float | None = None

        while time.monotonic() < deadline:
            self._wait(_POLL_INTERVAL_S)
            size = _size_of(target)
            if size != last_size:
                last_size = size
                quiet_since = None
                continue
            now = time.monotonic()
            if quiet_since is None:
                quiet_since = now
            elif now - quiet_since >= quiet_s:
                logger.info("Flush confirmed: %s settled at %d bytes", target, size)
                return True
        logger.error(
            "%s was still changing %g s after stop. The file may be incomplete; "
            "do NOT terminate LabRecorder — let it finish writing.",
            target,
            timeout_s,
        )
        return False

    # -- internals -----------------------------------------------------------

    def _wait_for_file(self, target: Path, timeout_s: float) -> Path:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if target.exists():
                return target
            self._wait(_POLL_INTERVAL_S)

        # The predicted path is best-effort: LabRecorder builds the real one
        # itself, and renames rather than overwrites. A file that is plainly
        # the recording, in the directory we asked for, is the recording.
        rescanned = newest_recording(target.parent)
        if rescanned is not None:
            logger.warning(
                "Predicted %s but LabRecorder wrote %s. Using the file that "
                "exists; the prediction is a convenience, not a contract.",
                target,
                rescanned,
            )
            return rescanned

        raise LabRecorderError(
            f"No recording appeared at {target} within {timeout_s:g}s, and "
            f"nothing else was written to {target.parent}. The usual causes are "
            f"no streams selected (update then select all), a root LabRecorder "
            f"cannot write to, or a path truncated at a space."
        )

    def _wait_for_growth(
        self, target: Path, timeout_s: float, min_growth_bytes: int
    ) -> None:
        deadline = time.monotonic() + timeout_s
        initial = _size_of(target)
        while time.monotonic() < deadline:
            self._wait(_POLL_INTERVAL_S)
            if _size_of(target) - initial >= min_growth_bytes:
                return
        raise LabRecorderError(
            f"{target} exists but did not grow by {min_growth_bytes} byte(s) in "
            f"{timeout_s:g}s. LabRecorder is most likely recording zero streams."
        )


def _size_of(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return -1


def _predict_path(
    root: Path | str | None,
    template: str | None,
    values: Mapping[str, object],
) -> Path | None:
    """Best-effort reconstruction of the filename LabRecorder will build."""
    if template is None:
        return None
    resolved = template
    for placeholder, option in TEMPLATE_PLACEHOLDERS.items():
        value = values.get(option)
        if value is not None:
            resolved = resolved.replace(placeholder, str(value))
    if root is None:
        return Path(resolved)
    return Path(root) / resolved


def launch_labrecorder(
    executable: Path | str,
    *,
    config_file: Path | str | None = None,
    wait_for_rcs_s: float = 15.0,
    host: str = "127.0.0.1",
    port: int = DEFAULT_RCS_PORT,
) -> subprocess.Popen[bytes]:
    """Start LabRecorder and block until its RCS port accepts connections.

    Terminating here is safe and stays safe: it happens only when the port
    never opened, so nothing has been recorded. A LabRecorder that *has*
    recorded is stopped with ``stop`` and a confirmed flush — never terminated.
    """
    binary = Path(executable)
    if not binary.is_file():
        raise LabRecorderError(f"LabRecorder executable not found: {binary}")

    command = [str(binary)]
    if config_file is not None:
        config = Path(config_file)
        if not config.is_file():
            raise LabRecorderError(f"LabRecorder config file not found: {config}")
        command += ["-c", str(config)]

    process = subprocess.Popen(command, cwd=str(binary.parent))
    idle = threading.Event()
    deadline = time.monotonic() + wait_for_rcs_s
    while time.monotonic() < deadline:
        if is_rcs_available(host=host, port=port, timeout=0.5):
            return process
        if process.poll() is not None:
            raise LabRecorderError(
                f"LabRecorder exited immediately with code {process.returncode}"
            )
        idle.wait(0.5)

    process.terminate()
    raise LabRecorderError(
        f"LabRecorder started but its RCS port {port} never opened. Check that "
        f"RCSEnabled=1 in the config file."
    )
