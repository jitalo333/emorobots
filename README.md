# emorobots

PC-side software for an EEG experiment in which a robot presents emotional
stimuli to a human subject. It orchestrates the experiment timeline, logs every
event with reliable timestamps, and lets the researcher monitor signal quality
live.

The full design — architecture, wire protocol, state machines and phase plan —
lives in [CLAUDE.md](CLAUDE.md).

## Status

Phase **P0** is complete: the time domain, the wire protocol, and the transports.

| Module | Role |
|---|---|
| `core/clock.py` | Single time source, `pylsl.local_clock()` with a `perf_counter` fallback, and the `clock_source` string that lands in session metadata |
| `core/messages.py` | The v1 envelope: frozen `Command` / `Event` / `UnknownMessage`, encode, decode, handshake version check |
| `core/transport/base.py` | `Transport` protocol, `Stamped`, and the arrival-timestamp guarantee |
| `core/transport/tcp_json.py` | Newline-delimited JSON over TCP, both roles, with client reconnection |
| `core/transport/loopback.py` | In-process pair for tests and hardware-free runs |

Nothing here needs an EEG cap, a robot, or LabRecorder.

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
environment rather than on a system Python.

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
```
