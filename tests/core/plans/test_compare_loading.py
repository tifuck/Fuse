"""Compare reads the same tiers without loading account usage."""

import json

import pytest

from app import db
from app.plan_usage import catalog, views
from tests.core.auth._support import sign_in, web_client
from tests.core.plans._support import account, at, reading
from tests.core.plans.test_views_accuracy import DAY, WEEK, _cycle, plan


@pytest.mark.parametrize("code,price", [("prolite", 100), ("pro", 200), ("promax", 500)])
def test_compare_uses_codex_list_prices_without_loading_the_ledger(fresh_db, monkeypatch, code, price):
    catalog.ensure_seed()
    uid, cid = account("chatgpt")
    with db.tx() as conn:
        catalog.note_plan(conn, cid, "chatgpt", code, at(-100))
        pid = catalog.match(conn, "chatgpt", code)
    catalog.set_account(cid, plan_id=pid, price_micros=7000000, period_months=1, fuse_only=True)
    _cycle((uid, cid, pid), (0, 30, 3, 1), provider="chatgpt")
    _, other = account()
    reading(other, 0, [{"k": "7d", "span": WEEK, "pct": 10}])
    for cred in (cid, other):
        db.execute("INSERT INTO schema_meta(key, value) VALUES (?, ?)",
                   (f"plan-change:{cred}:10:1:7d", json.dumps({"k": "7d", "period": cred})))
    with web_client() as client:
        sign_in(client, uid)
        full = client.get("/plans.json").json()
        assert full["accounts"][0]["plan"]["monthly_usd"] == 7
        monkeypatch.setattr(views.ledger, "summarize", lambda *a: pytest.fail("Compare read the ledger"))
        summary = client.get("/plans.json?view=compare").json()
    assert "totals" not in summary and summary["tiers"] == full["tiers"]
    (mine,) = summary["accounts"]
    assert mine["id"] == cid and "month" not in mine and "price_usd" not in mine["plan"]
    assert [e["period"] for e in mine["changes"]] == [cid]
    (tier,) = summary["tiers"]
    assert tier["monthly_usd"] == price and tier["confirmed"] and "inferred" not in tier


def test_append_reuses_full_read_but_preserves_caps_and_pending_omissions(plan, monkeypatch):
    uid, cid, _ = plan
    full = {"k": "7d", "span": WEEK, "pct": 20, "cap": 100}
    short = {"k": "5h", "pct": 5}
    for day in range(1, 4):
        reading(cid, day * DAY, [full, short])
    now = views.time.time()
    views._readings(now)
    parsed = []
    observe = views.observations

    def count(rows):
        parsed.append(len(rows))
        return observe(rows)

    monkeypatch.setattr(views, "observations", count)
    reading(cid, 4 * DAY, [{**full, "cap": None}, short])
    views._readings(now)
    assert parsed == [2]
    reading(cid, 5 * DAY, [{**full, "cap": 200}])
    _, starts, breaks = views._readings(now)
    assert starts[cid] == {"7d": at(5 * DAY), "5h": ""}
    assert breaks[cid] == {"7d": [at(5 * DAY)]}
    reading(cid, 6 * DAY, [{**full, "cap": 200}])
    _, starts, breaks = views._readings(now)
    assert "5h" not in starts[cid] and breaks[cid]["5h"] == [at(5 * DAY)]


def test_compare_grades_discarded_movement_by_size_without_repricing(plan):
    uid, cid, _ = plan
    for day in range(1, 5):
        _cycle(plan, (day, 50, 5, 1))
    _cycle(plan, (5, 10, 1, 1))
    db.execute("UPDATE quota_cycles SET clean=0, pct_clean=0, cost_clean=0, parts='[]' WHERE credential_id=? AND pct_total=10", (cid,))
    (small,) = views.page(uid, False, compare_only=True)["tiers"]
    assert small["confidence"] == "high" and not small["limited"]
    db.execute("UPDATE quota_cycles SET pct_total=80 WHERE credential_id=? AND clean=0", (cid,))
    (large,) = views.page(uid, False, compare_only=True)["tiers"]
    assert large["confidence"] == "low" and large["limited"] and large["reasons"] == ["coverage"]
    assert small["possible_usd"] == large["possible_usd"]


def test_sparse_secondary_limit_does_not_override_the_month(plan):
    uid, _, _ = plan
    for day in range(1, 5):
        _cycle(plan, (day, 50, 5, 1))
    _cycle(plan, (5, 10, 1, 1), k="5h", span=18000)
    (tier,) = views.page(uid, False, compare_only=True)["tiers"]
    assert tier["windows"]["5h"]["limited"]
    assert tier["confidence"] == "high" and not tier["limited"] and not tier["reasons"]
