"""Interpreter version gate for the whole package.

CLAUDE.md makes Python 3.11 a contract rather than an observation: 3.12+ accepts
code that 3.11 rejects, so a suite run on a newer interpreter can pass while the
target environment cannot even import the package. ``requires-python`` in
``pyproject.toml`` covers installs; this module covers *runs*, including the
common case of running straight from a clone via ``pythonpath = ["src"]``, where
no install ever happens and no metadata is consulted.

Dependency constraints: standard library only, and no imports from anywhere else
in the package. It is imported by ``emorobots/__init__.py`` before anything
else, so it must not be able to fail for any reason other than the version.
"""

from __future__ import annotations

import sys
from typing import Final

#: Inclusive lower bound on ``sys.version_info[:2]``.
MIN_PYTHON: Final[tuple[int, int]] = (3, 11)

#: Exclusive upper bound. Mirrors ``requires-python`` in ``pyproject.toml``;
#: the two must be changed together.
MAX_PYTHON_EXCLUSIVE: Final[tuple[int, int]] = (3, 12)


class UnsupportedPythonError(RuntimeError):
    """Raised at import time when the running interpreter is not supported."""


def _format(version: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in version)


def check_python_version(
    version: tuple[int, ...] | None = None,
    executable: str | None = None,
) -> None:
    """Raise :class:`UnsupportedPythonError` unless running a supported Python.

    Both arguments exist so the check can be tested against interpreters other
    than the one running the tests; production callers pass neither.
    """
    running = tuple(version if version is not None else sys.version_info[:3])
    running_exe = executable if executable is not None else sys.executable

    if MIN_PYTHON <= running[:2] < MAX_PYTHON_EXCLUSIVE:
        return

    raise UnsupportedPythonError(
        f"emorobots requires Python >={_format(MIN_PYTHON)},"
        f"<{_format(MAX_PYTHON_EXCLUSIVE)}, but this interpreter is "
        f"{_format(running)} at {running_exe!r}.\n"
        "Python 3.11 is a contract, not a preference: newer interpreters accept "
        "code that 3.11 rejects, so results from this interpreter would not "
        "carry over to the target environment.\n"
        "Run the 'emorobots' environment's interpreter by its full path. "
        "'conda activate emorobots' is a silent no-op in a non-interactive "
        "shell, which is how the wrong interpreter usually gets this far. "
        "See docs/setup-windows.md for the path on this machine."
    )
