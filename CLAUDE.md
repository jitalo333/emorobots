# emorobots — EEG acquisition with robot-driven stimulation

## Context

This repository contains the PC-side software for a research experiment. A robot
presents emotional stimuli to a human subject while EEG is recorded. This
software is responsible for orchestrating the experiment timeline, logging every
event with reliable timestamps, and letting the researcher monitor signal quality
live.

The real robot is not available yet, so this repository also contains a robot
simulator that speaks the exact same wire protocol the real robot will speak.

Four prototype scripts in `prototypes/` must be refactored into this
architecture:

- `labrecorder_rcs.py` — LabRecorder remote control over TCP, plus an LSL marker outlet.
- `live_eeg_viewer.py` — pyqtgraph scrolling multi-channel viewer fed by an LSL inlet.
- `test_eeg1.py` — XDF loading, completeness report, marker-locked epoching.
- `record_and_plot.py` — end-to-end demo tying the two together.

## Hard requirements

1. **Two independent processes.** `experiment_runner` and `robot_simulator` are
   launched in separate terminals. They share no Python imports beyond the
   protocol layer. Replacing the simulator with the real robot must require zero
   changes anywhere in `experiment/`, `core/`, `ui/`, or `acquisition/`.
2. **Modular and experiment-agnostic.** The FSM engine, transport, event log,
   marker layer, and GUI encode nothing specific to this experiment. The concrete
   experiment lives in a single declarative transition table.
3. **Strict dependency direction.** `core/` imports nothing from `experiment/`,
   `ui/`, `robot/`, or `acquisition/`. Enforce this. Call it out if a task would
   violate it.
4. **All code in English** — identifiers, comments, docstrings, log messages,
   error strings, CLI help, GUI labels. No exceptions, regardless of the language
   of the conversation.
5. **Developable without hardware.** A `LoopbackTransport` and a `--no-lsl` mode
   must allow a full simulated session to run in CI, with no EEG cap and no robot.
6. **Timestamps are sacred.** Every inbound message is stamped with
   `pylsl.local_clock()` in the receiving thread, before being queued — never
   after the state machine dequeues it.

## Resolved design decisions

These are settled. Do not re-litigate them; ask only if a task makes one
genuinely impossible.

| Decision | Choice |
|---|---|
| Transport | TCP with newline-delimited JSON. Robot is the **server**, runner is the **client**. `LoopbackTransport` exists for tests only. No stdio backend. |
| GUI toolkit | **PySide6** (Qt6, LGPL). Migrate the pyqtgraph viewer accordingly. |
| Subject responses | Three valences: **positive / neutral / negative**. |
| Researcher controls | **Advance** and **abort** only. No retry, no skip, no repeat. |
| Extra modalities | None. No robot video or audio streams. EEG + markers only. |
| Stimulus milestones | **Variable count, robot-driven.** The PC never assumes how many arrive, or that any arrive at all. |

### Consequence 1 — timeouts are soft, not hard

Because the researcher can only advance or abort, there is no recovery action to
offer on a timeout. Therefore a timeout must **never** change the FSM state.

Instead, each `AWAITING_*` state carries a `warn_after_s` threshold. When it
elapses:

- emit a `STATE_WAIT_WARNING` event to the log and the LSL marker stream,
- turn the status panel red with the state name and elapsed time,
- keep waiting.

The researcher decides whether to abort. The EEG recording keeps running
throughout. A stalled trial is recoverable in analysis; a truncated recording is
not.

### Consequence 2 — `STIMULUS_RUNNING` is a pure listening state

With a variable, robot-driven milestone count, the PC cannot validate anything
about milestones. Rules:

- `milestone_name` is an **opaque string**. Log it verbatim, never parse or
  validate it against an expected set.
- Milestones do not reset any timer and do not affect state.
- `STIMULUS_RUNNING` has only a `warn_after_s` based on
  `max_expected_stimulus_duration_s` from config, purely as a stall alarm.
- The simulator must emit a **random (seeded) number** of milestones per trial,
  including sometimes zero, so this path is genuinely exercised.

### Consequence 3 — numpad modifier gives partial device separation for free

The subject's keypad and the researcher's keyboard are indistinguishable to the
OS, but Qt reports `KeypadModifier` on numeric-keypad keys. Use that:

- Subject: numpad `1` / `2` / `3`, **only** when `KeypadModifier` is set.
- Researcher: `SPACE` (advance) and `ESC` (abort), which have no keypad variant.

This makes accidental cross-talk essentially impossible without any extra
dependency. Keep the mapping in config so it can be changed.

`ESC` must be pressed **twice within 2 seconds** to abort. A single press shows a
confirmation banner that clears after the timeout.

## Wire protocol

Newline-delimited JSON, UTF-8, one object per line.

```json
{"v": 1, "id": "a3f1c2...", "kind": "command", "name": "START_STIMULUS",
 "sender": "pc", "sender_time": 1234.5678,
 "in_reply_to": null, "payload": {"trial_index": 3}}
```

Commands (PC → robot):

| Name | Payload | Expected event |
|---|---|---|
| `HELLO` | `{protocol_version}` | `READY` |
| `SHOW_INSTRUCTION` | `{instruction_id}` | `INSTRUCTION_SHOWN` |
| `START_STIMULUS` | `{trial_index}` | `STIMULUS_STARTED` |
| `SHOW_BLANK` | `{}` | `BLANK_SHOWN` |
| `ABORT` | `{reason}` | `ABORTED` |
| `PING` | `{ping_id}` | `PONG` |

Events (robot → PC):

| Name | Payload |
|---|---|
| `READY` | `{protocol_version, robot_id}` |
| `INSTRUCTION_SHOWN` | `{instruction_id}` |
| `STIMULUS_STARTED` | `{trial_index}` |
| `STIMULUS_MILESTONE` | `{trial_index, milestone_name}` |
| `STIMULUS_ENDED` | `{trial_index, is_last}` |
| `BLANK_SHOWN` | `{}` |
| `ABORTED` | `{reason}` |
| `ERROR` | `{code, message}` |

Rules:

- Every command carries `id`; the corresponding event carries `in_reply_to`.
- `protocol_version` is checked during the `HELLO`/`READY` handshake. A mismatch
  fails immediately with a clear message rather than misbehaving mid-session.
- Unknown message names decode to `UnknownMessage` and are logged, not raised.
  Forward compatibility matters more than strictness here.
- The robot is authoritative on `is_last`. The PC compares it against its own
  expected trial count and logs a `TRIAL_COUNT_MISMATCH` warning on disagreement,
  but does **not** abort.

## Experiment state machine (PC)

```
IDLE
 └─ researcher ADVANCE ──> send SHOW_INSTRUCTION ──────> AWAITING_INSTRUCTION_ACK
AWAITING_INSTRUCTION_ACK
 └─ event INSTRUCTION_SHOWN ──────────────────────────> AWAITING_SUBJECT_READY
AWAITING_SUBJECT_READY
 └─ any subject key ──> log ──> start recording ──────> STARTING_RECORDING
STARTING_RECORDING
 └─ recording confirmed ──> send START_STIMULUS(0) ───> AWAITING_STIMULUS_START
AWAITING_STIMULUS_START
 └─ event STIMULUS_STARTED ───────────────────────────> STIMULUS_RUNNING
STIMULUS_RUNNING
 ├─ event STIMULUS_MILESTONE ──> log ──> (stay)
 └─ event STIMULUS_ENDED ──> log ─────────────────────> AWAITING_RATING
AWAITING_RATING
 ├─ subject key, is_last = true  ─────────────────────> FINISHING
 └─ subject key, is_last = false ──> send SHOW_BLANK ─> INTER_TRIAL
INTER_TRIAL
 └─ researcher ADVANCE ──> send START_STIMULUS(n+1) ──> AWAITING_STIMULUS_START
FINISHING
 └─ stop recording ──> flush ──> write metadata ──────> DONE
```

Global transition from any state: researcher `ABORT` (double `ESC`) →
`ABORTING` → send `ABORT` to robot, stop recording cleanly, mark
`SESSION_ABORTED`, close files → `DONE`.

Note that `AWAITING_SUBJECT_READY` accepts any of the three valence keys as a
simple acknowledgement. Log which one was pressed anyway — it costs nothing and
may be informative.

## Robot state machine (simulator, and the real robot later)

```
LISTENING
 ├─ SHOW_INSTRUCTION ──> delay ──> emit INSTRUCTION_SHOWN ──> LISTENING
 ├─ SHOW_BLANK       ──> emit BLANK_SHOWN ─────────────────> LISTENING
 └─ START_STIMULUS   ──> emit STIMULUS_STARTED ────────────> PLAYING
PLAYING
 ├─ milestone offset reached ──> emit STIMULUS_MILESTONE ──> (stay)
 ├─ total duration reached ──> emit STIMULUS_ENDED(is_last) ──> LISTENING
 └─ ABORT ──> emit ABORTED ────────────────────────────────> LISTENING
```

Playback is a loop of short sleeps checked against a milestone schedule, never a
single monolithic `sleep(duration)`, so `ABORT` is responsive within 50 ms.

## Repository layout

```
emorobots/
├── pyproject.toml
├── CLAUDE.md
├── README.md
├── config/
│   ├── experiment.yaml       # trials, warn thresholds, key map, output paths
│   ├── playlist.yaml         # per-stimulus duration and milestone generation
│   └── transport.yaml        # host, port, backend
├── prototypes/               # the four original scripts, kept for reference
├── src/emorobots/
│   ├── core/
│   │   ├── clock.py
│   │   ├── messages.py
│   │   ├── event_bus.py
│   │   ├── state_machine.py
│   │   ├── event_log.py
│   │   ├── markers.py
│   │   └── transport/
│   │       ├── base.py
│   │       ├── tcp_json.py
│   │       └── loopback.py
│   ├── inputs/
│   │   ├── key_map.py
│   │   └── qt_key_source.py
│   ├── acquisition/
│   │   ├── lsl_discovery.py
│   │   ├── labrecorder.py
│   │   ├── xdf_io.py
│   │   └── recorder_service.py
│   ├── ui/
│   │   ├── eeg_view.py
│   │   ├── status_panel.py
│   │   ├── event_console.py
│   │   └── main_window.py
│   ├── experiment/
│   │   ├── protocol_def.py
│   │   ├── actions.py
│   │   └── runner.py
│   └── robot/
│       ├── simulator.py
│       ├── behavior.py
│       └── playlist.py
├── scripts/
│   ├── run_experiment.py
│   ├── run_robot_sim.py
│   ├── poke_robot.py
│   └── inspect_session.py
└── tests/
```

## Concurrency model

- One reader thread per transport. It stamps `local_clock()` on arrival and
  pushes to a `queue.Queue`.
- Qt key events push to the same queue.
- A 5 ms `QTimer` in the Qt thread drains the queue and steps the FSM.
- The EEG viewer keeps its own independent 30 ms timer.

The FSM therefore runs single-threaded with no locks. Instrument the drain loop
with a jitter counter and surface it in the status panel.

## PySide6 migration notes

The prototype viewer targets PyQt5. When porting:

- Set `os.environ.setdefault("PYQTGRAPH_QT_LIB", "PySide6")` before importing
  `pyqtgraph`, and import Qt classes directly from `PySide6`, not from
  `pyqtgraph.Qt`.
- `pyqtSignal` / `pyqtSlot` become `Signal` / `Slot`.
- `app.exec_()` becomes `app.exec()`.
- Qt6 enums are scoped: `Qt.Key.Key_Space`, `Qt.FocusPolicy.StrongFocus`,
  `Qt.KeyboardModifier.KeypadModifier`.
- `live_eeg_viewer.py` has module-level configuration constants. The refactored
  `EEGView` widget must take a config object instead.

## Data outputs

Per session, under `OUTPUT_ROOT/<session_id>/`:

| File | Contents |
|---|---|
| `session.xdf` | EEG + marker stream, written by LabRecorder |
| `events.jsonl` | Every event with full payload, LSL timestamp, and origin timestamp |
| `events.csv` | Flat view for quick analysis |
| `session_metadata.json` | subject id, resolved config + hash, git commit, LSL stream info, measured RTT, protocol version |
| `runner.log` | Technical log |

`events.jsonl` is deliberately redundant with the XDF: if LabRecorder fails, the
session timeline is still reconstructible.

LSL markers are compact JSON strings, e.g. `{"e":"STIM_START","t":3}`, encoded
and decoded by `core/markers.py::MarkerCodec`. `epoch_around_markers` must filter
on decoded fields rather than `str.startswith`.

`OUTPUT_ROOT` must be validated at startup to contain no whitespace, with an
error message explaining the LabRecorder RCS limitation (its `filename` command
is whitespace-split plain text).

## Coding standards

- Python 3.11+, `from __future__ import annotations`, type hints on all public
  functions.
- Imports at module top, grouped stdlib / third-party / local, alphabetized.
- Frozen dataclasses for messages and config. No bare dicts cross module
  boundaries.
- `logging` everywhere; bare `print` only in CLI entry points.
- Every module has a docstring stating its role and its dependency constraints.
- `ruff` and `mypy` clean.
- `pytest`. Every `core/` module has unit tests. One end-to-end integration test
  over `LoopbackTransport` asserting the full event sequence against a golden file.
- No `time.sleep()` in library code — only in the simulator playback loop and CLI
  entry points.

## Working style

- Work one phase at a time. Do not scaffold the whole repository at once.
- Run the tests at the end of each phase and show the output.
- Ask before implementing anything ambiguous. Never guess at experiment semantics.
- Flag every timing-sensitive assumption explicitly.

## Commit policy

- Commit after every change, no matter how small. Never batch unrelated changes
  into one commit, and never leave a change uncommitted at the end of a turn.
- Commit message length scales with the significance of the change:
  - **Simple change** (formatting, a small fix, a docstring, a config tweak):
    one short line, imperative mood. E.g. `Fix off-by-one in milestone offset check`.
  - **Significant change** (a new module, a new state, a change to the wire
    protocol, anything touching `core/`, anything affecting the dependency
    direction rule): a full message — a one-line summary, a blank line, then a
    body explaining what changed, why, and any consequence for other modules
    or for me to be aware of (e.g. a config key that now needs to be set, a
    behavior change in the FSM, a test that was intentionally left failing).
- When unsure whether a change is simple or significant, treat it as
  significant — a short explanation costs little, a missing one costs a lot
  when reconstructing history later.
- Never commit `requirements.txt`-adjacent changes silently — call out in the
  message which package was added or pinned and why.

## Dependencies

- Maintain a `requirements.txt` at the repository root, updated in the same
  commit as any change that introduces or removes a dependency. Pin exact
  versions once a version has been tested and works (`==`), not loose bounds.
- Keep it grouped with comments by concern (transport / LSL & acquisition / GUI
  / dev & test), so it stays legible as the project grows.

## Phase plan

| Phase | Deliverable | Needs hardware |
|---|---|---|
| P0 | `core/messages.py`, `core/clock.py`, `core/transport/` (tcp + loopback), tests | No |
| P1 | `robot/` + `scripts/run_robot_sim.py` + `scripts/poke_robot.py` | No |
| P2 | `core/state_machine.py`, `core/event_log.py`, `experiment/`, headless runner, integration test | No |
| P3 | `acquisition/` refactor + `recorder_service.py` + `inspect_session.py` | Yes (LSL) |
| P4 | `ui/` on PySide6 + `inputs/` | Yes |
| P5 | Soft-timeout warnings, abort path, reconnection, RTT logging, README + `docs/protocol.md` | Partial |
| P6 | Swap simulator for the real robot | Yes |

## First task

Read the four scripts in `prototypes/` and report:

1. what you plan to keep essentially verbatim,
2. what you plan to refactor and why,
3. any problem you see in the architecture above.

Do not write code yet.
