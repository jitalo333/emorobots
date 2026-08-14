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

### The gate's step 5 was unsatisfiable, and the hardware run is what found it

The first hardware run refused every session with "Nothing subscribed to the
marker stream within 10s of 'select all'", reproducibly, at the same ~12.5 s
every time. It was not a timeout to raise, and not a delivery problem: the
sequence CLAUDE.md prescribed — and that P3a implemented faithfully — asked for
something LabRecorder cannot do.

The diagnosis, in the order it was established:

- Our bytes are right. `send_command` writes `b"update\n"` and
  `b"select all\n"`, UTF-8, no CR. LabRecorder's `tcpinterface.cpp` parses
  `readLine().trimmed()` case-sensitively against exactly those literals.
- Its reply proves nothing. It writes `"OK"` unconditionally after all command
  checks, so a probe of `nonsense-command` gets `OK` too. A malformed command
  really would be swallowed in silence — it just was not what happened here.
- `recording.cpp` constructs `new lsl::stream_inlet(src)` inside
  `record_from_streaminfo`, which runs only when the `recording` object is
  built, i.e. on `start`. `select all` calls `selectAllStreams()`, which sets
  `Qt::Checked` on list items and opens nothing.
- Measured against the live LabRecorder 1.17.7: `have_consumers()` was false
  after `update`, false after `select all`, and true 1.0 s after `start`. The
  resulting XDF contained both the EEG stream and the marker stream.

So `wait_for_consumer()` between `select all` and `start` could never have
passed, on any machine. The GUI observation that the marker checkbox never
ticked was a red herring: the recording proves LabRecorder had the stream
listed and selected, or it could not have opened an inlet on it at `start`.

The fix keeps the refusal and moves the evidence. Step 5 is now a throwaway
probe recording — start, confirm the consumer and the growing file, stop, flush,
delete — and the same consumer check runs again at the session's own `start`
before `RECORDING_CONFIRMED` is emitted. The probe is strictly better evidence
than the check it replaces: it also proves the output root is writable and that
both streams reach a file, both of which were previously discovered with a
subject already in the cap.

The lesson for the test suite is sharper than the fix. `FakeOutlet` reported a
consumer whenever it was asked, so the unsatisfiable sequence passed its own
tests with room to spare. It now models the real rule — a consumer exists only
while recording — and the gate tests fail without the probe. A double that
cannot express the failure mode is not a test of it.

### The probe recording is kept when Windows will not release it

LabRecorder holds the recording open past the flush: `shutil.rmtree` failed with
a sharing violation three seconds after `stop`, and the same file deleted
cleanly once the process had moved on. Retrying is therefore pointless and
costs that delay at the start of every session, so `_discard` tries twice and
then keeps the file, logging at INFO.

INFO rather than WARNING on purpose. It happens on every session on this
platform, and a warning that always fires is a warning nobody reads. What is
left behind is a few kilobytes in a directory named `.probe`, which no
reconciliation confuses with `session.xdf`.

### The bench moved out of the versioned config files

Two values had been committed that describe this room and no other: the output
root `C:/emorobots-data/sessions`, and the amplifier's stream name
`X.on-102808-0117`. Both are the same category of mistake as putting the conda
interpreter path in CLAUDE.md — the file is handed to the robot team, who have
a different amplifier, a different drive, and no reason to receive ours.

They now live in `config/experiment.local.yaml` and
`config/acquisition.local.yaml`: gitignored, created by copying the versioned
`.example` templates beside them, and merged over the versioned files key by
key. Both loaders take `local=False`, which the test suite uses — otherwise the
suite would behave differently on a machine that happens to have an overlay,
and the failure would surface on somebody else's clone in a test they never
touched.

The merge is deep rather than shallow. An overlay that sets `output.root` must
not delete the rest of the `output` section, and a shallow `update()` would do
exactly that: silently, and only for the person who wrote the overlay.

The two placeholders left behind fail loudly rather than plausibly.
`acquisition.yaml` ships `SET_ME_IN_acquisition.local.yaml` as the stream name,
which no amplifier publishes, so a clone that skips the setup step is refused by
the gate with the file to edit named in the message. `experiment.yaml` keeps the
working relative default `data/sessions`, because a placeholder there would
break `--no-lsl` runs and the suite, which never touch LabRecorder — and the
absolute-path whitespace check already refuses a real recording that inherited
spaces from the directory it was resolved against.

`session_metadata.json` gained `config_local_path` and `config_local_sha256`.
Without them the recorded hash would describe a configuration the session did
not run, and the values that differ are precisely the ones nobody can look up
later: untracked, and specific to a bench that may have been rebuilt since.

### The race was not reproduced, and could not be, once it was fixed

P3a's closing criterion asked for the slow-resolution race to be provoked in
both directions — start the cap a few seconds after the runner, and the runner
after the cap — and for the gate to refuse each time. That was not done
literally, and this records why, so nobody later reads the checklist against the
history and concludes a step was skipped.

The race the criterion describes is a window: LabRecorder resolves its stream
list while the marker outlet does not yet exist, records EEG alone, and nothing
notices. The fix closes that window by construction rather than by detecting it.
`build_live_acquisition` creates the marker outlet **before** the recorder that
drives `update`, so by the time LabRecorder is asked to resolve anything, the
outlet has already been on the network — no ordering of cap, runner and
LabRecorder can produce the interleaving the criterion asks for. Provoking it
would require deliberately building the layer in the wrong order, which tests a
configuration the composition root cannot produce.

What replaced it is stronger evidence of the same property. The gate now takes a
probe recording and refuses unless LabRecorder actually subscribed to the marker
outlet, which is the *symptom* the race would have caused, whatever its cause —
a slow network, a firewall, a restarted LabRecorder, a stream list resolved at
an unlucky moment. On hardware the negative paths all refuse with exit 3 and the
failing step named: EEG stream missing, RCS unreachable, and nothing subscribed.
The positive path was confirmed end to end, with both streams in the XDF.

The unsatisfiable-check lesson applies here too. A criterion phrased as
"reproduce the bug" can become impossible to satisfy the moment the bug is fixed
structurally, and a phase should not be held open waiting for it. What matters
is whether the property holds, not whether the original symptom can still be
staged.

## P3b — reading a session back

### pyxdf's clock synchronisation broke the timestamp invariant

The first run of `inspect_session.py` against the hardware session reported all
34 pairs matched and all 34 disagreeing on their timestamps, by 11 to 16
microseconds each. The alignment was right and the timestamps were wrong, which
is a suspicious combination: the marker and the log line are written from a
single variable in `EventRecorder.record`, so they cannot differ.

They did not. `pyxdf.load_xdf` defaults to `synchronize_clocks=True`, which
applies the clock-offset measurements LabRecorder records between the recording
host and each stream's host, and that rewrote every marker timestamp by a few
microseconds. Across two machines the correction is essential. Here every
stream is stamped from one process's `local_clock` on one machine, so there is
nothing to correct and the correction is pure noise — noise that happens to
destroy the one equality this system guarantees end to end.

`load_streams` therefore turns off both of pyxdf's rewriting passes.
`dejitter_timestamps` is off for the same class of reason: it replaces a
regular stream's timestamps with a regression line, which would move epoch
onsets away from the instants actually recorded. Both are parameters, so a
genuinely multi-host setup can opt in.

The check stayed exact rather than gaining a tolerance to hide this. An exact
comparison found a real rewrite within seconds of first running; a tolerance of
"a few microseconds" would have swallowed it and every future one. There is a
`--timestamp-tolerance`, defaulting to 0, for a setup that earns it.

### Undecodable markers are a category, not a subtraction

A marker whose text will not decode has no name to match on. The tempting
implementation drops it, which makes the event behind it appear as an event
with no marker — putting a corrupt payload and a lost marker sample on the same
line of the report, with very different causes and fixes.

Instead an undecodable marker consumes its position in the alignment, the event
it lands on is reported as *attributed to* it, and both counts are printed
separately. Attribution is positional and is labelled as such, because without
a name it is an inference rather than a match.

### The anchor has three outcomes, and two of them refuse

The reconciliation window starts at `RECORDING_CONFIRMED`. That event can be
missing — a session that never got a confirmed recording — or appear more than
once, which is what a session that stalled and was started again looks like.

Neither is resolved by guessing. Falling back to "the start of the file" would
produce a report full of events without markers, reading as catastrophic data
loss rather than as a session that never recorded; picking the first of two
would reconcile against whichever recording happened to come first. Both are
`AnchorStatus` values with their own message and exit code 3, and `--anchor-seq`
is how a reader chooses. Verified against the hardware session by removing and
by duplicating the anchor.

### What the window's ends mean

Events before the anchor and after the last matched marker are reported, but
they are not faults: recording starts part-way through a session and stops
before it ends. The first hardware session has 12 events before and 10 after,
against 34 markers and 56 rows, and is completely healthy.

The end of the window is the *last matched marker* rather than
`RECORDING_STOPPED`. LabRecorder stops writing at `stop`, so the last few
events before that signal may legitimately have no marker — a race, not a lost
sample. Anchoring the end on the last marker makes a gap in the middle the only
thing reported, which is the only thing that is genuinely wrong.

---

## P4 — the GUI on PySide6, and the input layer

### The testability split was drawn before the first widget

A GUI is the first deliverable here that cannot be fully asserted headlessly,
and the failure mode of getting that wrong is gradual rather than sudden: the
logic ends up inside a `QWidget`, and the only way left to check it is a person
looking at a screen.

So the boundary was decided first and the pure modules were written first. Five
modules hold every decision — `inputs/key_map.py`, `ui/config.py`,
`ui/eeg_buffer.py`, `ui/metrics.py`, `ui/session_bridge.py` — and four Qt
modules hold only translation and rendering. What that buys is concrete: the
device separation, the abort window, the `nominal_srate == 0` fallback, the
jitter arithmetic, the stall alarm and every number on the status panel are
ordinary unit tests.

`tests/test_architecture.py` enforces it two ways, because the AST check alone
is not enough: it also imports the five modules for real and asserts that no
toolkit turned up in `sys.modules`, which is the only thing that catches a
transitive reach.

### A held-down `ESC` would have aborted the session

The abort is two presses inside two seconds. Auto-repeat produces presses
milliseconds apart, so anything leaning on the key — a stuck key, a book on the
keyboard, a researcher resting a hand — satisfies that condition immediately.

`QtKeySource` drops `event.isAutoRepeat()` presses before the mapper sees them.
It is one line, it is in the Qt shim because `isAutoRepeat` is a Qt fact, and
it is the reason the mapper can safely treat two presses sharing one timestamp
as a genuine double press — which it must, since arrival stamps are
non-decreasing and no assertion anywhere may require two inputs to differ in
time.

### Only time disarms the abort

The alternative considered was disarming on any other key press: `ESC` then
`SPACE` reads like somebody changing their mind. It was rejected because the
two failures are not symmetric. A banner that stays up for its two seconds
costs a moment of confusion. A banner that vanished while the mapper was still
armed would be a lie about the state of the abort, and the next `ESC` would
stop a session the researcher believed they had un-armed.

### A top-row digit reports why it did nothing

`KeypadModifier` is the whole of the device separation, and its failure mode is
silence: the subject's `2` and the researcher's `2` are the same key code, so a
press on the wrong one simply does nothing. "I pressed 2 and nothing happened"
has to be answerable without reading the source, so a digit that *would* have
been a valence with the modifier comes back as an `IgnoredKey` carrying the
explanation, and the event console prints it.

### The 5 ms drain timer forced a change to `HeadlessRunner.step`

P2 recorded that the Qt build would drive `step()` from a `QTimer` and that
"nothing else about this file changes". That turned out to be wrong by one
argument.

`step()` called `bus.pump(transport, timeout=config.loop_tick_s)`, which blocks
up to one tick waiting for a first message. That is exactly right headlessly —
it is what paces the loop, since nothing else would. Under a `QTimer` of the
same period it is a 5 ms blocking wait on every 5 ms tick: the main thread
would spend essentially all of its time inside `poll`, and paint events and the
viewer's own 30 ms timer would be starved by the loop whose entire purpose is
responsiveness.

`step(poll_timeout=None)` keeps the headless default and lets the window pass
`0.0`. The measurement is in the soak below.

### Windows' timer resolution would have made the 5 ms loop a 15 ms loop

`QTimer` defaults to `Qt.TimerType.CoarseTimer`, which Windows rounds to the
system tick — about 15.6 ms. A 5 ms drain timer asked for coarsely runs at
roughly a third of its nominal rate, and the jitter counter would have
faithfully reported that as the truth, which it is: the loop really would have
been that slow. Both timers are `PreciseTimer`.

### The GUI watches the session without the runner knowing

The window needs things the runner keeps to itself — what arrived last, how
long ago, whether the recording is running — and the obvious route, adding
observer hooks to `HeadlessRunner`, would have put GUI-shaped concerns into the
layer that must stay headless.

Everything already passes through two choke points. Every input crosses
`EventBus.publish`, so `ObservingEventBus` subclasses it and keeps a bounded
copy. Every command crosses `Transport.send`, so `ObservedTransport` wraps it.
The runner takes both as the ordinary bus and the ordinary transport and cannot
tell.

The recording indicator falls out of the same idea: it is derived from the
`RECORDING_*` signals on the bus rather than by asking the recorder, which is
why it works unchanged under `NullRecorder` and why `ui/` needs no import of
`acquisition/`.

### Reply latency is measurable from ordinary traffic, and is not network latency

The status panel had to show an RTT, and P5 owns the `PING` heartbeat. It turns
out no heartbeat is needed for a number: a command's `sender_time` and its
reply's `received_at` are both readings on *this* machine's clock, matched
through `in_reply_to`. The difference is a genuine interval.

What it is not is network latency. It is a full command-to-reply round trip and
includes whatever the robot spent thinking — the simulator's
`instruction_delay_s` is inside it. The tile is labelled "reply latency" and
the tooltip says so. P5's `PING`/`PONG` will give the same tracker a pair whose
robot-side cost is near zero, which is the measurement that deserves the name
RTT.

### Closing the window is an abort, not an exit

A window has a close button and a session has a recording that cannot be
recovered. `closeEvent` refuses the close, publishes `ABORT`, and the window
closes itself once `RECORDING_STOPPED` says the file was flushed — the same
path, and the same 30 s bound, as the headless runner's Ctrl-C.

This is Consequence 4 applied to a new trigger: the abort does not wait for the
robot, it does wait for the recorder, and those are different things.

### The viewer is not a gate

The acquisition gate refuses a session whose marker stream is not confirmed to
be recorded. The EEG viewer looks superficially similar — it also resolves a
stream by name and can fail — and it is deliberately not a gate. It is a
monitor; a failure shows the reason inside the widget and the session runs. A
missing viewer costs the researcher a display, and refusing a session over it
would cost the session.

For the same reason `--no-lsl` does not turn it off. `--no-lsl` disables the
marker outlet and the recording, which are outlets. The viewer is an inlet, and
`--no-eeg-view` is what skips it.

### The soak needed a flag that closes the window, and it is tied to the other one

An unattended thirty-minute run has to terminate, and a real session must not:
the researcher has just spent it watching the subject, and `DONE` — or the
reason it is not `DONE` — should be on the screen when they look back.

`close_when_done` is therefore set only by `--auto-operator`, which is already
the development-only flag that makes a session press its own keys. The two
belong to the same situation: nobody is there.

### What the thirty-minute soak measured

Configuration: the robot simulator on a 180-trial playlist of 9.5 s stimuli
with 15 ms simulated link latency and 8 ms jitter, `scripts/synthetic_eeg.py`
publishing 16 channels at 250 Hz, and the GUI under `--no-lsl --auto-operator`
with the viewer attached. 1724 s, 180 trials, finished in `DONE`.

**Drain loop** — 335,884 ticks, 194.9 Hz against a 200 Hz target. Median
5.02 ms, p95 8.9 ms, p99 11.7 ms, worst 41.0 ms. 6,949 ticks (2.1%) took longer
than 10 ms; three exceeded 20 ms and none exceeded 50 ms. The 5 ms target is
therefore met at the median and missed by a few milliseconds in the tail, which
is what a non-real-time OS gives — and it bounds how late an event is noticed,
not how accurately it is stamped, since arrival stamps are taken in the reader
thread before anything queues.

**EEG viewer** — 55,157 frames at 32.0 Hz against the 30 ms timer's 33.3.
Median 30.4 ms, p99 36.8 ms, worst 39.6 ms; **zero frames over 45 ms** across
the whole run. 430,906 samples pulled in 1724 s is 249.9 Hz, so the viewer
consumed the 250 Hz stream in real time with no backlog. The two timers stayed
independent: the drain loop's worst tick did not produce a late frame.

**Events** — 1,180 published on the bus, **0 dropped**: none to a full queue,
none to observer overflow, and all 1,180 seen by the GUI. `events.jsonl` holds
2,451 rows of which exactly 1,180 are arrivals, so nothing was lost between the
bus and the file. `seq` runs 1 to 2,451 with no gaps, stamps are non-decreasing,
and 1,298 adjacent pairs share a timestamp — the burst property is exercised
heavily by a session this long, and nothing anywhere treated a same-stamp pair
as a duplicate. Zero unhandled arrivals, zero stall warnings, zero failed sends.

**Reply latency** — 32 matched, 0 unmatched, median 36.9 ms against a 15 ms
simulated link. The difference is the robot's own processing plus jitter, which
is exactly why the tile does not say RTT.

What the soak does not cover, and should not be read as covering: LabRecorder,
since `--no-lsl` means the recorder was `NullRecorder`, so the recorder worker
thread's contribution to loop jitter is absent — that path was verified on
hardware in P3a. Nor real key presses, since `--auto-operator` publishes
straight to the bus; the input layer is covered by unit tests instead.

The first run of this soak is the reason `SessionMonitor.latency` no longer has
a default. It reported 0 matched replies out of 361, which is how the two-
tracker wiring bug was found — a bug both unit-tested halves were individually
innocent of.
