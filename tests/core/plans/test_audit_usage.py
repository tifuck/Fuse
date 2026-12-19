"""Historical plan estimates use real window bounds and remaining usage."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import accounts, db
from app.plan_usage import cycles, windows
from app.sources import keyed, lyber
from tests.core.usage._support import user
from ._support import T0, account, at, epoch, event, reading


@pytest.mark.parametrize("provider,month,days", [("lyber", 2, 28), ("ollama", 1, 31)])
def test_monthly_credits_cover_only_the_billing_period(fresh_db, monkeypatch, provider, month, days):
    uid, cred = account(provider)
    start = datetime(2027, month, 1, tzinfo=timezone.utc)
    end = start + timedelta(days=days)
    offset = (start - T0).total_seconds() / 60
    monkeypatch.setattr(cycles, "time", SimpleNamespace(time=lambda: end.timestamp()))
    if provider == "lyber":
        meter = lyber.parse_usage({"available_micro_usdc": 90},
                                  {"month_start": start.isoformat(), "account": {"committed_micro": 10}}, {})
    else:
        meter = keyed.parse_usage({"included": {"allowance_usd": 60, "balance_usd": 54,
                                               "period": {"from": start.isoformat(), "until": end.isoformat()}}})
    (window,) = windows.normalize(meter)
    assert (window["k"], window["span"]) == ("30d", days * 86400)
    reading(cred, offset - 3 * 1440, [{**window, "reset": int(start.timestamp())}])
    event(uid, cred, offset - 60, 2000)
    event(uid, cred, offset + 60, 1000)
    reading(cred, offset + 2 * 1440, [window])
    cycles.build(cred, full=True)
    (cycle,) = db.fetchall("SELECT * FROM quota_cycles WHERE credential_id=?", (cred,))
    assert (cycle["start_at"], cycle["cost_clean"], cycle["events"]) == (at(offset), 1000, 1)


def test_deleting_a_borrower_rebuilds_older_shared_cycles_without_a_new_read(fresh_db, monkeypatch):
    monkeypatch.setattr(cycles, "_last_id", 0)
    owner = user("owner@core.test", admin=True)
    _, cred = account("claude", owner)
    borrower = user("borrower@core.test")
    db.save_model_price("claude", "m", 1_000_000, None, 0, None)
    start = -30 * 1440
    window = {"k": "7d", "span": 604800, "reset": epoch(start + 7 * 1440)}
    reading(cred, start, [{**window, "pct": 0}])
    for uid, tokens in ((owner, 1000), (borrower, 2000)):
        db.record_usage(uid, None, cred, "m", {"prompt_tokens": tokens, "usage_status": "complete"},
                        at(start + 1), provider="claude")
    reading(cred, start + 5, [{**window, "pct": 10}])
    cycles.build_due()
    sql = "SELECT cost_clean FROM quota_cycles WHERE credential_id=?"
    assert db.fetchone(sql, (cred,))["cost_clean"] == 3000
    accounts.delete_user(borrower, actor_id=owner)
    cycles.build_due()
    assert db.fetchone(sql, (cred,))["cost_clean"] == 1000
