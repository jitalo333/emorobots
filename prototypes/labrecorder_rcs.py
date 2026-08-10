"""Remote control of LabRecorder from Python, plus an LSL marker outlet.

LabRecorder is a standalone C++/Qt application, not a Python library. It cannot
be imported. It exposes a Remote Control Server (RCS): a plain TCP socket
(default port 22345) that accepts newline-terminated text commands.

Architecture this module assumes:

    EEG driver      --LSL-->  |
                              |  LabRecorder  -->  recording.xdf
    MarkerOutlet    --LSL-->  |       ^
                                      |
    LabRecorderRCS  ------TCP:22345---+

PsychoPy never writes the EEG data itself. It only publishes markers over LSL
and tells LabRecorder when to start and stop. Both streams share the LSL clock,
so alignment is exact at import time.

Requirements:
    pip install pylsl
    LabRecorder running with RCS enabled (RCSEnabled=1 in LabRecorder.cfg,
    or the "EnableRCS" checkbox ticked in the GUI).
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from typing import Optional, Sequence

# Placeholder tokens used by LabRecorder's filename template, mapped to the
# corresponding RCS `filename` option name.
TEMPLATE_PLACEHOLDERS = {
    "%p": "participant",
    "%s": "session",
    "%b": "task",
    "%n": "run",
    "%a": "acquisition",
    "%m": "modality",
}

DEFAULT_RCS_PORT = 22345


class LabRecorderError(RuntimeError):
    """Raised when LabRecorder cannot be reached or controlled."""


def is_rcs_available(
    host: str = "127.0.0.1",
    port: int = DEFAULT_RCS_PORT,
    timeout: float = 1.0,
) -> bool:
    """Return True if something is listening on the LabRecorder RCS port."""
    import socket

    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def launch_labrecorder(
    executable: str,
    config_file: Optional[str] = None,
    wait_for_rcs: float = 15.0,
    host: str = "127.0.0.1",
    port: int = DEFAULT_RCS_PORT,
) -> subprocess.Popen:
    """Start LabRecorder and block until its RCS port accepts connections.

    Parameters
    ----------
    executable
        Full path to LabRecorder.exe (Windows) or the LabRecorder binary.
    config_file
        Optional .cfg passed via the -c flag. Put RCSEnabled=1 in it so the
        remote control socket is live without any manual clicking.
    wait_for_rcs
        Seconds to wait for the port to open before giving up.

    Raises
    ------
    LabRecorderError
        If the executable is missing or the RCS port never opens.
    """
    import os
    import subprocess
    import time

    if not os.path.isfile(executable):
        raise LabRecorderError(f"LabRecorder executable not found: {executable}")

    command = [executable]
    if config_file is not None:
        if not os.path.isfile(config_file):
            raise LabRecorderError(f"Config file not found: {config_file}")
        command += ["-c", config_file]

    process = subprocess.Popen(command, cwd=os.path.dirname(executable) or None)

    deadline = time.time() + wait_for_rcs
    while time.time() < deadline:
        if is_rcs_available(host=host, port=port, timeout=0.5):
            return process
        if process.poll() is not None:
            raise LabRecorderError(
                f"LabRecorder exited immediately with code {process.returncode}"
            )
        time.sleep(0.5)

    process.terminate()
    raise LabRecorderError(
        f"LabRecorder started but the RCS port {port} never opened. "
        "Check that RCSEnabled=1 in the config file."
    )


class LabRecorderRCS:
    """Thin client for the LabRecorder Remote Control Server.

    The protocol is fire-and-forget: LabRecorder sends no acknowledgement for
    any command. This class therefore offers `wait_until_recording()`, which
    verifies the recording independently by watching the output file grow.

    Example
    -------
    >>> with LabRecorderRCS() as recorder:
    ...     recorder.update_streams()
    ...     recorder.select_all()
    ...     path = recorder.set_filename(
    ...         root=r"C:\\Data\\MyStudy",
    ...         template=r"sub-%p_ses-%s_task-%b_eeg.xdf",
    ...         participant="P001",
    ...         session="01",
    ...         task="videos",
    ...     )
    ...     recorder.start()
    ...     recorder.wait_until_recording(path)
    ...     # ... run the experiment ...
    ...     recorder.stop()
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = DEFAULT_RCS_PORT,
        timeout: float = 5.0,
        verbose: bool = True,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.verbose = verbose
        self._socket: Optional[socket.socket] = None
        self._expected_path: Optional[str] = None

    # -- connection lifecycle -------------------------------------------------

    def connect(self) -> "LabRecorderRCS":
        import socket

        if self._socket is not None:
            return self
        try:
            self._socket = socket.create_connection(
                (self.host, self.port), timeout=self.timeout
            )
        except OSError as error:
            raise LabRecorderError(
                f"Cannot reach LabRecorder RCS at {self.host}:{self.port}. "
                "Is LabRecorder running with RCSEnabled=1?"
            ) from error
        self._log(f"Connected to LabRecorder RCS at {self.host}:{self.port}")
        return self

    def close(self) -> None:
        if self._socket is not None:
            try:
                self._socket.close()
            finally:
                self._socket = None

    def __enter__(self) -> "LabRecorderRCS":
        return self.connect()

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    # -- low-level command sending -------------------------------------------

    def send_command(self, command: str) -> None:
        """Send a single newline-terminated command. No response is expected."""
        if self._socket is None:
            self.connect()
        payload = (command.rstrip("\n") + "\n").encode("utf-8")
        assert self._socket is not None
        try:
            self._socket.sendall(payload)
        except OSError as error:
            raise LabRecorderError(
                f"Failed to send command {command!r} to LabRecorder"
            ) from error
        self._log(f"RCS >> {command}")

    # -- high-level commands --------------------------------------------------

    def update_streams(self, settle_time: float = 2.5) -> None:
        """Refresh LabRecorder's stream list and wait for resolution.

        The GUI's Update button takes roughly two seconds to resolve streams on
        the network, so always call this before `select_all()` and give it time
        to finish. Streams created after the last update are invisible to
        `select all` until this runs.
        """
        import time

        self.send_command("update")
        time.sleep(settle_time)

    def select_all(self) -> None:
        """Select every stream currently visible in LabRecorder's list."""
        self.send_command("select all")

    def select_none(self) -> None:
        """Deselect every stream."""
        self.send_command("select none")

    def set_filename(
        self,
        root: Optional[str] = None,
        template: Optional[str] = None,
        participant: Optional[str] = None,
        session: Optional[str] = None,
        task: Optional[str] = None,
        run: Optional[str] = None,
        acquisition: Optional[str] = None,
        modality: Optional[str] = None,
    ) -> Optional[str]:
        """Configure the output path and return the path we expect to be written.

        Note that `run` (the %n placeholder) is flagged as possibly broken in
        LabRecorder's own documentation, so prefer encoding the run index in the
        `session` or `task` field if it matters.

        Avoid spaces anywhere in `root` or `template`. The RCS parser splits the
        option list on whitespace, so a path like "C:\\My Data\\" will be
        truncated silently.

        Returns
        -------
        str or None
            The resolved output path, with placeholders substituted, or None if
            no template was given. LabRecorder never overwrites: if this path
            already exists, the OLD file is renamed with an "_oldX" suffix and
            the new recording takes this name.
        """
        import os

        options: list[str] = []
        values = {
            "root": root,
            "template": template,
            "participant": participant,
            "session": session,
            "task": task,
            "run": run,
            "acquisition": acquisition,
            "modality": modality,
        }

        for key, value in values.items():
            if value is None:
                continue
            text = str(value)
            if " " in text:
                raise ValueError(
                    f"The RCS option {key!r} must not contain spaces "
                    f"(got {text!r}); the command parser splits on whitespace."
                )
            if key == "root":
                # LabRecorder's own example ends the root with a separator.
                text = os.path.normpath(text) + os.sep
            options.append("{" + f"{key}:{text}" + "}")

        if not options:
            return None

        self.send_command("filename " + " ".join(options))
        self._expected_path = self._resolve_path(root, template, values)
        if self._expected_path is not None:
            self._log(f"Expected output file: {self._expected_path}")
        return self._expected_path

    def start(self) -> None:
        """Start recording. Fire-and-forget; verify with wait_until_recording()."""
        self.send_command("start")

    def stop(self) -> None:
        """Stop recording and flush the file to disk."""
        self.send_command("stop")

    # -- verification ---------------------------------------------------------

    def wait_until_recording(
        self,
        expected_path: Optional[str] = None,
        timeout: float = 10.0,
        min_growth_bytes: int = 1,
    ) -> str:
        """Block until the output file exists and is growing.

        The RCS never acknowledges commands, so this is the only reliable way to
        confirm that a recording actually started rather than silently failing
        (for instance because no streams were selected).

        Raises
        ------
        LabRecorderError
            If the file never appears or never grows within the timeout.
        """
        import os
        import time

        path = expected_path or self._expected_path
        if path is None:
            raise ValueError(
                "No expected path known. Pass expected_path, or call "
                "set_filename() with a template first."
            )

        deadline = time.time() + timeout
        while time.time() < deadline:
            if os.path.exists(path):
                break
            time.sleep(0.2)
        else:
            raise LabRecorderError(
                f"Recording file never appeared at {path}. Common causes: no "
                "streams selected (did you call update_streams() then "
                "select_all()?), or the root directory is not writable."
            )

        initial_size = os.path.getsize(path)
        while time.time() < deadline:
            time.sleep(0.5)
            if os.path.getsize(path) - initial_size >= min_growth_bytes:
                self._log(f"Recording confirmed: {path} is growing.")
                return path

        raise LabRecorderError(
            f"File {path} exists but is not growing. LabRecorder is probably "
            "recording zero streams."
        )

    # -- helpers --------------------------------------------------------------

    @staticmethod
    def _resolve_path(
        root: Optional[str],
        template: Optional[str],
        values: dict,
    ) -> Optional[str]:
        """Substitute %-placeholders in the template to predict the output path."""
        import os

        if template is None:
            return None
        resolved = template
        for placeholder, option_name in TEMPLATE_PLACEHOLDERS.items():
            value = values.get(option_name)
            if value is not None:
                resolved = resolved.replace(placeholder, str(value))
        if root is None:
            return resolved
        return os.path.join(os.path.normpath(root), resolved)

    def _log(self, message: str) -> None:
        if self.verbose:
            print(f"[LabRecorderRCS] {message}")


class MarkerOutlet:
    """An LSL outlet that timestamps experiment events in the LSL clock domain.

    Markers pushed here are picked up by LabRecorder and stored in the same XDF
    file as the EEG, already aligned. This replaces writing event codes into the
    PsychoPy CSV, which lives in a different clock domain and cannot be aligned
    afterwards.

    The outlet must exist BEFORE LabRecorder runs `update` + `select all`,
    otherwise the marker stream will not be included in the recording.
    """

    def __init__(
        self,
        name: str = "PsychoPyMarkers",
        source_id: str = "psychopy_markers_v1",
        stream_type: str = "Markers",
    ) -> None:
        import pylsl

        self.name = name
        info = pylsl.StreamInfo(
            name=name,
            type=stream_type,
            channel_count=1,
            nominal_srate=pylsl.IRREGULAR_RATE,
            channel_format=pylsl.cf_string,
            source_id=source_id,
        )
        self.outlet = pylsl.StreamOutlet(info)
        self.pushed_count = 0

    def push(self, label: str, timestamp: Optional[float] = None) -> float:
        """Push one marker and return the LSL timestamp it was stamped with.

        Pass an explicit timestamp (from pylsl.local_clock()) when the event
        happened earlier than this call, for example a stimulus onset captured
        on a window flip.
        """
        import pylsl

        stamp = pylsl.local_clock() if timestamp is None else timestamp
        self.outlet.push_sample([str(label)], stamp)
        self.pushed_count += 1
        return stamp

    def wait_for_consumer(self, timeout: float = 10.0) -> bool:
        """Return True once LabRecorder (or any consumer) has subscribed.

        Use this as a guard before starting the experiment: if no consumer is
        attached, the markers are going nowhere and the run is wasted.
        """
        import time

        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.outlet.have_consumers():
                return True
            time.sleep(0.2)
        return False

    def close(self) -> None:
        """Release the outlet. Do this only after LabRecorder has stopped."""
        self.outlet = None


def wait_for_stream(
    stream_type: str = "EEG",
    timeout: float = 10.0,
) -> bool:
    """Return True if at least one LSL stream of the given type is on the network.

    Call this before starting a recording so the experiment aborts early instead
    of producing an XDF with no EEG in it.
    """
    import time

    import pylsl

    deadline = time.time() + timeout
    while time.time() < deadline:
        streams = pylsl.resolve_streams(wait_time=1.0)
        if any(stream.type() == stream_type for stream in streams):
            return True
    return False


def describe_available_streams(wait_time: float = 2.0) -> Sequence[dict]:
    """List every LSL stream on the network, for sanity-checking the setup."""
    import pylsl

    streams = pylsl.resolve_streams(wait_time=wait_time)
    described = []
    for stream in streams:
        described.append(
            {
                "name": stream.name(),
                "type": stream.type(),
                "channel_count": stream.channel_count(),
                "nominal_srate": stream.nominal_srate(),
                "source_id": stream.source_id(),
                "hostname": stream.hostname(),
            }
        )
    return described


if __name__ == "__main__":
    # Quick diagnostic: what is visible on the network, and is LabRecorder up?
    print("LSL streams currently visible:")
    for stream in describe_available_streams():
        print(f"  {stream}")

    print(
        f"\nLabRecorder RCS reachable: "
        f"{is_rcs_available()}  (port {DEFAULT_RCS_PORT})"
    )