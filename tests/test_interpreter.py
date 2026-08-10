"""The Python 3.11 contract, checked both in the abstract and on this run.

The bug this guards against is not hypothetical: P0's suite passed on 3.13 while
``core/messages.py`` could not be imported on 3.11 at all. A green suite on the
wrong interpreter is worse than a red one.
"""

from __future__ import annotations

import sys

import pytest

from emorobots._interpreter import (
    MAX_PYTHON_EXCLUSIVE,
    MIN_PYTHON,
    UnsupportedPythonError,
    check_python_version,
)


@pytest.mark.parametrize("version", [(3, 11, 0), (3, 11, 15), (3, 11, 99)])
def test_supported_versions_pass(version: tuple[int, ...]):
    check_python_version(version=version, executable="/fake/python")


@pytest.mark.parametrize(
    "version", [(2, 7, 18), (3, 10, 14), (3, 12, 0), (3, 13, 2), (4, 0, 0)]
)
def test_unsupported_versions_raise(version: tuple[int, ...]):
    with pytest.raises(UnsupportedPythonError):
        check_python_version(version=version, executable="/fake/python")


def test_the_error_names_the_interpreter_that_was_actually_used():
    """A version alone does not tell you *which* python got picked up."""
    with pytest.raises(UnsupportedPythonError, match=r"/wrong/python"):
        check_python_version(version=(3, 13, 2), executable="/wrong/python")


def test_the_error_explains_the_conda_activate_trap():
    """The usual cause is an activation that silently did nothing."""
    with pytest.raises(UnsupportedPythonError, match=r"conda activate"):
        check_python_version(version=(3, 13, 2), executable="/wrong/python")


def test_bounds_match_the_documented_contract():
    assert MIN_PYTHON == (3, 11)
    assert MAX_PYTHON_EXCLUSIVE == (3, 12)


def test_this_suite_is_running_on_the_contract_interpreter():
    """Deliberately a hard failure, not a skip.

    Running the suite on anything but 3.11 produces results that say nothing
    about the target environment, so it must be impossible to do so quietly.
    """
    assert sys.version_info[:2] == MIN_PYTHON, (
        f"the suite is running on Python {sys.version.split()[0]} at "
        f"{sys.executable!r}; see docs/setup-windows.md"
    )
