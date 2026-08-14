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

## Development environment

All work runs in a Conda environment named **`emorobots`**, on **Python 3.11**.

**Python 3.11 is the contract, not merely what happens to be installed.** Newer
interpreters are more permissive and will hide real failures: P0's suite passed
completely on 3.13 while `core/messages.py` could not be imported at all on
3.11, because 3.11's `dataclasses` rejects an unhashable default and 3.13 does
not. Run `pytest`, `ruff` and `mypy` in this environment before calling a phase
done.

The contract is enforced in two places, so a wrong interpreter fails loudly
rather than passing a suite it should not:

- `pyproject.toml` declares `requires-python = ">=3.11,<3.12"`, which stops an
  install onto the wrong interpreter.
- `emorobots/_interpreter.py` re-checks at import time and raises
  `UnsupportedPythonError`, which stops a *run* on the wrong interpreter even
  when the package was never installed — the case `pythonpath = ["src"]` makes
  easy to hit.

**Invoke the environment's interpreter by its full path.** In a non-interactive
shell `conda activate emorobots` silently does nothing and `python` still
resolves to the system interpreter, so activation cannot be relied on from
scripts, CI, or an agent session. The path is machine-specific and therefore
lives in [docs/setup-windows.md](docs/setup-windows.md), not in this file.

`pytest` is configured with `pythonpath = ["src", "tests"]`, so the suite runs
from a clone with no editable install, and test modules can import
`tests/helpers.py` directly.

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
   violate it. `tests/test_architecture.py` checks it mechanically by parsing
   every `core/` module's imports, along with the rule that `core/` must import
   no third-party package at module level. Extend that test rather than
   replacing it.
4. **All code in English** — identifiers, comments, docstrings, log messages,
   error strings, CLI help, GUI labels. No exceptions, regardless of the language
   of the conversation.
5. **Developable without hardware.** A `LoopbackTransport` and a `--no-lsl` mode
   must allow a full simulated session to run in CI, with no EEG cap and no robot.
6. **Timestamps are sacred.** Every inbound message is stamped with
   `pylsl.local_clock()` in the receiving thread, before being queued — never
   after the state machine dequeues it.

   Arrival stamps are monotonically **non-decreasing, not strictly
   increasing**. One `recv()` can carry several complete lines, and every
   message in that chunk shares the chunk's stamp; the same holds for anything
   else that enqueues a burst. Two events with identical timestamps are normal
   traffic, not a bug and not a duplicate. Therefore:

   - **Never deduplicate events or markers by timestamp**, anywhere,
     regardless of how convincing a same-stamp pair looks. Identity is the
     message `id`, not the time.
   - **Any time-ordering must use a stable sort**, so equal stamps preserve
     arrival order. An unstable sort would silently reorder a burst, and the
     resulting event log would be wrong in a way nothing detects.

   This first bites in **P3**, where `inspect_session.py` compares the event
   count in `events.jsonl` against the marker count in the XDF. A burst of
   same-stamp markers must reconcile as N events, not as one.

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

### Consequence 4 — the abort path must not depend on the robot

**THE PC'S ABORT PATH MUST NOT DEPEND ON THE ROBOT'S CONFIRMATION.** Double
`ESC` stops the recording, marks `SESSION_ABORTED` and closes the files whether
or not `ABORTED` ever arrives. The PC sends `ABORT` and continues; it does not
block on the reply, does not hold a file open pending one, and has no state that
only a reply can leave.

A late `ABORTED` is logged as a **delayed confirmation** — an ordinary event
carrying its own arrival timestamp, written after the session was already
closed. It is never a precondition. Neither is its absence a failure: a session
aborted against a silent robot is complete, not truncated.

The reasoning is the failure mode the abort exists for. A researcher aborts
because something has gone wrong, and "the robot stopped answering" is among the
likeliest things to have gone wrong. An abort that waits on the robot is broken
in precisely the case it was written for, and the cost of that bug is the whole
recording.

This path is **not exercised by the simulator**: `--drop-rate` deliberately never
drops `ABORTED`, so every simulated abort gets its confirmation. It therefore
needs an explicit test in **P5** — abort with the robot silent, and with the
robot gone — asserting that the recording was stopped, `SESSION_ABORTED` was
marked, and the files were closed regardless.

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
| `PONG` | `{ping_id}` |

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
`SESSION_ABORTED`, close files → `DONE`. `ABORTING → DONE` is driven by the
recorder's own teardown, never by the robot's `ABORTED`; see Consequence 4.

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
 └─ total duration reached ──> emit STIMULUS_ENDED(is_last) ──> LISTENING

From ANY state:
 ├─ HELLO ──> emit READY ──────────────────────────────────> (stay)
 ├─ PING  ──> emit PONG ───────────────────────────────────> (stay)
 ├─ ABORT ──> discard schedule ──> emit ABORTED ───────────> LISTENING
 └─ any other command invalid here ──> emit ERROR ─────────> (stay)
```

`HELLO`, `PING` and `ABORT` are valid in **every** state, not only where a
per-state row would put them. `ABORT` in particular **discards** the remaining
playback schedule rather than pausing it, so no `STIMULUS_ENDED` can follow an
`ABORTED` — that would tell the PC a trial completed which the researcher
actually stopped. A command that is invalid in the current state produces an
`ERROR` event and leaves playback untouched; it never changes state.

Playback is a loop of short sleeps checked against a milestone schedule, never a
single monolithic `sleep(duration)`, so `ABORT` is responsive within 50 ms.

## Repository layout

```
emorobots/
├── pyproject.toml
├── CLAUDE.md
├── README.md
├── config/
│   ├── acquisition.yaml      # stream names, RCS endpoint, gate timeouts
│   ├── *.local.yaml          # per-machine overrides, gitignored; templates
│   │                         # are versioned as *.local.yaml.example
│   ├── experiment.yaml       # trials, warn thresholds, key map, output paths
│   ├── playlist.yaml         # per-stimulus duration and milestone generation
│   ├── transport.yaml        # host, port, backend
│   └── ui.yaml               # window, font sizes, viewer scale and thresholds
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
│   │   ├── key_map.py        # pure: the key table, the abort window
│   │   └── qt_key_source.py  # Qt: QKeyEvent -> PhysicalKey, and nothing else
│   ├── acquisition/
│   │   ├── config.py
│   │   ├── lsl_discovery.py
│   │   ├── marker_outlet.py
│   │   ├── labrecorder.py
│   │   ├── xdf_io.py
│   │   ├── session_report.py    # events.jsonl vs the XDF marker stream
│   │   └── recorder_service.py
│   ├── ui/
│   │   ├── config.py            # pure: window, fonts, viewer settings
│   │   ├── eeg_buffer.py        # pure: the scrolling window and its statistics
│   │   ├── metrics.py           # pure: the drain-loop and frame meters
│   │   ├── session_bridge.py    # pure: bus tee, reply latency, StatusSnapshot
│   │   ├── eeg_view.py
│   │   ├── status_panel.py
│   │   ├── event_console.py
│   │   └── main_window.py
│   ├── experiment/
│   │   ├── config.py
│   │   ├── protocol_def.py
│   │   ├── actions.py
│   │   └── runner.py
│   └── robot/
│       ├── simulator.py
│       ├── behavior.py
│       └── playlist.py
├── scripts/
│   ├── run_experiment.py     # headless composition root: the one place that
│   │                         # may import both experiment/ and acquisition/
│   ├── run_experiment_gui.py # GUI composition root: adds ui/ and inputs/
│   ├── run_robot_sim.py
│   ├── poke_robot.py
│   ├── check_acquisition.py  # the startup gate alone, no robot involved
│   ├── list_lsl_streams.py
│   ├── synthetic_eeg.py      # development aid, never evidence
│   └── inspect_session.py
└── tests/
```

That is the target, and as of P4 all of it exists: `core/`, `experiment/`,
`robot/`, `acquisition/`, `ui/`, `inputs/`, every script, all five config
files, and `tests/`, which also holds `helpers.py` for shared test utilities
and `golden/` for golden files.

`ui/` and `inputs/` each carry more modules than this listing originally
planned, and the extra ones are the testability split: the modules marked
*pure* above hold the logic and are unit-tested in CI, while the widgets hold
only layout and rendering. That division is a rule, not an accident of how the
files were written — see the `ui/` invariants below.

## Concurrency model

Threads, and only these threads:

1. **Transport reader thread.** Stamps `local_clock()` on arrival, before
   queueing, and pushes to a shared `queue.Queue`.
2. **Recorder worker thread**, owned by `acquisition/recorder_service.py`. Every
   blocking, hardware-facing LabRecorder operation lives here — the `update`
   settle wait, `wait_until_recording`, `wait_for_consumer`, the flush wait on
   stop, and the periodic file-growth health check. It posts timestamped
   `RECORDING_CONFIRMED` / `RECORDING_FAILED` / `RECORDING_STALLED` messages onto
   the same queue, which the FSM consumes like any other event.
3. **Qt main thread.** Key events push to the same queue. A 5 ms `QTimer` drains
   the queue and steps the FSM. The EEG viewer runs on its own independent 30 ms
   timer.

The FSM therefore runs single-threaded with no locks, and never blocks. A
multi-second blocking call on the 5 ms drain timer would freeze the GUI and stall
event processing — that is why thread 2 exists and why no acquisition call may
be made synchronously from the FSM.

Instrument the drain loop with a jitter counter and surface it in the status panel.

**Marker emission is single-writer.** Only the FSM thread pushes to the LSL
marker outlet. `pylsl` outlets give no ordering guarantee across concurrent
writers, and out-of-order markers in the XDF would be silently wrong rather than
loudly broken. If any other thread needs a marker emitted, it enqueues an event
and lets the FSM emit it.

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
  `EEGView` widget must take a config object and an injected inlet instead;
  stream resolution stays in `acquisition/lsl_discovery.py`.

### Viewer display mode — fixed gain is the default

The prototype z-scores each channel over the scrolling window, every frame. That
is the wrong default for this widget's actual job.

The viewer exists so the researcher can spot railing, DC drift, impedance
problems, and dead channels. Per-window normalization destroys exactly those
signals: a dead channel is amplified to look like a healthy one, absolute
amplitude is discarded, and the baseline visibly breathes as artifacts enter and
leave the window. A quality monitor that hides quality problems is worse than no
monitor, because it is trusted.

Therefore:

- **Default mode: fixed gain in µV**, with a per-channel scale control and a
  configurable default scale. Amplitude is preserved and comparable across
  channels.
- **Normalized mode** stays available as an explicit toggle, for when the goal is
  reading morphology rather than judging quality.
- Regardless of mode, the status area shows a **per-channel RMS readout in µV**,
  updated about once per second. A number is more diagnostic than a trace for
  spotting a dead or railing channel, and it survives whatever the display mode
  is doing.
- Guard against `nominal_srate == 0` or irregular-rate streams: the prototype
  computes `buffer_length = int(WINDOW_SECONDS * sampling_rate)`, which silently
  yields an empty buffer. Fall back to a timestamp-driven buffer and warn.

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

## Prototype review findings (binding)

These came out of the pre-implementation review of the four prototypes. They are
decisions, not suggestions.

### Module boundaries

- **LabRecorder RCS is a second, unrelated protocol.** It is newline-delimited
  plain text with no envelope and no acknowledgement, and the PC is the client to
  LabRecorder's server. It lives entirely in `acquisition/labrecorder.py` and
  must never be routed through `core/transport/`, which owns only the v1 robot
  envelope. Conflating them would couple `core/` to acquisition concerns.
- **`MarkerCodec` is pure, the outlet is not.** `core/markers.py` contains only
  encode/decode and imports nothing beyond the standard library. The live
  `pylsl.StreamOutlet` wrapper lives in the acquisition layer and is injected
  into the runner. If the outlet lived in `core/`, then `core/` would
  transitively require live LSL and requirement 5 would break.
- "Two independent processes" refers to the code we write. The runner, the robot
  simulator, LabRecorder, and the EEG driver are four OS processes; LabRecorder
  being external is not a violation of the rule.

### Marker timestamps must be threaded through, not recomputed

When the FSM emits an LSL marker for an inbound event, it passes the timestamp
captured by the reader thread on arrival: `outlet.push_sample(..., timestamp=captured)`.
It must **never** call `local_clock()` again at push time.

Recomputing would place the marker at dequeue time — tens of milliseconds late,
jittered by the drain loop, and inconsistent with the same event in
`events.jsonl`. Enforce this structurally rather than by discipline: the marker
emission API should require a timestamp argument with no default, so forgetting
it is a type error rather than a silent 30 ms bias.

### Clock source

`local_clock()` is what makes EEG, markers, and the event log share one domain.

- Use `pylsl.local_clock()` whenever `pylsl` is importable — **including under
  `--no-lsl`**, which disables outlets and recording, not the clock. This keeps
  the domain intact in almost every development scenario.
- Only if `pylsl` is genuinely unavailable, fall back to `time.perf_counter()`.
- `session_metadata.json` records `clock_source` explicitly. A session must never
  be able to silently claim an alignment it does not have.

### Recording confirmation must have a hardware-free path

`recorder_service.py` defines a recorder interface with two implementations: the
real `LabRecorderRecorder`, and a `NullRecorder` that confirms immediately for
`--no-lsl` runs. The FSM's `STARTING_RECORDING → recording confirmed` edge is
identical in both cases.

### Verify the marker stream is actually being recorded

This is the highest-severity latent failure in the prototypes and must be closed
before any pilot session.

`update_streams(settle_time=2.5)` followed by `select_all()` records only the
streams LabRecorder resolved within the settle window. If the **marker** stream
resolves slowly it is dropped silently, while the EEG stream keeps growing — so
`wait_until_recording()` passes and you get an XDF with clean EEG and no markers.
That recording is unrecoverable, and you would not find out until analysis.

Required sequence, all before the session is allowed to start:

1. Create the marker outlet.
2. Confirm the outlet is resolvable on the network via `pylsl.resolve_byprop`
   before calling `update_streams`.
3. `update_streams`, then `select_all`.
4. Take a **throwaway probe recording**: `start`, confirm with
   `wait_for_consumer()` that LabRecorder subscribed to the marker outlet and
   that a file containing the expected streams grew, then `stop` and wait for
   the flush. Delete the probe.
5. **Fail loudly and refuse to start** if step 2 or 4 does not succeed. Do not
   warn and continue. A refused session costs minutes; a marker-less recording
   costs the whole session.

Step 4 has to record something, and this is not negotiable downwards to a
cheaper check. **Selecting a stream in LabRecorder opens no inlet.** `select
all` sets a checkbox; `lsl::stream_inlet` is constructed in
`record_from_streaminfo`, which runs on `start`. A consumer therefore cannot
exist before `start`, and a `wait_for_consumer()` placed between `select all`
and `start` fails on every machine, forever — as it did on the first hardware
run. Measured against LabRecorder 1.17.7: no consumer after `update` or after
`select all`, a consumer 1.0 s after `start`.

Run the same consumer check again at the session's own `start`, before emitting
`RECORDING_CONFIRMED`. It is a different `start` and the answer can have
changed.

Assert on *expected* streams by name, never merely that some file is growing.

### Other prototype fixes to carry into the refactor

- **Predicted output path is best-effort.** `_resolve_path` reconstructs
  LabRecorder's filename in Python; LabRecorder's real construction, or its
  "file exists → rename old" behavior, can diverge. Keep unique per-session
  directories, and treat a path mismatch as a warning with a directory rescan
  rather than a hard failure.
- **Create output directories from the runner**, before calling `set_filename`.
  Do not rely on LabRecorder auto-creating nested template subdirectories; that
  behavior is unverified on the target machine.
- **`wait_until_recording` splits its deadline.** The prototype consumes one
  budget across both the file-existence wait and the growth wait, so a
  late-appearing file leaves no budget to confirm growth and fails spuriously.
  Give each phase its own timeout.
- **Teardown always goes through `stop()` and a confirmed flush** before any
  process termination, on the exception path as well as the happy path. The
  prototype's `process.terminate()` in `finally` can truncate the XDF footer.
- **`MarkerOutlet.close()` must leave a usable object.** Setting the outlet to
  `None` turns later calls into `AttributeError`; raise a clear "outlet is
  closed" error instead.
- **`summarize` completeness is off by one**: `effective_rate` uses intervals
  `(n-1)/duration` while `completeness` uses samples `n/expected`, so it reads
  slightly over 100%. Make both consistent.
- **Epoching mixes clocks by design.** Onset comes from real timestamps via
  `searchsorted`, while `n_pre`/`n_post` come from the nominal rate — so epoch
  spans drift if the effective rate does. Keep the nominal-rate windows, since
  fixed-shape arrays are needed downstream, but add an explicit check that warns
  when effective and nominal rates differ by more than 1%, and record the
  measured effective rate alongside the epochs. Documenting the caveat is not
  enough; the drift must be detectable from the outputs.
- **Never silently take `by_type["EEG"][0]`.** If more than one EEG or marker
  stream is present, require an explicit name and raise otherwise.

## Invariants established by earlier phases

Rules that came out of building the protocol layer, the transports, the robot
simulator, the FSM engine and the event log, and that **later code could still
violate**. They are settled; do not re-litigate them.

Only that kind of rule belongs here. Why each was chosen, what was tried first,
and workarounds already frozen into the code and its tests live in
[docs/decisions.md](docs/decisions.md). See the working-style rule on keeping
this file a specification rather than a changelog.

### `core/clock.py`

- `get_clock()` resolves once per process and caches. A session must not be able
  to change time domain halfway through.
- `clock_source()` returns the string that goes into `session_metadata.json`.
  Read it there rather than assuming LSL.
- There is deliberately **no** "disable LSL" switch, and none may be added.
  `--no-lsl` disables outlets and recording, not the clock: the only condition
  that selects the fallback is `pylsl` being genuinely unimportable.

### `core/messages.py`

- Two distinct failure modes. A structurally broken line raises
  `MessageDecodeError` and the transport logs and drops it. A well-formed
  envelope with an unrecognised `kind`, `name`, or `v` returns `UnknownMessage`
  and **never** raises.
- An envelope with `v != 1` therefore decodes to `UnknownMessage`, not to a
  `Command` or `Event`: a future envelope cannot be assumed to mean what a v1
  envelope means. The loud failure is `verify_protocol_version()` on the
  `READY` payload, which is where a version mismatch gets a clear message.
- `payload` is a read-only `MappingProxyType`; the type crossing module
  boundaries is the message, never a bare dict. Its dataclass default must stay
  `field(default_factory=dict)` and must never become a shared constant
  (docs/decisions.md records why 3.11 refuses to define the class if it does).
- `MessageFactory.now` has no default. Every `sender_time` must be traceable to
  a clock somebody chose.

### `core/transport/`

- `MessageReceiver` is the **only** thing that constructs a `Stamped`. Its
  `feed()` takes raw bytes and reads the clock on its first statement, so a
  message does not exist until after its arrival stamp is taken. Backends hand
  it bytes; they never see an unstamped message. Do not add another
  construction path.
- **Arrival stamps are monotonically non-decreasing, not strictly increasing** —
  one `recv()` can carry several lines, which all share the chunk's stamp. This
  is where that property originates; requirement 6 states what downstream code
  owes it.
- One receiver per connection but a shared, long-lived sink queue: a client
  whose server disappears keeps every message it had already received. The
  partial line left by a dead connection is discarded, never spliced onto the
  next one — splicing would fabricate a syntactically valid message, the worst
  possible outcome for an event log.
- The server accepts one client at a time and lets a new connection replace the
  current one, so a runner killed without closing its socket cannot lock out its
  own restart. Two *live* clients would thrash; that is a misconfiguration, and
  every eviction logs a warning.
- `send()` raises `NotConnectedError` when there is no peer. Callers decide
  whether to retry.

### `robot/`

- `behavior.py` is pure logic: no socket, no thread, no sleep. `on_message()`
  and `tick()` take the current time and return events with an explicit
  `due_at`. Keep it that way — it is what makes the abort path testable without
  racing a timer.
- `ABORT` is accepted in **every** state and **discards** the remaining
  schedule rather than pausing it. A `STIMULUS_ENDED` after `ABORTED` would
  tell the PC that a trial completed which the researcher actually stopped.
- Commands invalid in the current state get an `ERROR` event and leave playback
  untouched. `HELLO`, `PING` and `ABORT` are always valid.
- `ErrorCode` is the simulator's own vocabulary. CLAUDE.md leaves `code` free;
  the PC logs it and must not branch on it.
- `milestones.count_range` in the playlist must start at 0, enforced at load
  time. Milestone schedules for every trial are generated up front from the
  seed, so a trial looks the same regardless of the order trials were played in.
- Simulated latency is applied by **queueing** outbound events until they are
  due, never by sleeping — sleeping would block the loop that has to notice
  `ABORT`. Send order is forced monotonic because TCP does not reorder.
  `--drop-rate` never drops `READY` or `ABORTED`.
- The playback tick is 20 ms, so milestone offsets are accurate to about one
  tick and an abort is acknowledged well inside the 50 ms budget.

### `core/markers.py`

- The `e` field is the event name **verbatim**. There is deliberately no
  second, shorter marker vocabulary: `events.jsonl` and the XDF must share one
  name set, or reconciling them needs a mapping, and a mapping can be wrong.
- Filter markers with `MarkerCodec.matches()` on decoded fields. Never by
  prefix — `startswith("STIMULUS_STARTED")` also matches a future
  `STIMULUS_STARTED_LATE`.
- Standard library only, and no import from anywhere else in the package. The
  live `pylsl.StreamOutlet` implementation of `MarkerSink` belongs to
  `acquisition/` and is injected.

### `core/event_bus.py`

- `publish_message()` copies `Stamped.received_at` verbatim and **reads no
  clock**. Routing through the bus can never move a message's timestamp,
  however long the FSM took to drain.
- `publish_signal()` takes `at` keyword-only with **no default**. Key presses
  and recorder callbacks are stamped in the thread that observed them. P4's
  `inputs/` must read the clock in the Qt handler, not let the FSM stamp a key
  at dequeue time.
- `drain()` returns publication order and **never sorts**. Equal stamps are
  ordinary traffic, so sorting by time here would be licence to reorder a burst.

### `core/state_machine.py`

- **No code path may change state because time passed.** `check_wait_warning()`
  can only report, and emits at most one warning per state entry. There is no
  timeout trigger in any table, and none may be added.
- `target=None` is an *internal* transition: the action runs, entry and exit
  actions do not fire, and the dwell timer is not restarted.
- A **targeted** `ANY_STATE` row skips terminal states; an **internal** one does
  not. That asymmetry is what lets a late confirmation still be recorded after
  the session is over while a global `ABORT` cannot re-enter a finished machine.
- Resolution order is specific rows before global ones, each in declaration
  order. A state overrides a global rule by listing its own.
- `entered_at` is set from the arrival's own stamp, never from a fresh clock
  reading.
- `entry_count` is the key for "have I already reacted to being in this state?".
  **A timestamp is not**, because two entries can share one.
- `to_mermaid()` reads the table the session runs, so a published figure cannot
  drift from the machine. Generate it, do not draw it.

### `core/event_log.py`

- `EventRecorder.record()` **reads no clock**. It writes the `at` it was given
  and hands that same value to the marker sink, so the marker and the log line
  describe one instant by construction. `record(at=)` and
  `MarkerSink.emit(timestamp=)` are keyword-only with no default, so forgetting
  one is a `TypeError` and not a silent bias.
- `seq` is the row's identity and its order. The timestamp is neither. Never
  deduplicate or sort by `at`.
- `count` is what P3 reconciles against the XDF's marker count. They must agree
  exactly, including across a same-stamp burst.

### Timestamps within one dispatch

Every record written while handling one arrival carries **that arrival's**
`received_at`, including records for commands sent in response. A fresh clock
reading taken mid-dispatch — a command's `sender_time` — goes in `origin_time`,
never in `at`.

The reason is the marker stream, not tidiness. Stamping a command with its own
send time puts it *after* the `STATE_CHANGED` written moments later at the
arrival's stamp, so the marker stream steps backwards by microseconds. The XDF
records that without complaint and no analysis can detect it. See
[docs/decisions.md](docs/decisions.md).

### `experiment/`

- The experiment lives in `protocol_def.py`'s table and nowhere else. Anything
  the FSM engine, the transport, the event log or the GUI would have to learn
  about this study belongs in the table instead.
- `STIMULUS_MILESTONE` is an internal row with **no action and no guard**. Do
  not add one. Do not parse `milestone_name`, count milestones, validate them
  against an expected set, or reset a timer with one.
- `ABORTING → DONE` fires on the recorder's `RECORDING_STOPPED` only. The
  robot's `ABORTED` is an internal row valid in every state including `DONE`;
  it records a delayed confirmation and is never a precondition.
- Confirmations nothing waits on (`BLANK_SHOWN`, `PONG`, `ERROR`, a repeat
  `READY`) are **global** internal rows. Tying one to the state that provoked it
  makes it an unhandled event whenever the researcher advances faster than the
  robot replies.
- `warn_after_s` keys must name real states, checked at startup.
  `STIMULUS_RUNNING` must not appear there: its threshold comes from
  `max_expected_stimulus_duration_s`.
- `RecorderPort.request_start` / `request_stop` never block and never confirm.
  They post `RECORDING_*` back onto the bus.
- `experiment/` imports nothing from `robot/`, `ui/` or `acquisition/`;
  `tests/test_architecture.py` checks it. The PC's model of a session comes from
  the wire protocol, never from the simulator's playlist.
- `handshake_timeout_s` and `transport.connect_timeout_s` are the **only** hard
  timeouts in the system that can end a *session*. The gate's timeouts in
  `config/acquisition.yaml` can only refuse to start one. Everything in
  `warn_after_s` is soft.

### `acquisition/`

- **The gate is a refusal, not a warning.** A session may not start unless the
  marker outlet resolved on the network *and* something subscribed to it after
  `select all`. Failing either refuses the session, in every entry point that
  starts one. Nothing may be added that downgrades this to a warning, a prompt,
  or a `--force`.
- The five steps run in order and the order is load-bearing: the outlet exists
  before `update`, because LabRecorder cannot select a stream that did not
  exist when it resolved. `build_live_acquisition` is what guarantees it —
  build the outlet first, then the recorder around it.
- **Subscription is only observable while LabRecorder is recording**, so the
  gate proves it with a throwaway probe recording and the session's own start
  proves it again. Nothing may move that check back before a `start`: there it
  is not a strict test, it is an impossible one.
- The probe is always stopped and flushed, including when its consumer check
  fails, and never lands in the session directory alongside a real recording.
  A probe that Windows will not let us delete is kept and logged at INFO, never
  a reason to refuse a session.
- `verify()` runs every step even after one fails, and only then decides. A
  report that stops at the first failure sends the researcher round the loop
  once per problem.
- **Nothing in `acquisition/` may be called synchronously from the FSM thread**
  except `request_start`, `request_stop` and `is_recording`. Everything that
  blocks lives on the recorder's worker thread.
- `request_stop` **always** ends in `RECORDING_STOPPED`, including when nothing
  was recording and when LabRecorder is unreachable. `ABORTING → DONE` fires on
  that signal alone.
- Teardown always goes through `stop()` and a confirmed flush, on the exception
  path too. Nothing terminates a LabRecorder process that has not flushed; a
  file that never settles is reported, never killed.
- The file-existence wait and the growth wait have **separate** budgets, and
  confirmation asserts on *expected streams by name*. A growing file is never
  on its own evidence that the right streams are being recorded.
- Whitespace is validated on the **absolute** path that goes over RCS, not on
  the configured root. A clean relative root under a directory with spaces in
  it is still a truncated filename and a recording written somewhere else.
- `acquisition/` imports nothing from `experiment/`, `robot/` or `ui/`;
  `tests/test_architecture.py` checks it. That is why `RecordingSignal`
  mirrors the FSM's four `RECORDING_*` names instead of importing `Signal`, and
  why a test asserts the two sets are equal — a drifted name raises nothing and
  presents as a state that never ends.
- `LslMarkerOutlet.emit` passes its `timestamp` straight to `push_sample` and
  reads no clock, ever. `close()` leaves a usable object that raises
  `OutletClosedError`, and it is called only after the recording has stopped.
- Streams are resolved **by name**. More than one match raises; it is never a
  choice. Nothing may reintroduce `by_type[...][0]`.
- `NullRecorder` stays in `experiment/runner.py`, beside the port it satisfies
  and inside the layer that must stay buildable without `acquisition/`. See
  [docs/decisions.md](docs/decisions.md).

### `inputs/`

- **`key_map.py` decides, `qt_key_source.py` translates.** Which key means
  what, whether the keypad modifier was required, and whether two `ESC`
  presses fell inside the window are all decided in the module with no Qt in
  it. The Qt shim reads the clock, drops auto-repeats, builds a
  `PhysicalKey` and hands it over. Nothing that could be wrong in an
  interesting way may move into the shim.
- The FSM never sees a key code. It sees `SUBJECT_KEY` carrying a valence,
  `ADVANCE`, or `ABORT`.
- **The clock is read on the first statement of the Qt key handler**, and that
  reading is the press's timestamp in `events.jsonl` and in the marker stream.
- **Auto-repeat presses are dropped before the mapper sees them.** Holding a
  key is one press, and two auto-repeats inside the abort window would
  otherwise abort a session by leaning on `ESC`.
- Two `ESC` presses sharing one timestamp are a genuine double press and do
  abort. No assertion about input timing may require two presses to differ in
  time.
- **Only time disarms the abort.** No other key press clears the arming, and
  none may be made to: a banner that vanished while the mapper was still armed
  would misdescribe the state of the abort.
- A press after the window closes **re-arms**; it never combines with the
  stale one.
- Arming publishes **nothing**. A first `ESC` the researcher thinks better of
  leaves no trace in the log or the marker stream.
- A key that would have been a valence without its modifier comes back as an
  `IgnoredKey` **with a reason**, which the console shows. Silence is the
  failure mode of the whole device-separation scheme.
- A key map binding one key to two meanings is refused at construction.

### `ui/`

- **The Qt-free modules stay Qt-free**: `inputs/key_map.py`, `ui/config.py`,
  `ui/eeg_buffer.py`, `ui/metrics.py`, `ui/session_bridge.py`.
  `tests/test_architecture.py` checks their imports *and* imports them for
  real to catch a transitive reach. Every decision belongs in one of them;
  the widgets lay out and render what those modules computed.
- `ui/` imports nothing from `acquisition/`. The EEG inlet is resolved by
  `scripts/run_experiment_gui.py` through `acquisition/lsl_discovery.py` and
  injected, exactly as the recorder and the marker sink are injected into the
  runner.
- **The drain timer passes `poll_timeout=0.0`.** The `QTimer` is the pacing;
  the headless default would block one tick on every tick and starve the
  paint loop and the viewer.
- **Both `QTimer`s are `PreciseTimer`.** Windows rounds a coarse timer to
  about 15 ms, which would silently make the 5 ms loop a 15 ms one.
- Nothing hardware-facing is called from the drain tick, and no acquisition
  call is made from it at all.
- **The stall alarm is recomputed every repaint, never latched** from the
  FSM's one-shot `STATE_WAIT_WARNING`: the elapsed time has to keep counting
  and the alarm has to still be there when the researcher looks back.
- The GUI observes a session through `ObservingEventBus` and
  `ObservedTransport` and through no hook in the runner. The recording
  indicator is derived from the `RECORDING_*` signals on the bus, which is
  why it is identical under `NullRecorder`.
- **Reply latency is a command-to-reply round trip, not network latency.** It
  includes whatever the robot spent thinking, and must be labelled that way
  wherever it is shown or recorded.
- **The viewer is a monitor, not a gate.** A stream it cannot resolve shows
  the reason in the widget and the session runs. Only the acquisition gate
  refuses a session. `--no-lsl` disables outlets and recording and does not
  disable the viewer; `--no-eeg-view` does.
- **Closing the window is an abort.** The close is refused, `ABORT` is
  published, and the window closes when the recorder confirms its flush.
  Nothing may make a close terminate a session without that path.
- **Fixed gain in microvolts is the default and normalization is a toggle.**
  The per-channel RMS / DC / peak readout is computed in both modes.
- `close_when_done` is set only by `--auto-operator`. An attended session
  leaves its final screen up.

### Reading a session back (`xdf_io.py`, `session_report.py`)

- **The two record counts are not equal and must never be made equal.**
  Recording starts at `RECORDING_CONFIRMED` and stops before the session ends,
  so `events.jsonl` is a superset of the marker stream by construction: the
  first hardware session is 56 rows against 34 markers and is healthy. Only the
  span between the anchor and the last matched marker is checked.
- Reconciliation matches on **recorded order and event name**, never on
  timestamps, which are used solely to verify a pair already made. A burst
  sharing one stamp is N events; the first hardware session contains 17 such
  adjacent pairs.
- **`RECORDING_CONFIRMED` missing or duplicated are explicit outcomes**, not
  fallbacks. Neither may be resolved by picking an occurrence or by defaulting
  the window to the whole file; `--anchor-seq` is how a reader chooses.
- **An undecodable marker is its own category** and never counted as an event
  without a marker. It consumes its position in the alignment and the event it
  lands on is reported as *attributed*, so a corrupt payload and a lost marker
  sample can never present as the same number.
- `load_streams` reads timestamps **as recorded**: pyxdf's `synchronize_clocks`
  and `dejitter_timestamps` are both off by default. Every stream here is
  stamped on one machine, and the correction moved every marker by tens of
  microseconds — enough to break the exact marker/`events.jsonl` equality the
  timestamp chain guarantees. Turning it on to reconcile compares a rewritten
  number against the original it was rewritten from.
- `effective_rate` and `completeness` are both derived from intervals, so a
  perfect recording reads exactly 100%. Epoch windows stay sized from the
  nominal rate, and `Epochs.effective_rate` records what was measured.

## Coding standards

- Python 3.11+, `from __future__ import annotations`, type hints on all public
  functions.
- Imports at module top, grouped stdlib / third-party / local, alphabetized.
- Frozen dataclasses for messages and config. No bare dicts cross module
  boundaries.
- `logging` everywhere; bare `print` only in CLI entry points.
- Every module has a docstring stating its role and its dependency constraints.
- `ruff` and `mypy --strict` clean. `prototypes/` is excluded from both: those
  four scripts are kept verbatim as the refactor reference, so linting them
  produces only noise about code being replaced.
- `pytest`. Every `core/` module has unit tests. One end-to-end integration test
  over `LoopbackTransport` asserting the full event sequence against a golden file.
- No `time.sleep()` in library code — only in the simulator playback loop and CLI
  entry points.
- **A script that writes files by default has its output path in `.gitignore`,
  in the same commit that adds the script.** Not afterwards: the window between
  the two is exactly when the generated file gets committed by a `git add -A`,
  and a recording or a report in the history is noise nobody removes later.
  This covers recordings, reports, caches, generated data and logs — whether
  the default is a fixed path or a pattern like `gatecheck_<timestamp>/`.
  `data/` and `*.xdf` already cover the session outputs; anything new needs its
  own line.

### Golden files compare names, order and payloads only

**Never an absolute timestamp, never a duration, never an elapsed time.** Those
are nondeterministic, a golden file carrying them would be flaky, and a flaky
integration test gets disabled — which is worse than not having one at all.
The same goes for message ids and anything else generated per run.

Timing is asserted **separately, as invariants rather than as recorded
values**: arrival order, non-decreasing stamps, `seq` with no gaps, and each
marker's timestamp equalling its event's. No such assertion may require two
events to have *distinct* timestamps, because arrival stamps are non-decreasing
and a burst delivered in one chunk legitimately shares one.

This applies to every golden file added from here on, not only to
`tests/golden/session_three_trials.json`.

## Working style

- Work one phase at a time. Do not scaffold the whole repository at once.
- Run the tests at the end of each phase and show the output.
- Ask before implementing anything ambiguous. Never guess at experiment semantics.
- Flag every timing-sensitive assumption explicitly.
- **A value that describes one machine goes in `config/*.local.yaml`**, not in
  a versioned config file. Those overlays are gitignored and merged over the
  versioned file; a `*.local.yaml.example` template is committed beside each.
  The versioned files carry the study and a placeholder, and the placeholder
  must fail loudly rather than plausibly: `acquisition.yaml` ships a stream
  name no amplifier publishes, so a clone that skips the setup step is refused
  by the gate instead of recording the wrong source. Machine-specific facts are
  documented in `docs/setup-windows.md` for the same reason this file is not the
  place for them — it is handed to the robot team.
- **Keep this file a specification, not a changelog.** At the end of every
  phase, only what future code could violate belongs here — invariants,
  constraints, rules. The narrative of how a decision was reached, what was
  tried first, and workarounds already frozen into the code and its tests go to
  `docs/decisions.md`, with a one-line pointer from here if the rule needs the
  reasoning to make sense. This applies to P2 through P6 exactly as it applied
  to P0 and P1; without it the record of past phases outgrows the specification
  it is supposed to serve. Machine-specific facts go to `docs/setup-windows.md`
  for the same reason: this file is handed to the robot team.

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

| Phase | Deliverable | Needs hardware | Status |
|---|---|---|---|
| P0 | `core/messages.py`, `core/clock.py`, `core/transport/` (tcp + loopback), tests | No | **Done** |
| P1 | `robot/` + `scripts/run_robot_sim.py` + `scripts/poke_robot.py` | No | **Done** |
| P2 | `core/state_machine.py`, `core/event_bus.py`, `core/event_log.py`, `core/markers.py`, `experiment/` (config, protocol_def, actions, headless runner), `config/experiment.yaml`, `config/transport.yaml`, integration test | No | **Done** |
| P3a | `acquisition/` live marker outlet + `lsl_discovery.py` + `labrecorder.py` + `recorder_service.py` | Yes (LSL) | **Done** (verified on hardware) |
| P3b | `acquisition/xdf_io.py` + `scripts/inspect_session.py` | Yes (LSL) | **Done** (verified on hardware) |
| P4 | `ui/` on PySide6 + `inputs/` | Yes | **Done** (30-min soak against the simulator) |
| P5 | Soft-timeout warnings, abort path, reconnection, RTT logging, README + `docs/protocol.md` | Partial | Next |
| P6 | Swap simulator for the real robot | Yes | |

## Next task

**P5 — the paths a session takes when something goes wrong.**

Everything a session needs when it goes right is now in place and a researcher
can see it. P5 is the other half: what happens when the robot stops answering,
when the link drops, and when the researcher has to stop.

- **The abort path, tested against a robot that does not reply.** Consequence 4
  is implemented and is exercised nowhere: the simulator's `--drop-rate`
  deliberately never drops `ABORTED`, so every simulated abort gets its
  confirmation. Three cases need explicit tests — the robot silent, the robot
  gone, and the transport already closed — each asserting that the recording
  was stopped, `SESSION_ABORTED` was marked and the files were closed
  regardless. There are now three triggers for that path, not one: double
  `ESC`, Ctrl-C in the headless runner, and closing the window. All three must
  reach `DONE` on `RECORDING_STOPPED` alone.
- **Reconnection.** `TcpJsonClient` reconnects on its own and the server adopts
  a new connection, but nothing above the transport reports the gap. The status
  panel should show link state, and the event log should record a disconnect
  and a reconnect as ordinary events with their own arrival stamps, so a
  session with a dropped link is legible afterwards.
- **RTT logging.** `ui/session_bridge.py::ReplyLatencyTracker` already measures
  command-to-reply latency from ordinary traffic, but every pair it can match
  includes the robot's own processing time. A `PING`/`PONG` heartbeat gives it
  a pair whose robot-side cost is near zero, which is the measurement that
  deserves the name RTT and the one `session_metadata.json`'s `measured_rtt_s`
  is waiting for — it is still written as `null`. The heartbeat must not become
  a session-ending timeout: a missed `PONG` is a soft condition like every
  other, and `PONG` is already a global internal row.
- **Soft-timeout warnings, end to end.** The mechanism exists at every level —
  `check_wait_warning`, `STATE_WAIT_WARNING` in the log and the marker stream,
  the panel turning red. What has not been checked is a real stall: run against
  `--drop-rate` high enough to lose an `INSTRUCTION_SHOWN`, and confirm the
  warning appears once, that the panel keeps counting, that the state does not
  change, and that the recording keeps running.
- **README and `docs/protocol.md`.** `docs/protocol.md` does not exist yet and
  is what the robot team is handed: the wire protocol, the two state machines,
  and the rules about `is_last`, opaque `milestone_name`s and `ABORT`
  discarding the schedule. It must stand alone — the robot team should never
  need to read CLAUDE.md to implement against it. The README's status section
  still describes P3a as waiting on hardware.

Two things P5 should not do:

- Do not add a timeout that changes state. `handshake_timeout_s` and
  `transport.connect_timeout_s` remain the only hard timeouts that can end a
  session, and reconnection must not introduce a third.
- Do not make the abort wait for anything new. A reconnection attempt in
  progress is not a reason to delay `ABORT`; the recorder's
  `RECORDING_STOPPED` remains the only thing `ABORTING → DONE` waits on.
