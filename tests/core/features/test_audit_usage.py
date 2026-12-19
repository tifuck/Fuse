"""Telemetry never compares a partial prior window or counts a rollup twice."""
from datetime import datetime, timedelta, timezone

from app import db, tool_stats
from app.config import settings


def test_annual_deltas_require_a_retained_second_year(fresh_db, monkeypatch):
    monkeypatch.setattr(settings, "tool_stats_hourly_days", 30)
    monkeypatch.setattr(settings, "tool_stats_daily_days", 365)
    tool_stats.flush()
    today = datetime.now(timezone.utc).date()
    for days, calls in [(365, 2), (40, 10)]:
        db.execute("""INSERT INTO tool_call_stats_daily (day, tool, phase, model, status, kind, calls)
                      VALUES (?, 'audit_tool', '', 'm', 'error', 'failed', ?)""",
                   ((today - timedelta(days=days)).isoformat(), calls))
    year = tool_stats.telemetry_analytics(range_id="1y", tool="audit_tool")["kpis"]
    assert year["calls"] == 10
    assert all(year[name + "_delta"] is None for name in ("calls", "failure_rate", "exit_rate", "repeat_rate"))
    monkeypatch.setattr(settings, "tool_stats_daily_days", 730)
    assert tool_stats.telemetry_analytics(range_id="1y", tool="audit_tool")["kpis"]["calls_delta"] == 4


def test_read_during_rollup_counts_a_day_once(fresh_db, monkeypatch):
    monkeypatch.setattr(settings, "tool_stats_hourly_days", 30)
    monkeypatch.setattr(settings, "tool_stats_daily_days", 365)
    tool_stats.flush()
    now = datetime.now(timezone.utc)
    db.execute("""INSERT INTO tool_call_stats (hour, tool, phase, model, status, kind, calls)
                  VALUES (?, 'audit_tool', '', 'm', 'ok', '', 8)""",
               ((now - timedelta(days=40)).strftime("%Y-%m-%dT00:00:00Z"),))
    fetch = db.fetchall

    def read_then_roll(sql, args=()):
        rows = fetch(sql, args)
        monkeypatch.setattr(db, "fetchall", fetch)
        tool_stats.rollup_and_prune(now=now)
        return rows

    monkeypatch.setattr(db, "fetchall", read_then_roll)
    data = tool_stats.telemetry_analytics(range_id="90d", tool="audit_tool")
    assert db.fetchone("SELECT calls FROM tool_call_stats_daily WHERE tool='audit_tool'")["calls"] == 8
    assert data["kpis"]["calls"] == sum(point["calls"] for point in data["series"]) == 8
