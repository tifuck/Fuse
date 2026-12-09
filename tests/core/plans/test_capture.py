"""Every successful usage read lands in the quota history once."""

from app import db
from app.plan_usage import catalog
from tests.core.plans._support import account, read

WEEK = {"windows": [{"id": "seven_day", "percent": 10.0, "resets_at": "2030-01-01T00:00:00Z"}], "plan_type": "max"}


def _rows(cred):
    return db.fetchall("SELECT * FROM quota_readings WHERE credential_id=? ORDER BY id", (cred,))


def test_a_read_is_kept_and_an_unchanged_one_is_not(fresh_db):
    catalog.ensure_seed()
    _, cred = account()
    read(cred, WEEK)
    read(cred, WEEK)
    read(cred, {**WEEK, "windows": [{**WEEK["windows"][0], "percent": 12.0}]})
    rows = _rows(cred)
    assert [r["plan"] for r in rows] == ["max", "max"]
    assert '"pct":12.0' in rows[-1]["windows"]
    period = db.fetchone("SELECT * FROM credential_plans WHERE credential_id=?", (cred,))
    plan = db.fetchone("SELECT tier FROM sub_plans WHERE id=?", (period["plan_id"],))
    assert period["detected"] == "max" and plan["tier"] == "max"


def test_a_failed_read_or_a_metadata_write_records_nothing(fresh_db):
    _, cred = account()
    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred,))
    from app import accounts

    extra = accounts.cred_extra(row)
    extra["billing"] = {**WEEK, "fetched_at": "", "last_error": "http 500"}
    accounts.update_extra(cred, extra)
    accounts.update_extra(cred, {**extra, "email": "a@b.invalid"})
    assert _rows(cred) == []


def test_a_finer_plan_name_continues_the_period_and_a_new_one_starts_another(fresh_db):
    catalog.ensure_seed()
    _, cred = account()
    read(cred, WEEK)
    read(cred, {**WEEK, "rate_limit_tier": "default_claude_max_20x"})
    periods = db.fetchall("SELECT * FROM credential_plans WHERE credential_id=? ORDER BY id", (cred,))
    assert [(p["detected"], p["ended_at"] is None) for p in periods] == [("max_20x", True)]
    read(cred, {**WEEK, "plan_type": "pro"})
    periods = db.fetchall("SELECT * FROM credential_plans WHERE credential_id=? ORDER BY id", (cred,))
    assert [(p["detected"], p["ended_at"] is None) for p in periods] == [("max_20x", False), ("pro", True)]
