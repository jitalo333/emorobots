"""Both branches of the clock-source rule, without touching the environment.

Neither test depends on whether ``pylsl`` happens to be installed: one injects
a fake ``pylsl`` module, the other makes ``pylsl`` unimportable by binding it to
``None`` in ``sys.modules`` (which is what CPython's import machinery treats as
"this module is not available"). The fallback path is therefore reachable in CI
on a machine that has pylsl, and the LSL path is reachable on one that does not.
"""

from __future__ import annotations

import importlib.util
import sys
import time
import types

import pytest

from emorobots.core import clock


@pytest.fixture(autouse=True)
def _reset_module_clock():
    clock.reset_clock()
    yield
    clock.reset_clock()


def _fake_pylsl(value: float = 4321.5) -> types.ModuleType:
    module = types.ModuleType("pylsl")
    module.local_clock = lambda: value  # type: ignore[attr-defined]
    return module


def test_uses_pylsl_when_importable(monkeypatch):
    monkeypatch.setitem(sys.modules, "pylsl", _fake_pylsl())

    resolved = clock.resolve_clock()

    assert resolved.source == clock.CLOCK_SOURCE_LSL
    assert resolved.is_lsl is True
    assert resolved.now() == pytest.approx(4321.5)


def test_falls_back_when_pylsl_missing(monkeypatch):
    # Binding a name to None in sys.modules makes `import pylsl` raise
    # ImportError, so the fallback is reachable without uninstalling anything.
    monkeypatch.setitem(sys.modules, "pylsl", None)

    resolved = clock.resolve_clock()

    assert resolved.source == clock.CLOCK_SOURCE_FALLBACK
    assert resolved.is_lsl is False
    assert resolved.now() == pytest.approx(time.perf_counter(), abs=1.0)


def test_fallback_is_logged_as_a_warning(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "pylsl", None)

    with caplog.at_level("WARNING", logger="emorobots.core.clock"):
        clock.resolve_clock()

    assert any("pylsl is not importable" in record.message for record in caplog.records)


def test_clock_source_is_reported_for_session_metadata(monkeypatch):
    monkeypatch.setitem(sys.modules, "pylsl", _fake_pylsl())
    assert clock.clock_source() == clock.CLOCK_SOURCE_LSL

    clock.reset_clock()
    monkeypatch.setitem(sys.modules, "pylsl", None)
    assert clock.clock_source() == clock.CLOCK_SOURCE_FALLBACK


def test_process_clock_is_resolved_once(monkeypatch):
    monkeypatch.setitem(sys.modules, "pylsl", _fake_pylsl())
    first = clock.get_clock()

    # Removing pylsl afterwards must not change the clock mid-session: a
    # session that switched time domains halfway would be silently unalignable.
    monkeypatch.setitem(sys.modules, "pylsl", None)
    assert clock.get_clock() is first
    assert clock.clock_source() == clock.CLOCK_SOURCE_LSL


def test_set_clock_overrides_and_reset_restores(monkeypatch):
    injected = clock.Clock(now=lambda: 7.0, source="test.fixed")
    clock.set_clock(injected)

    assert clock.now() == 7.0
    assert clock.clock_source() == "test.fixed"

    clock.reset_clock()
    monkeypatch.setitem(sys.modules, "pylsl", None)
    assert clock.clock_source() == clock.CLOCK_SOURCE_FALLBACK


@pytest.mark.skipif(
    importlib.util.find_spec("pylsl") is None, reason="pylsl is not installed"
)
def test_real_pylsl_is_used_when_actually_installed():
    """The primary path, against the real library rather than a fake module.

    The fake-module test above proves the *branch* is taken; this proves the
    branch works — that liblsl loads, that ``local_clock`` is callable, and
    that what ``resolve_clock`` returns really is that function. An import that
    succeeds but whose native library fails to load would be caught here and
    nowhere else, and it would otherwise show up as a silent fallback to
    ``perf_counter`` in a real session.
    """
    import pylsl

    resolved = clock.resolve_clock()

    assert resolved.source == clock.CLOCK_SOURCE_LSL
    assert resolved.now() == pytest.approx(pylsl.local_clock(), abs=1.0)


def test_fallback_is_monotonic(monkeypatch):
    monkeypatch.setitem(sys.modules, "pylsl", None)
    resolved = clock.resolve_clock()

    readings = [resolved.now() for _ in range(200)]

    assert readings == sorted(readings)
