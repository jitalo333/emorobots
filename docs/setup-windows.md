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

## Line endings and encodings

Windows editors and PowerShell output redirection prepend a UTF-8 BOM to files.
`scripts/poke_robot.py` strips a leading BOM from each input line for that
reason, so a command script produced by `Out-File` or `>` still works. Anything
else that reads a piped script should do the same.
