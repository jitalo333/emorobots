# emorobots

PC-side software for an EEG experiment in which a robot presents emotional
stimuli to a human subject. It orchestrates the experiment timeline, logs every
event with reliable timestamps, and lets the researcher monitor signal quality
live.

The full design — architecture, wire protocol, state machines and phase plan —
lives in [CLAUDE.md](CLAUDE.md).

**Building the robot?** Start with [docs/protocol.md](docs/protocol.md), which
is the contract, and
[notebooks/tutorial_sim_robot.ipynb](notebooks/tutorial_sim_robot.ipynb), which
is that contract running against our simulator. Neither needs EEG hardware, and
between them they should mean you never have to read `src/`.

## Status

Phases **P0** (time domain, wire protocol, transports), **P1** (robot
simulator), **P2** (FSM engine, event log, markers, headless runner), **P3a**
(live LSL marker outlet, LabRecorder control, recorder thread), **P3b**
(reading a session back) and **P4** (the researcher's window and the input
layer) are complete. P3a and P3b were verified against the real cap. Next is
**P5** — the abort path against a silent robot, reconnection, RTT logging and
`docs/protocol.md` — see "Next task" in [CLAUDE.md](CLAUDE.md).

| Module | Role |
|---|---|
| `core/clock.py` | Single time source, `pylsl.local_clock()` with a `perf_counter` fallback, and the `clock_source` string that lands in session metadata |
| `core/messages.py` | The v1 envelope: frozen `Command` / `Event` / `UnknownMessage`, encode, decode, handshake version check |
| `core/transport/base.py` | `Transport` protocol, `Stamped`, and the arrival-timestamp guarantee |
| `core/transport/tcp_json.py` | Newline-delimited JSON over TCP, both roles, with client reconnection |
| `core/transport/loopback.py` | In-process pair for tests and hardware-free runs |
| `robot/playlist.py` | Trial durations and the seeded milestone schedule |
| `robot/behavior.py` | The LISTENING/PLAYING machine, as pure logic |
| `robot/simulator.py` | TCP server, playback loop, link fault injection, console |
| `core/state_machine.py` | The table-driven engine: soft warnings only, never a timeout that changes state |
| `core/event_log.py` | `events.jsonl` / `events.csv`, and the marker sink interface |
| `experiment/protocol_def.py` | This study, as one declarative transition table |
| `experiment/runner.py` | Headless composition root, drain loop and CLI |
| `acquisition/lsl_discovery.py` | Resolve streams **by name**; more than one match raises |
| `acquisition/marker_outlet.py` | The live `pylsl.StreamOutlet` behind the marker sink |
| `acquisition/labrecorder.py` | The RCS client: split deadlines, confirmed flush, no acknowledgements to trust |
| `acquisition/recorder_service.py` | The recorder thread, and the gate that refuses a session whose markers are not confirmed to be recorded |
| `acquisition/xdf_io.py` | Reading an XDF back: completeness, marker-locked epochs |
| `acquisition/session_report.py` | Reconciling `events.jsonl` against the XDF marker stream |
| `inputs/key_map.py` | The key table, the keypad gate and the abort window — no Qt, so it is unit-tested |
| `ui/eeg_view.py` | The scrolling viewer: fixed gain in µV by default, per-channel RMS readout |
| `ui/status_panel.py` | State, trial, last event, latency, recording, focus and loop jitter — legible across a room |
| `ui/main_window.py` | The 5 ms drain timer, the 30 ms viewer timer, and the window whose close is an abort |

Everything except `acquisition/` runs with no EEG cap, no robot and no
LabRecorder. `--no-lsl` keeps a whole session on that path.

A real recording is gated: unless the marker outlet resolves on the network
*and* LabRecorder actually subscribes to it, the session is **refused** rather
than started. An XDF with clean EEG and no markers looks healthy until somebody
tries to epoch it, and by then there is nothing to recover.

```bash
python scripts/check_acquisition.py          # run the gate alone; exit 3 = refused
python scripts/list_lsl_streams.py           # find the cap's exact stream name
python scripts/synthetic_eeg.py              # a stand-in stream, for development only
```

## Running a session

Two terminals, robot first. It is the server; the runner is the client.

```bash
python scripts/run_robot_sim.py
```

```bash
python scripts/run_experiment_gui.py
```

SPACE advances, the subject's numeric keypad 1/2/3 are the three valences, and
ESC twice inside two seconds aborts. Closing the window is an abort too: the
session stops properly and the window closes once the recording has flushed.

`scripts/run_experiment.py` is the same session with no window, which is what
CI and a smoke test use.

## Running the robot simulator

In its own terminal. It listens and waits; it never connects outwards.

```bash
python scripts/run_robot_sim.py
```

In a second terminal, drive it by hand and watch the events come back:

```bash
python scripts/poke_robot.py
```

`poke_robot` reads stdin, so a session can be scripted by piping a file of
commands into it. Type `help` for the command list.

To rehearse the PC's soft-timeout and stall handling, give the link some
character — dropped events, delay, and jitter:

```bash
python scripts/run_robot_sim.py --latency-ms 60 --jitter-ms 20 --drop-rate 0.2
```

`READY` and `ABORTED` are never dropped: losing the handshake would look like a
broken robot rather than a lossy link, and losing the abort acknowledgement
would hide the one reply a researcher needs to trust the abort path.

## Setup

Work in the `emorobots` Conda environment (Python 3.11.15).

```bash
conda activate emorobots
```

```bash
pip install -r requirements.txt
```

`core/` itself has no third-party dependencies, and a test enforces that. The
pinned packages are for the acquisition and GUI phases, plus the dev tooling.

Python 3.11 is the contract, not just what happens to be installed: newer
interpreters are more permissive in places, so run the suite in this
environment rather than on a system Python. Importing the package raises
`UnsupportedPythonError` on anything else. Because `conda activate` is a silent
no-op in a non-interactive shell, invoke the environment's interpreter by full
path there — see [docs/setup-windows.md](docs/setup-windows.md) for the path on
the current development machine.

## Running the checks

```bash
python -m pytest
```

```bash
python -m ruff check . ; python -m mypy
```

With `pylsl` installed, `core.clock` resolves to `pylsl.local_clock` and the
suite exercises the real LSL time domain. Without it, the suite still passes on
the `perf_counter` fallback and one test skips.

## Layout

```
src/emorobots/    the package (see CLAUDE.md for the full tree)
prototypes/       the four original scripts, kept verbatim as the refactor reference
tests/            pytest suite; helpers.py holds shared test utilities
docs/             decision record and machine-specific setup
```

`CLAUDE.md` is the specification and holds only what code must not violate.
[docs/decisions.md](docs/decisions.md) holds the reasoning behind those rules,
and [docs/setup-windows.md](docs/setup-windows.md) the machine-specific setup.
