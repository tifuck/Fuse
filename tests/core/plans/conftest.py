"""Fixture times follow the clock, real offers and peak hours the calendar:
without this a test would give another answer on another day."""

import pytest

from app import db
from app.plan_usage import cycles, rules


@pytest.fixture
def fresh_db(fresh_db, monkeypatch):
    """The shared schema keeps schema_meta even when its readings are gone."""
    monkeypatch.setattr(cycles, "_last_id", 0)
    monkeypatch.setattr(cycles, "_close_at", {})

    def clear_markers():
        db.execute("DELETE FROM schema_meta WHERE key IN (?, ?) OR key LIKE ? OR key LIKE 'reprice_pending:%'",
                   (cycles.PRICES_KEY, cycles.RETRY_KEY, cycles.REBUILD_PREFIX + "%"))

    clear_markers()
    try:
        yield fresh_db
    finally:
        clear_markers()


@pytest.fixture(autouse=True)
def standard_rates(monkeypatch):
    monkeypatch.setattr(rules, "OFFERS", ())
    monkeypatch.setattr(rules, "PEAK", {})
