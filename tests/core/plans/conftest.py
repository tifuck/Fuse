"""Fixture times follow the clock, real offers and peak hours the calendar:
without this a test would give another answer on another day."""

import pytest

from app.plan_usage import rules


@pytest.fixture(autouse=True)
def standard_rates(monkeypatch):
    monkeypatch.setattr(rules, "OFFERS", ())
    monkeypatch.setattr(rules, "PEAK", {})
