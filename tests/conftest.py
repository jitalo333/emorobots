"""Shared fixtures. Reusable helpers live in ``tests/helpers.py``."""

from __future__ import annotations

import itertools

import pytest

from emorobots.core.messages import MessageFactory
from helpers import FakeClock


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def pc_factory(fake_clock: FakeClock) -> MessageFactory:
    counter = itertools.count()
    return MessageFactory(
        sender="pc", now=fake_clock, new_id=lambda: f"pc-{next(counter):04d}"
    )


@pytest.fixture
def robot_factory(fake_clock: FakeClock) -> MessageFactory:
    counter = itertools.count()
    return MessageFactory(
        sender="robot", now=fake_clock, new_id=lambda: f"rb-{next(counter):04d}"
    )
