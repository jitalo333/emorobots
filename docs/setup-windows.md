# Setup — Windows development machine

Machine-specific companion to [CLAUDE.md](../CLAUDE.md). CLAUDE.md states the
contract (a Conda environment named `emorobots`, Python 3.11, and the rule that
the interpreter is invoked by full path); this file records what that means on
the current development machine. Nothing here is part of the specification, and
nothing here should be assumed by code.

## The environment

```bash
conda create -n emorobots python=3.11
conda activate emorobots
pip install -r requirements.txt
```

The environment currently in use is Python **3.11.15**.

## The interpreter path

On this machine, the environment's interpreter is:

```
C:\Users\alonso.valderrama.ex\AppData\Local\miniconda3\envs\emorobots\python.exe
```

Use that full path for anything non-interactive — scripts, CI, agent sessions.
`conda activate` only modifies the shell it runs in; in a non-interactive shell
it silently does nothing at all, and `python` keeps resolving to the system
interpreter (3.13 here). There is no error, no warning, and the suite still
runs — on the wrong interpreter.

If the path differs on another machine, find it with:

```bash
conda run -n emorobots python -c "import sys; print(sys.executable)"
```

## Running the checks

```bash
"C:\Users\alonso.valderrama.ex\AppData\Local\miniconda3\envs\emorobots\python.exe" -m pytest
```

```bash
"C:\Users\alonso.valderrama.ex\AppData\Local\miniconda3\envs\emorobots\python.exe" -m ruff check .
```

```bash
"C:\Users\alonso.valderrama.ex\AppData\Local\miniconda3\envs\emorobots\python.exe" -m mypy
```

## When the interpreter is wrong

Importing `emorobots` on anything outside `>=3.11,<3.12` raises
`UnsupportedPythonError` from `emorobots/_interpreter.py`, and
`tests/test_interpreter.py` fails rather than skips. Both are intentional: a
green suite on 3.13 says nothing about whether the code runs on the target, and
that exact situation cost a debugging session in P0.

## Encodings

PowerShell redirection (`>`, `Out-File`) and most Windows editors write files
with a UTF-8 BOM, which matters when piping a command script into
`scripts/poke_robot.py`. That case is already handled; see
[docs/decisions.md](decisions.md).

## Machine-local configuration

Three values are true of this bench and of nothing else: where recordings go,
what the amplifier calls itself, and how big the researcher's screen is. None
belongs in a versioned config file —
the same reason the interpreter path lives in this document rather than in
CLAUDE.md. They go in two untracked overlays, created by copying the templates
beside them:

```bash
cp config/experiment.local.yaml.example config/experiment.local.yaml
cp config/acquisition.local.yaml.example config/acquisition.local.yaml
cp config/ui.local.yaml.example config/ui.local.yaml
```

Each is merged over its versioned counterpart, key by key and section by
section, so write only what differs. `config/*.local.yaml` is gitignored; the
`.example` templates are versioned. The runner logs which keys an overlay
changed, and `session_metadata.json` records the overlay's SHA-256 alongside
the versioned file's, so a session can always be traced to the configuration
that produced it.

On this machine the two overlays hold:

```yaml
# config/experiment.local.yaml
output:
  root: C:/emorobots-data/sessions
```

```yaml
# config/acquisition.local.yaml
streams:
  eeg_name: X.on-102808-0117
```

`config/ui.local.yaml` is the third, and the only one whose right value cannot
be looked up — it has to be measured. The status panel exists to be read from
where the researcher actually sits during a session, which is next to the
subject and not at the desk. Sit there, look away, and check you can still read
the state; then set `fonts.state_pt` to whatever passed. The versioned default
of 44 pt suits a 24-inch monitor at desk distance and is too small for anything
further away.

The same file holds `window.fullscreen` and `window.screen_index`. Full screen
is worth turning on for a real session: there is no title bar to click, so
there is no way to un-focus the window and start silently dropping the
subject's key presses. The panel shows a focus indicator for exactly that
failure, but not being able to cause it is better than being told about it.

Forgetting any of the three is safe. The versioned `acquisition.yaml` ships the
placeholder `SET_ME_IN_acquisition.local.yaml`, which no amplifier publishes,
so the gate refuses with exit 3 and names the file to edit. A `root` that still
resolves under a path with spaces is refused the same way.

## The output root must live outside OneDrive

LabRecorder's remote-control `filename` command is plain text split on
whitespace, so a single space anywhere in the path truncates it silently and
the recording is written somewhere else. The check in
`acquisition/labrecorder.py` runs on the **absolute** path, which is what
matters here: the shipped `output.root` is `data/sessions`, which has no
whitespace of its own and resolves, from this clone, to

```
C:\Users\alonso.valderrama.ex\OneDrive - ACLARA\Desktop\emorobots\...
```

— which does. A real recording on this machine therefore needs an absolute root
with no spaces in it. Set `output.root` in **`config/experiment.local.yaml`**
(not in the versioned `experiment.yaml`, whose relative default is deliberate
and is fine for `--no-lsl` runs and the test suite):

```yaml
output:
  root: C:/emorobots-data/sessions
```

`--no-lsl` runs are unaffected: nothing goes over the RCS, so the path is never
whitespace-split.

## LabRecorder

Not installed on this machine as of P3a; the acquisition layer was developed
and tested against a synthetic LSL stream and fakes. Install it, enable the
remote control (`RCSEnabled=1` in `LabRecorder.cfg`, or the checkbox in the
GUI), and confirm the port answers:

```bash
"C:\Users\alonso.valderrama.ex\AppData\Local\miniconda3\envs\emorobots\python.exe" scripts/list_lsl_streams.py
```

That also prints every LSL stream on the network, which is where the cap's
exact stream name for `config/acquisition.local.yaml` comes from. The recorder
resolves EEG **by name** and refuses to choose between two candidates.

## Checking the acquisition gate

```bash
"C:\Users\alonso.valderrama.ex\AppData\Local\miniconda3\envs\emorobots\python.exe" scripts/check_acquisition.py --record 10
```

Exit 0 means a session would be allowed to start; exit 3 means it would be
refused, with the failing step named. No robot is involved, so a failure is
unambiguously an acquisition problem.

With no EEG cap available, a stand-in stream can be published from another
terminal — with the caveat in that script's docstring that it cannot reproduce
the resolution race the gate exists to catch:

```bash
"C:\Users\alonso.valderrama.ex\AppData\Local\miniconda3\envs\emorobots\python.exe" scripts/synthetic_eeg.py
```
