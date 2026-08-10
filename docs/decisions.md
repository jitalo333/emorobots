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
