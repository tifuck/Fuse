"""Claude's two cache lifetimes share one write count in the ledger."""

import pytest

from app import db
from app.plan_usage import ledger
from tests.core.usage._support import api_key, cost_sums, rollup_drift
from ._support import account, at


def test_mixed_writes_keep_the_full_prompt_tier_and_event_price(fresh_db):
    uid, cred = account()
    key = api_key(uid)
    usage = {"prompt_tokens": 120, "cached_tokens": 10, "cache_write_tokens": 100,
             "cache_write_5m_tokens": 40, "completion_tokens": 5, "usage_status": "complete"}
    db.record_usage(uid, None, cred, "m", usage, at(1), provider="claude", key_id=key)
    tier = {"min_prompt_tokens": 120, "input_rate": 4_000_000, "cache_write_rate": 8_000_000}
    db.save_model_price("claude", "m", 2_000_000, 500_000, 10_000_000, None,
                        origin="default", cache_write_rate=4_000_000, tiers=[tier])
    db.record_usage(uid, None, cred, "m", usage, at(2), provider="claude", key_id=key)
    # 10 plain, 10 reads, 40 short writes, 60 hour writes, 5 output.
    expected = 40 + 5 + 200 + 480 + 50
    assert set(cost_sums().values()) == {expected}
    db.save_model_price("claude", "m", 1_000_000, 0, 0, None, cache_write_rate=1_000_000)
    rows = db.fetchall("SELECT pricing_known, estimated_cost_micros, cache_write_tokens, total_tokens "
                       "FROM usage_events ORDER BY id")
    assert [(r["pricing_known"], r["estimated_cost_micros"]) for r in rows] == [(0, 0), (1, expected)]
    assert all((r["cache_write_tokens"], r["total_tokens"]) == (100, 125) for r in rows)
    summary = ledger.summarize([cred], at(0), at(3))[cred]
    assert (summary["cost"], summary["unpriced"]) == (expected, 1)
    assert set(cost_sums().values()) == {expected} and rollup_drift() == {}


@pytest.mark.parametrize("origin,rate,count,expected", [
    ("default", 400_000, 2, 1),  # 0.25 + 0.40 rounds once
    ("manual", 3_000_000, 2, 6),
    ("manual", 0, 2, 0),
    ("manual", 10_000_000, db.SQLITE_INT_MAX, db.SQLITE_INT_MAX),
])
def test_mixed_write_rounding_and_manual_rates(fresh_db, origin, rate, count, expected):
    uid, cred = account()
    db.save_model_price("claude", "m", 200_000, None, 0, None, origin=origin, cache_write_rate=rate)
    db.record_usage(uid, None, cred, "m", {"prompt_tokens": count, "cache_write_tokens": count,
                    "cache_write_5m_tokens": 1}, provider="claude", key_id=api_key(uid))
    assert db.fetchone("SELECT pricing_known FROM usage_events")["pricing_known"] == 1
    assert set(cost_sums().values()) == {expected} and rollup_drift() == {}


@pytest.mark.parametrize("writes,short,rate", [(10, 11, 8_000_000), (12, 5, 8_000_000), (10, 5, None)])
def test_inconsistent_split_or_missing_hour_rate_is_not_a_known_zero(fresh_db, writes, short, rate):
    uid, cred = account()
    db.save_model_price("claude", "m", 4_000_000, None, 0, None, origin="default", cache_write_rate=rate)
    db.record_usage(uid, None, cred, "m", {"prompt_tokens": 10, "cache_write_tokens": writes,
                    "cache_write_5m_tokens": short}, at(1), provider="claude")
    assert ledger.summarize([cred], at(0), at(2))[cred]["unpriced"] == 1
    assert rollup_drift() == {}
