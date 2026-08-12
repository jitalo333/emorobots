# Decision record

Why the rules in [CLAUDE.md](../CLAUDE.md) are what they are: what was tried
first, what broke, and the workarounds now frozen into the code and its tests.

CLAUDE.md is the specification, and it keeps only what future code could
violate. This file keeps the reasoning, so the spec does not slowly turn into a
changelog. Nothing here is binding on its own — if a statement here contradicts
CLAUDE.md, CLAUDE.md wins and this file is out of date.

New entries are appended per phase, newest phase last.

---

## P0 — protocol layer, clock, transports

### The 3.13-versus-3.11 incident, and why `payload`'s default is what it is

`payload` on the message dataclasses is a read-only `MappingProxyType`, and the
obvious tidy-up is to give it a shared empty-proxy constant as its default
instead of `field(default_factory=dict)`. That version cannot be defined on
Python 3.11 at all.

`MappingProxyType` is unhashable. A frozen dataclass computes `__hash__` over
its fields, and on 3.11 an unhashable default is rejected at *class-definition*
time — so the failure is an `ImportError` on `core/messages.py`, before any
test runs. Python 3.13 accepts the same class body.

That is how the whole suite passed on the system 3.13 while the target
environment could not import the package. It is the single reason Python 3.11 is
written into CLAUDE.md as a contract, into `pyproject.toml` as
`requires-python = ">=3.11,<3.12"`, and into `emorobots/_interpreter.py` as an
import-time check that raises `UnsupportedPythonError`. See
[docs/setup-windows.md](setup-windows.md) for the interpreter path this needs.

Fixed in `58d0137`.

### How the clock's fallback is tested

`core/clock.py` has no "disable LSL" switch, so the tests cannot ask for the
fallback directly. They create the real condition instead:

- **fallback branch** — bind `sys.modules["pylsl"] = None`, which is exactly the
  state `importlib.import_module` leaves behind when the package is missing, and
  exactly what the production code reacts to;
- **LSL branch** — inject a fake `pylsl` module with a known `local_clock`;
- **reality check** — one further test runs against the really installed
  `pylsl`, and skips when there is none.

The point of the arrangement is that no test asserts against a code path that
only exists for testing. If a "disable LSL" flag were ever added, that property
would be lost and the fallback would stop being exercised under its real
trigger.

## P1 — playlist, robot behavior, simulator

### `poke_robot` strips a UTF-8 BOM from every input line

`scripts/poke_robot.py` reads commands from stdin so a session can be scripted
by piping a file in. On Windows, both PowerShell redirection (`>`, `Out-File`)
and most editors write that file with a UTF-8 BOM. The BOM lands on the first
line, which turns the first command into an unrecognised verb — a confusing
failure, because the file looks correct in every editor that hides the BOM.

Each line is therefore `lstrip`ped of the BOM character before dispatch. Anything
else in this repository that reads a piped command script should do the same.

## P2 — FSM engine, event log, markers, the experiment table, headless runner

### The marker stream stepped backwards, and the integration test caught it

The first version stamped a `COMMAND_SENT` record with the command's own
`sender_time` — a real reading taken by `MessageFactory` when the command was
built, which looked like exactly the right answer. Every other record produced
while handling an arrival carried that arrival's `received_at`.

Those two rules are incompatible. Handling `RECORDING_CONFIRMED` builds and
sends `START_STIMULUS` inside the transition action, then the engine reports the
transition and the journal writes `STATE_CHANGED` — at the arrival's stamp,
which is *earlier* than the reading the command just took. The log, and
therefore the marker stream, went:

```
RECORDING_CONFIRMED   t
START_STIMULUS        t + ε      <- fresh reading
STATE_CHANGED         t          <- carried stamp: backwards
```

`test_arrival_stamps_are_non_decreasing` failed on the first full-session run.

The fix is the rule now in CLAUDE.md under "Timestamps within one dispatch":
`at` is the *causal* instant — the arrival being handled — for every record in
a dispatch, and the command's own `sender_time` is preserved in `origin_time`.
Nothing is lost from the file and the time axis is monotonic.

Two alternatives were considered and rejected:

- **Reorder the records** so `STATE_CHANGED` is written before the transition
  action. It fixes this instance and not the class: `begin_abort` sends `ABORT`
  and then records `SESSION_ABORTED` at the arrival stamp, which inverts the
  same way, and reordering *that* would say the session was marked aborted
  before the abort was sent.
- **Weaken the assertion** to cover inbound arrivals only. Rejected because
  what the assertion actually protects is the marker stream. `pylsl` accepts
  out-of-order `push_sample` timestamps without complaint, LabRecorder writes
  them into the XDF, and no later analysis can detect it — the same class of
  silent wrongness that makes marker emission single-writer in the first place.

The sub-millisecond "inaccuracy" this introduces is not one. The command is a
consequence of the arrival, both happen in the same pass of the drain loop, and
placing the consequence at the cause is what makes the marker stream a causal
record rather than a scheduling artefact.

### `BLANK_SHOWN` had to become a global row

`SHOW_BLANK` is sent on entry to `INTER_TRIAL`, and `BLANK_SHOWN` was originally
an internal row *on* `INTER_TRIAL`. The first golden run logged
`UNHANDLED_ARRIVAL` twice.

Nothing waits on `BLANK_SHOWN`, so the researcher can advance before it lands —
in the headless runner the auto-operator is instantly fast, and a real
researcher with a finger on SPACE is fast enough. The confirmation then arrives
in `AWAITING_STIMULUS_START` and matches no row.

Tying an unawaited confirmation to the state that provoked it is the general
mistake; `PONG`, `ERROR` and a repeat `READY` have the same shape and were
already global. The generalised rule is in CLAUDE.md under `experiment/`.

`UNHANDLED_ARRIVAL` doing its job here is the argument for keeping it a
first-class logged event rather than a debug line.

### The marker vocabulary is not abbreviated

CLAUDE.md illustrates markers as `{"e":"STIM_START","t":3}`, which reads as two
abbreviations: a short event name and short field keys. `core/markers.py`
implements only the first half of that — the `e` key is short, the event name
and the field names are verbatim.

The reason is P3's `inspect_session.py`, which reconciles the event count in
`events.jsonl` against the marker count in the XDF. If the two records used
different name sets, reconciling them would need a mapping table, kept in step
by hand, that is wrong the first time an event name is added and nobody updates
it. One vocabulary cannot be out of step with itself. The compactness that
actually matters — one short JSON object per sample, `separators=(",",":")` —
is unaffected.

### `ManualClock`, and why `FakeClock` could not test a soft timeout

`FakeClock` advances on every read, which is what makes a stamp taken one step
too late visible as a wrong *value* rather than merely a wrong ordering. That
same property makes elapsed time depend on how many times unrelated code
happened to read the clock, so `warn_after_s` would be crossed by a chatty
drain loop rather than by the condition under test.

`tests/helpers.py` gained `ManualClock`, which returns the same value until a
test moves it. Repeated identical readings are deliberate: arrival stamps are
non-decreasing, so equal stamps have to be a case the code survives, and this
is the clock that produces them.

The integration test still uses `FakeClock`, with thresholds far enough away
that no warning can fire; the soft-timeout tests use `ManualClock`.

### The headless operator keys on `entry_count`

`AutoOperator` has to answer once per *entry* into `IDLE`, `INTER_TRIAL`,
`AWAITING_SUBJECT_READY` and `AWAITING_RATING`, each of which is entered several
times per session. The obvious keys are both wrong: the state name alone fires
once and never again, and `(state, entered_at)` can collide, because two entries
can share a timestamp.

`StateMachine.entry_count` was added for this. It is also the honest general
answer for anything in P4's `ui/` that needs "is this a new entry?", which is
why it is an invariant in CLAUDE.md rather than a detail of the runner.

### The recorder port lives in `experiment/`, its implementations do not

P2 needs *something* to satisfy the `STARTING_RECORDING → RECORDING_CONFIRMED`
edge, and `acquisition/` does not exist until P3. Scaffolding an
`acquisition/recorder_service.py` a phase early would have been building most of
P3 to get one method.

Instead `RecorderPort` — the interface, two non-blocking methods — is declared
in `experiment/actions.py`, where the actions that call it live, and
`NullRecorder` sits in `experiment/runner.py` as the composition root's stand-in.
P3a moves `NullRecorder` to `acquisition/recorder_service.py` next to
`LabRecorderRecorder` and leaves the port where it is. The FSM edge does not
change in either direction, which is the property that mattered.

## P3a — the live marker outlet, the LabRecorder client, the recorder thread

### `NullRecorder` did not move, and the reason is requirement 3

P2's note above says P3a would move `NullRecorder` to
`acquisition/recorder_service.py` next to `LabRecorderRecorder`. It did not,
and the plan was wrong rather than the implementation.

`experiment/` may not import `acquisition/` — requirement 3, checked
mechanically by `tests/test_architecture.py`. `HeadlessRunner`'s default
recorder is what makes a headless session constructible with no acquisition
layer at all, which is requirement 5. Moving the class leaves three options,
and all of them are worse than leaving it: import `acquisition` from
`experiment` and break the dependency rule; delete the runner's default and
make every hardware-free caller, including the whole test suite, supply a
recorder; or keep a second copy of the class in `experiment/` and let the two
drift.

The precedent settles it anyway. `core/event_log.py` keeps `NullMarkerSink`
beside the `MarkerSink` it satisfies. `RecorderPort` lives in
`experiment/actions.py`, so its null implementation belongs in `experiment/`
too. Two implementations, one interface, in the two layers that own them —
which was the property the move was after in the first place.

### `acquisition/` mirrors four signal names instead of importing them

The recorder publishes `RECORDING_CONFIRMED`, `RECORDING_FAILED`,
`RECORDING_STALLED` and `RECORDING_STOPPED`, which are `Signal` members in
`experiment/protocol_def.py`. Importing that enum would make the layer that
talks to LabRecorder depend on the layer that describes this particular study.

So `RecordingSignal` restates them, and
`tests/test_architecture.py::test_the_recorder_signals_match_the_fsm_vocabulary`
asserts the two agree in both directions. The test is not decoration: a drifted
name raises nothing anywhere. The recorder would publish an arrival no row
matches, the FSM would log it as unhandled, and `STARTING_RECORDING` would
simply never end — a stall with no error in it.

### The whitespace check had to move to the *absolute* path

`experiment/config.py` already refused an `output.root` containing whitespace,
because LabRecorder's `filename` command is whitespace-split plain text. That
check was insufficient in a way this machine demonstrates: the shipped root is
`data/sessions`, which contains no whitespace and resolves, on the development
machine, to a path under `OneDrive - ACLARA` — full of it.

`labrecorder.validate_rcs_path` therefore resolves the path first and checks
what will actually go on the wire, and the recorder calls it again before every
`set_filename`. The consequence for the bench is real and belongs in
[setup-windows.md](setup-windows.md): on this machine a real recording needs an
output root outside the OneDrive tree.

### The gate refuses at step 2 *or* step 5, and tries the middle either way

`verify()` runs all five steps even after one has failed, and only then
decides. Stopping at the first failure would report "the marker stream did not
resolve" and say nothing about whether LabRecorder is even reachable, so a
researcher fixes one thing, runs again, and finds the next. The report carries
every check with a pass or fail, and `scripts/check_acquisition.py` prints them
as a list for exactly that reason.

The one exception is a closed outlet, which returns immediately: there is
nothing to resolve and nothing to attach to, and every later check would fail
for a reason that is not the real one.

### `RECORDING_FAILED` and `RECORDING_STALLED` stayed internal rows

P3a's brief asked for this to be reconsidered now that a real recorder can
raise them. It was, and nothing changed.

`RECORDING_STALLED` means a file-size poll saw no growth. Acting on it would
mean stopping a recording — the one action in the system that cannot be undone
— on evidence that is routinely wrong: a buffered writer, a slow disk, a
network share. `RECORDING_FAILED` means the recording never started, and with
only advance and abort available there is no state to transition into. Both are
logged, marked, and shown; the session sits where it is and the researcher
decides. That is the same reasoning as the soft timeouts, and it lands the same
way.

What did change is that `request_stop` now *always* publishes
`RECORDING_STOPPED`, including when nothing was ever recording. `ABORTING`
leaves for `DONE` on that signal alone, so a stop path that could fail to emit
it would be an abort that hangs — in precisely the situation the abort exists
for.

### A new config file, rather than new keys in `experiment.yaml`

Stream names, the RCS endpoint and the gate's timeouts had to be configurable
and had to be validated at startup like everything else. They could not go in
`experiment.yaml`: `experiment/config.py` would have to build a config object
shaped by the acquisition layer, and `experiment/` may not import it.

`config/acquisition.yaml` plus `acquisition/config.py` also splits along a real
seam. `experiment.yaml` is the study — trials, thresholds, keys — and travels
with the protocol. `acquisition.yaml` is the room the study runs in, and
changes when the amplifier does. The file is optional and every key has a
default, so a bench that matches the defaults needs no file; a file that exists
and is malformed is an error, because it means somebody meant something by it.

### Why `scripts/synthetic_eeg.py` is not evidence

The generator makes the whole path runnable with no cap: outlet, gate,
LabRecorder, XDF. It cannot, however, demonstrate the failure the gate exists
to catch. That failure is a race — LabRecorder resolves the EEG stream inside
its settle window and the marker stream a moment after it — and on localhost
resolution takes milliseconds. Measured during development: the marker outlet
resolved about 10 ms after creation.

`--start-delay` is the closest approximation, and it is an approximation of the
symptom rather than a reproduction of the cause. The generator's docstring says
so, so that a green run against it is not mistaken for a verified gate.
