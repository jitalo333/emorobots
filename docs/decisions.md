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
