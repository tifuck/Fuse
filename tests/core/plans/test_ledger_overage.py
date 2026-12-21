"""Billing evidence, cap intervals and plan boundaries in subscription totals."""

import json

import pytest

from app import db
from app.plan_usage import catalog, ledger, reports
from ._support import account, at, epoch, event, reading


@pytest.mark.parametrize("short_write", [50, 100], ids=["mixed", "5m"])
def test_claude_cache_ttl_is_not_a_billing_lane(fresh_db, short_write):
    uid, cred = account()
    for t, pct in [(0, 10), (10, 10), (20, 12)]:
        reading(cred, t, [{"k": "5h", "reset": epoch(300), "pct": 100},
                          {"k": "7d", "reset": epoch(7 * 1440), "pct": pct}])
    for t in (5, 15, 25):
        db.record_usage(uid, None, cred, "opus", {"prompt_tokens": 200, "cache_write_tokens": 100,
                        "cache_write_5m_tokens": short_write}, at(t), provider="claude")
    flat = ledger.summarize([cred], at(0), at(10))[cred]
    assert flat["first"] is None and flat["uncertain"]
    spill = ledger.summarize([cred], at(10), at(20))[cred]
    assert spill["first"] == at(15) and not spill["uncertain"]
    pending = ledger.summarize([cred], at(20), at(30))[cred]
    assert pending["first"] == at(25) and pending["uncertain"]
    assert reports.breakdown(cred, at(0), at(30), plan_only=True)["totals"]["cache_write"] == 200
    assert reports.breakdown(cred, at(0), at(30))["totals"]["cache_write"] == 300


def test_nanogpt_subscription_lane_overrides_flat_cap(fresh_db):
    uid, cred = account("nanogpt")
    for t in (0, 10):
        reading(cred, t, [{"k": "5h", "pct": 100}])
    db.record_usage(uid, None, cred, "m", {"billing_lane": "subscription", "prompt_tokens": 50},
                    at(5), provider="nanogpt")
    summary = ledger.summarize([cred], at(0), at(10))[cred]
    assert summary["first"] == at(5) and not summary["uncertain"]


def test_consecutive_flat_caps_need_evidence_on_each_plan(fresh_db):
    catalog.ensure_seed()
    uid, cred = account()
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "claude", "pro", at(0))
        catalog.note_plan(conn, cred, "claude", "max", at(10))
    for t in (0, 10, 20):
        reading(cred, t, [{"k": "5h", "pct": 100}], plan="pro" if t == 0 else "max")
    event(uid, cred, 5, 1_000_000)
    event(uid, cred, 10, 2_000_000, model="fable")
    event(uid, cred, 15, 4_000_000, model="fable")
    summary = ledger.summarize([cred], at(0), at(20))[cred]
    assert summary["cost"] == summary["current_cost"] == 2_000_000
    assert summary["current_first"] == at(10)


def test_long_cap_history_counts_gaps_and_reset_boundaries_once(fresh_db, monkeypatch):
    uid, cred = account()
    _, other = account(uid=uid)
    with db.tx() as conn:
        conn.executemany("INSERT INTO quota_readings (credential_id, provider, taken_at, windows) VALUES (?,?,?,?)",
                         [(cred, "claude", at(t), json.dumps([{"k": "5h", "pct": 100, "reset": epoch(t + 2)}]))
                          for t in range(0, 780, 3)])
    for t in (0, 384, 768):
        event(uid, cred, t, 1_000_000)
        event(uid, cred, t + 1 / 60, 8_000_000)
        event(uid, cred, t + 2, 2_000_000)
    event(uid, other, 385, 4_000_000)
    start, end = at(0), at(780)
    fetch, sizes = db.fetchall, []

    def measured(sql, args=()):
        sizes.append(len(args))
        return fetch(sql, args)

    monkeypatch.setattr(db, "fetchall", measured)
    summaries = ledger.summarize([cred, other, cred], start, end)
    assert len(sizes) < 10 and max(sizes) < 1000
    assert summaries[cred]["cost"] == 9_000_000 and summaries[other]["cost"] == 4_000_000
    assert reports.breakdown(cred, start, end, plan_only=True)["totals"]["requests"] == 6
    assert sum(h[1] for h in ledger.hourly(cred, start, end)) == 9
