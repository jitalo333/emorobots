# emorobots

PC-side software for an EEG experiment in which a robot presents emotional
stimuli to a human subject. It orchestrates the experiment timeline, logs every
event with reliable timestamps, and lets the researcher monitor signal quality
live.

The full design — architecture, wire protocol, state machines and phase plan —
lives in [CLAUDE.md](CLAUDE.md).

## Status

Phases **P0** (time domain, wire protocol, transports) and **P1** (robot
simulator) are complete.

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

Nothing here needs an EEG cap, a robot, or LabRecorder.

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
