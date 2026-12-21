"""Historical estimates use the measured quota, not elapsed time or spend share."""
import json

from app import db
from app.plan_usage import catalog, cycles, views
from tests.core.auth._support import sign_in, web_client
from tests.core.plans._support import account, at, epoch, event, reading
from tests.core.usage._support import user


def _plan(tier="pro"):
    catalog.ensure_seed()
    return db.fetchone("SELECT id FROM sub_plans WHERE provider='claude' AND tier=?", (tier,))["id"]


def _cycle(plan, reset, day, pct, cost, *, k="7d", provider="claude", clean=1, closed=1):
    db.execute("""INSERT INTO quota_cycles (provider, plan_id, k, reset_at, start_at, end_at, computed_at,
                  closed, clean, pct_clean, cost_clean, tok_in, tok_cache_read, tok_cache_write, tok_out)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (provider, plan, k, reset, day + "T00:00:00Z", day + "T21:00:00Z", db.now(),
                closed, clean, pct, cost * 1_000_000, 600, 200, 100, 100))


def test_history_weights_quota_and_keeps_gaps_and_retired_tiers(fresh_db):
    pro = _plan()
    _cycle(pro, 1, "2024-01-02", 10, 20)
    _cycle(pro, 2, "2024-01-02", 40, 40)
    _cycle(pro, 3, "2024-01-03", 4.99, 500)
    _cycle(pro, 4, "2024-01-04", 35, 100, clean=0)
    _cycle(pro, 5, "2024-01-05", 25, 15, closed=0)
    _cycle(pro, 6, "2024-01-06", 10, 50, provider="chatgpt")
    _cycle(pro, 7, "2024-01-06", 10, 2, k="5h")
    other = _plan("max")
    _cycle(other, 8, "2024-01-06", 50, 50)
    tiers = views.history(1, False)["tiers"]
    assert set(tiers) == {pro, other}
    weekly, short = tiers[pro]
    assert short["k"] == "5h" and weekly["k"] == "7d"
    (total,) = weekly["series"]
    assert total == {"model": None, "usd": 100, "tokens": 4000, "confidence": "medium", "points": [
        {"day": "2024-01-02", "usd": 120, "tokens": 4000, "open": False},
        {"day": "2024-01-05", "usd": 60, "tokens": 4000, "open": True},
    ]}
    assert not views.history(1, False, 180)["tiers"]


def test_same_tier_history_keeps_free_paid_and_unknown_periods_private(fresh_db):
    pro = _plan()
    uid, cred = account()
    stranger, other = account()
    for cid in (cred, other):
        with db.tx() as conn:
            catalog.note_plan(conn, cid, "claude", "pro", "2024-01-01T00:00:00Z")
    catalog.set_account(cred, plan_id=pro, price_micros=0, period_months=1, fuse_only=True)
    catalog.set_account(cred, plan_id=pro, price_micros=60_000_000, period_months=3, fuse_only=True,
                        changed_at="2024-01-03T00:00:00Z")
    for reset, cid, day, cost in [(1, cred, "2024-01-02", 20), (2, cred, "2024-01-03", 15),
                                  (3, other, "2024-01-03", 10)]:
        _cycle(pro, reset, day, 10, cost)
        db.execute("UPDATE quota_cycles SET credential_id=?, model_mix=? WHERE reset_at=?",
                   (cid, json.dumps({"m": cost * 1_000_000}), reset))

    def periods(viewer, admin=False):
        (meter,) = views.history(viewer, admin)["tiers"][pro]
        assert meter["series"][0]["usd"] == 150
        assert "measured_pct" not in json.dumps(meter["series"])
        return meter["accounts"]

    free, paid = periods(uid)
    assert free["monthly_usd"] == 0 and free["end"] == paid["start"]
    assert paid["monthly_usd"] == 20 and paid["end"] is None
    assert [p["series"][1]["usd"] for p in (free, paid)] == [200, 150]
    (point,) = free["series"][1]["points"]
    assert (point["measured_pct"], point["cache_share"]) == (10, 0.2)
    (unknown,) = periods(stranger)
    assert unknown["account_id"] == other and unknown["monthly_usd"] is None
    assert len(periods(stranger, True)) == 3

    body = {"price_usd": 12, "period_id": free["period_id"], "period_months": 1}
    with web_client() as client:
        sign_in(client, stranger)
        assert client.post(f"/plans/account/{cred}", json=body).status_code == 404
        assert client.post(f"/plans/account/{other}", json=body).status_code == 404
        sign_in(client, uid)
        assert client.post(f"/plans/account/{cred}", json={**body, "price_usd": -1}).status_code == 400
        assert client.post(f"/plans/account/{cred}", json=body).status_code == 200
    corrected, unchanged = periods(uid)
    assert corrected["monthly_usd"] == 12 and corrected["series"] == free["series"]
    assert unchanged == paid


def test_history_attributes_only_single_model_cycles_and_keeps_donors_private(fresh_db):
    pro = _plan()
    uid, cred = account()
    for i, models in enumerate([("opus",), ("fable",), ("opus", "fable")]):
        start = i * 360
        win = {"k": "5h", "span": 18000, "reset": epoch(start + 300)}
        reading(cred, start, [{**win, "pct": 0}])
        for j, model in enumerate(models):
            event(uid, cred, start + 5 + j, 1_000_000, model=model)
        reading(cred, start + 30, [{**win, "pct": 10 * (i + 1)}])
    cycles.build(cred)
    db.execute("UPDATE quota_cycles SET plan_id=? WHERE credential_id=?", (pro, cred))
    other = user("other@core.test")
    for viewer, admin in [(uid, False), (other, True)]:
        (meter,) = views.history(viewer, admin, 7)["tiers"][pro]
        assert {s["model"]: s["usd"] for s in meter["series"]} == {None: 6.6667, "opus": 10, "fable": 5}
        assert [s["cycles"] for s in meter["series"][1:]] == [2, 2]
    with web_client() as client:
        url = "/plans/history.json"
        assert client.get(url).status_code == 401
        sign_in(client, other)
        assert client.get(url + "?days=-1").status_code == 400
        public = client.get(url).json()
        assert public["tiers"][str(pro)][0]["series"] == meter["series"][:1]
        assert not any(key in json.dumps(public) for key in ("opus", "fable", "credential", "pct_clean", "model_mix"))
