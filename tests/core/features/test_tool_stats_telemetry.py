"""Tool-call telemetry: the off switch, latency buckets and their percentile estimates, the caps on signatures and
pending rows, hourly rows rolling into daily ones, subagent endings, and the analytics query behind the admin page."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app import db, tool_stats
from app.config import settings

HOUR = "%Y-%m-%dT%H:00:00Z"
ISO = "%Y-%m-%dT%H:%M:%SZ"


@pytest.fixture(autouse=True)
def _clean_memory(fresh_db):
    global NOW
    NOW = datetime.now(timezone.utc)  # read once: a test's hours never straddle the turn of an hour
    tool_stats._pending.clear()
    tool_stats._sigs.clear()
    yield
    tool_stats._pending.clear()
    tool_stats._sigs.clear()


def _hour(hours_ago: int = 0) -> str:
    return (NOW - timedelta(hours=hours_ago)).strftime(HOUR)


def _put(hour: str, tool: str, status: str, calls: int = 1, *, phase: str = "", model: str = "m-a", mode: str = "coding",
         agent: str = "main", os: str = "", source: str = "claude", kind: str = "", sig: str = "", total_ms: int = 0,
         max_ms: int = 0, repeats: int = 0, buckets: tuple = (0, 0, 0, 0), in_chars: int = 0, out_chars: int = 0) -> None:
    db.execute(
        """INSERT INTO tool_call_stats (hour, tool, phase, mode, agent, os, source, model, status, kind, sig, calls,
             total_ms, max_ms, in_chars, out_chars, truncated, repeats, ms_lt100, ms_lt1s, ms_lt10s, ms_ge10s)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?)""",
        (hour, tool, phase, mode, agent, os, source, model, status, kind, sig, calls, total_ms, max_ms, in_chars,
         out_chars, repeats, *buckets))


def _put_daily(day: str, tool: str, status: str, calls: int, **kw) -> None:
    db.execute(
        """INSERT INTO tool_call_stats_daily (day, tool, phase, mode, agent, os, source, model, status, kind, calls,
             total_ms, max_ms, ms_lt100) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (day, tool, kw.get("phase", ""), "coding", "main", "", "claude", kw.get("model", "m-a"), status, "", calls,
         10 * calls, 10, calls))


def test_nothing_is_counted_when_telemetry_is_off(monkeypatch):
    monkeypatch.setattr(settings, "tool_telemetry_enabled", False)
    tool_stats.count("off_tool", "ok", ms=5)
    tool_stats.flush()
    assert not tool_stats._pending
    assert db.fetchone("SELECT COUNT(*) AS n FROM tool_call_stats WHERE tool='off_tool'")["n"] == 0


def test_latency_buckets_are_kept_for_calls_that_ran():
    for ms in (50, 500, 5000, 20000):
        tool_stats.count("lat_tool", "ok", ms=ms)
    tool_stats.count("lat_tool", "error", kind="x", ms=5000)
    tool_stats.count("lat_tool", "interrupted", ms=50)
    tool_stats.flush()
    ok = db.fetchone("SELECT SUM(ms_lt100) AS a, SUM(ms_lt1s) AS b, SUM(ms_lt10s) AS c, SUM(ms_ge10s) AS d"
                     " FROM tool_call_stats WHERE tool='lat_tool' AND status='ok'")
    assert [int(ok[k]) for k in "abcd"] == [1, 1, 1, 1]
    err = db.fetchone("SELECT ms_lt10s AS c FROM tool_call_stats WHERE tool='lat_tool' AND status='error'")
    assert int(err["c"]) == 1
    interrupted = db.fetchone("SELECT ms_lt100 AS a FROM tool_call_stats WHERE tool='lat_tool' AND status='interrupted'")
    assert int(interrupted["a"]) == 0


def test_percentiles_interpolate_inside_their_bucket():
    est = tool_stats._est_percentile
    assert est((0, 0, 0, 0), 0, 0.5) is None
    assert est((10, 0, 0, 0), 90, 0.5) == 50
    assert est((0, 10, 0, 0), 900, 0.5) == 550
    # The last bucket ends at the longest call.
    assert est((0, 0, 0, 4), 30000, 0.5) == 20000
    assert est((8, 2, 0, 0), 900, 0.95) == 775


def test_a_tool_keeps_a_limited_number_of_signatures_an_hour(monkeypatch):
    monkeypatch.setattr(tool_stats, "MAX_SIGS_PER_HOUR_TOOL", 3)
    for sig in ("a", "b", "c", "d", "e", "a"):
        tool_stats.count("sig_tool", "error", kind="x", sig=sig)
    tool_stats.count("other_tool", "error", kind="x", sig="z")
    sigs = {key[-1]: vals[0] for key, vals in tool_stats._pending.items() if key[1] == "sig_tool"}
    assert sigs == {"a": 2, "b": 1, "c": 1, "<other>": 2}
    assert any(key[1] == "other_tool" and key[-1] == "z" for key in tool_stats._pending)
    # A new hour starts the count again.
    tool_stats._sigs.clear()
    tool_stats._sigs[("1999-01-01T00:00:00Z", "sig_tool")] = {"x"}
    tool_stats.count("sig_tool", "error", kind="x", sig="f")
    assert ("1999-01-01T00:00:00Z", "sig_tool") not in tool_stats._sigs


def test_pending_rows_are_capped_when_the_database_is_down(monkeypatch):
    monkeypatch.setattr(tool_stats, "MAX_PENDING_KEYS", 2)
    tool_stats.count("cap_a", "error", kind="x", sig="1")
    tool_stats.count("cap_b", "error", kind="x", sig="1")
    tool_stats.count("cap_c", "error", kind="x", sig="1")
    assert {key[1] for key in tool_stats._pending} == {"cap_a", "cap_b"}
    # A key already waiting still adds up; a new signature of one folds into its "<other>" row if that waits.
    tool_stats.count("cap_a", "error", kind="x", sig="1")
    assert tool_stats._pending[next(k for k in tool_stats._pending if k[1] == "cap_a")][0] == 2
    assert len(tool_stats._pending) == 2


def test_old_hours_roll_into_daily_rows_and_old_days_go(monkeypatch):
    monkeypatch.setattr(settings, "tool_stats_hourly_days", 30)
    monkeypatch.setattr(settings, "tool_stats_daily_days", 365)
    now = NOW
    old = (now - timedelta(days=40)).strftime("%Y-%m-%d")
    older = (now - timedelta(days=35)).strftime("%Y-%m-%d")
    edge = (now - timedelta(days=30)).strftime("%Y-%m-%d")
    _put(old + "T01:00:00Z", "roll", "ok", 2, total_ms=20, max_ms=15, buckets=(2, 0, 0, 0), sig="s1")
    _put(old + "T02:00:00Z", "roll", "ok", 3, total_ms=60, max_ms=40, buckets=(1, 2, 0, 0), sig="s2")
    _put(old + "T02:00:00Z", "roll", "error", 1, kind="x", sig="s3")
    _put(older + "T05:00:00Z", "roll", "ok", 4)
    _put(edge + "T23:00:00Z", "roll", "ok", 5)
    _put(_hour(1), "roll", "ok", 6)
    _put_daily((now - timedelta(days=400)).strftime("%Y-%m-%d"), "roll", "ok", 9)
    _put_daily((now - timedelta(days=100)).strftime("%Y-%m-%d"), "roll", "ok", 8)
    out = tool_stats.rollup_and_prune(now=now)
    assert out == {"rolled_rows": 3, "deleted_hourly": 4, "deleted_daily": 1}
    rows = {r["day"]: r for r in db.fetchall(
        "SELECT * FROM tool_call_stats_daily WHERE tool='roll' AND status='ok' ORDER BY day")}
    first = rows[old]
    assert tuple(int(first[k]) for k in ("calls", "total_ms", "max_ms", "ms_lt100", "ms_lt1s")) == (5, 80, 40, 3, 2)
    assert int(rows[older]["calls"]) == 4
    left = [r["hour"] for r in db.fetchall("SELECT hour FROM tool_call_stats WHERE tool='roll' ORDER BY hour")]
    assert left == [edge + "T23:00:00Z", _hour(1)]
    assert db.fetchone("SELECT COUNT(*) AS n FROM tool_call_stats_daily WHERE tool='roll'")["n"] == 4
    assert tool_stats.rollup_and_prune(now=now) == {"rolled_rows": 0, "deleted_hourly": 0, "deleted_daily": 0}


def test_subagent_endings_are_counted_by_how_they_ended():
    run = {"request": {"model": "sub-model", "source_type": "claude", "agent": {"coding": True}}}
    tool_stats.subagent(run, "completed", duration_ms=1500)
    tool_stats.subagent(run, "failed", duration_ms=200, error="Boom at /srv/app/x.py line 3")
    tool_stats.subagent(run, "cancelled")
    tool_stats.subagent(run, "interrupted")
    tool_stats.subagent(None, "completed")
    tool_stats.flush()
    rows = {(r["status"], r["kind"]): r for r in db.fetchall(
        "SELECT * FROM tool_call_stats WHERE tool='spawn_subagent' AND model='sub-model'")}
    assert set(rows) == {("ok", ""), ("error", "failed"), ("interrupted", "cancelled"), ("interrupted", "interrupted")}
    ok = rows[("ok", "")]
    assert (ok["phase"], ok["agent"], ok["mode"], ok["source"], int(ok["ms_lt10s"])) == ("agent", "sub", "coding", "claude", 1)
    assert rows[("error", "failed")]["sig"] == tool_stats.signature("Boom at /srv/app/x.py line 3")
    assert db.fetchone("SELECT COUNT(*) AS n FROM tool_call_stats WHERE tool='spawn_subagent' AND model=''")["n"] == 1


@pytest.fixture
def seeded():
    now = NOW
    hour = _hour(1)
    _put(hour, "run_terminal_command", "ok", 8, total_ms=400, max_ms=90, buckets=(8, 0, 0, 0), in_chars=80, out_chars=800)
    _put(hour, "run_terminal_command", "error", 2, kind="invalid_arguments", sig="bad args", repeats=1, total_ms=600,
         max_ms=400, buckets=(0, 2, 0, 0))
    _put(hour, "read_file", "ok", 5, phase="code", model="m-b", mode="code_only", agent="sub", os="linux")
    _put(hour, "run_terminal_command", "exit", 1, model="m-b", kind="1", sig="make", os="linux", total_ms=3000,
         max_ms=3000, buckets=(0, 0, 1, 0))
    _put(hour, "run_terminal_command", "ok", 3, phase="job")
    _put(hour, "run_code", "ok", 4)
    _put(hour, "spawn_subagent", "ok", 1, phase="agent", agent="sub")
    _put(hour, "tips", "note", 2, kind="page")
    _put(_hour(24 * 8), "run_terminal_command", "ok", 10, total_ms=100, max_ms=10, buckets=(10, 0, 0, 0))
    _put_daily((now - timedelta(days=20)).strftime("%Y-%m-%d"), "old_tool", "ok", 7)
    db.execute("DELETE FROM schema_meta WHERE key=?", ("deployed:abcdef1234567890",))
    db.execute("INSERT INTO schema_meta(key, value) VALUES(?, ?)", ("deployed:abcdef1234567890", _hour(2)))
    for verdict, ms in (("allow", 10), ("deny", 30), ("ask", 20)):
        db.execute(
            """INSERT INTO judge_verdicts (user_id, created_at, judge, model, tool, target, reasons, p_dangerous,
                 p_secrets, verdict, ms, cached, answer, action_hash) VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (now.strftime(ISO), "jev", "judge-m", "run_terminal_command", "ls", json.dumps(["why"]), 0.1, 0.0, verdict, ms,
             1 if verdict == "allow" else 0, "", "h" * 64))
    try:
        yield hour
    finally:
        db.execute("DELETE FROM schema_meta WHERE key=?", ("deployed:abcdef1234567890",))


def test_analytics_totals_deltas_and_the_direct_code_split(seeded):
    data = tool_stats.telemetry_analytics()
    assert data["range"]["id"] == "7d" and data["range"]["bucket"] == "hour" and data["range"]["hours"] == 168
    assert tool_stats.telemetry_analytics(range_id="bogus")["range"]["id"] == "7d"
    k = data["kpis"]
    # Jobs and subagents are outside the main scope: their calls moved from a call counted here.
    assert (k["calls"], k["ran"], k["ok"], k["error"], k["exit"]) == (20, 20, 17, 2, 1)
    assert k["calls_delta"] == 1.0
    assert (k["failure_rate"], k["failure_rate_delta"], k["exit_rate"]) == (0.1, 0.1, 0.05)
    assert (k["repeats"], k["repeat_rate"]) == (1, round(1 / 3, 4))
    assert k["latency_buckets"] == {"lt100": 8, "lt1s": 2, "lt10s": 1, "ge10s": 0}
    assert (k["max_ms"], k["avg_ms"], k["in_chars"], k["out_chars"]) == (3000, 200, 80, 800)
    assert k["p50_ms"] is not None and k["p95_ms"] >= k["p50_ms"]
    assert len(data["series"]) == 168
    point = next(p for p in data["series"] if p["at"] == seeded)
    assert (point["calls"], point["error"], point["exit"]) == (20, 2, 1)
    assert sum(p["calls"] for p in data["series"]) == 20
    split = data["phase_split"]
    assert (split["direct"]["calls"], split["code"]["calls"], split["job"]["calls"], split["agent"]["calls"]) == (15, 5, 3, 1)
    assert split["code_bg"]["calls"] == 0 and split["code_bg"]["failure_rate"] is None
    by_tool = {t["tool"]: t for t in data["tools"]}
    assert (by_tool["run_terminal_command"]["direct_calls"], by_tool["run_terminal_command"]["code_calls"]) == (11, 0)
    assert by_tool["read_file"]["code_calls"] == 5 and by_tool["read_file"]["direct_calls"] == 0
    assert by_tool["run_terminal_command"]["direct_failure_rate"] == round(2 / 11, 4)
    assert [t["tool"] for t in data["tools"]][0] == "run_terminal_command"
    assert "spawn_subagent" not in by_tool and "tips" not in by_tool
    assert data["jobs"] == [
        {"tool": "run_terminal_command", "phase": "job", "calls": 3, "ran": 3, "ok": 3, "error": 0, "exit": 0,
         "interrupted": 0, "failure_rate": 0.0, "exit_rate": 0.0, "avg_ms": 0, "p50_ms": None, "p95_ms": None, "max_ms": 0},
        {"tool": "spawn_subagent", "phase": "agent", "calls": 1, "ran": 1, "ok": 1, "error": 0, "exit": 0,
         "interrupted": 0, "failure_rate": 0.0, "exit_rate": 0.0, "avg_ms": 0, "p50_ms": None, "p95_ms": None, "max_ms": 0}]
    assert {"sha": "abcdef123456", "at": _hour(2)} in data["deploys"]


def test_analytics_models_matrix_groups_issues_and_notes(seeded):
    data = tool_stats.telemetry_analytics()
    models = {m["model"]: m for m in data["models"]}
    assert models["m-a"]["calls"] == 14 and models["m-a"]["run_code_calls"] == 4
    assert (models["m-a"]["tips"], models["m-a"]["tips_per_100"]) == (2, 50.0)
    assert models["m-b"]["family"] == "m-b" and models["m-b"]["tips"] == 0
    matrix = data["tool_model_matrix"]
    assert set(matrix["tools"]) == {"run_terminal_command", "read_file", "run_code"} and "m-a" in matrix["models"]
    assert matrix["cells"]["run_terminal_command"]["m-a"] == {"calls": 10, "ran": 10, "error": 2, "exit": 0, "failure_rate": 0.2}
    assert matrix["cells"]["run_terminal_command"]["m-b"]["exit"] == 1
    issues = {(i["tool"], i["status"]): i for i in data["issues"]}
    bad = issues[("run_terminal_command", "error")]
    assert (bad["n"], bad["repeats"], bad["sig"], bad["likely_cause"], bad["phase"]) == (2, 1, "bad args", "model", "direct")
    assert bad["first_at"] == bad["last_at"] == data["series"][-2]["at"] and bad["spread"] == "some_models"
    assert bad["models"] == {"m-a": {"n": 2, "of": 10, "rate": 0.2}}
    assert issues[("run_terminal_command", "exit")]["likely_cause"] == "command"
    assert data["by_cause"] == [{"key": "model", "n": 2}, {"key": "command", "n": 1}]
    assert data["by_kind"] == [{"key": "invalid_arguments", "n": 2}]
    assert {g["key"]: g["calls"] for g in data["by_mode"]} == {"coding": 15, "code_only": 5}
    assert [g["key"] for g in data["by_agent"]] == ["main", "sub"]
    assert {g["key"]: g["calls"] for g in data["by_os"]} == {"none": 14, "linux": 6}
    assert data["by_source"][0]["key"] == "claude"
    assert data["notes"] == [{"key": "tips.page", "tool": "tips", "kind": "page", "n": 2, "by_model": {"m-a": 2}}]
    assert data["options"]["phases"] == ["direct", "code", "code_bg", "job", "agent"]
    assert {"run_terminal_command", "read_file"} <= set(data["options"]["tools"])
    assert data["options"]["causes"] == ["command", "model"]


def test_analytics_filters_keep_every_option_listed(seeded):
    data = tool_stats.telemetry_analytics(tool="read_file")
    assert data["kpis"]["calls"] == 5 and data["filters"]["tool"] == "read_file"
    assert "run_terminal_command" in data["options"]["tools"]
    assert tool_stats.telemetry_analytics(phase="job")["kpis"]["calls"] == 3
    assert tool_stats.telemetry_analytics(phase="agent")["kpis"]["calls"] == 1
    assert tool_stats.telemetry_analytics(model="m-b")["kpis"]["calls"] == 6
    assert tool_stats.telemetry_analytics(mode="code_only", agent="sub", os="linux")["kpis"]["calls"] == 5
    # A cause keeps what did not fail and only the failures of that cause.
    kpis = tool_stats.telemetry_analytics(cause="command")["kpis"]
    assert (kpis["error"], kpis["exit"], kpis["ok"]) == (0, 1, 17)
    # Jobs and the phase split ignore the phase filter.
    data = tool_stats.telemetry_analytics(phase="direct")
    assert data["kpis"]["calls"] == 15 and data["phase_split"]["job"]["calls"] == 3


def test_analytics_day_ranges_read_hourly_and_daily_rows_once(seeded):
    week = tool_stats.telemetry_analytics(range_id="7d")
    assert "old_tool" not in {t["tool"] for t in week["tools"]}
    month = tool_stats.telemetry_analytics(range_id="30d")
    assert month["range"]["bucket"] == "day" and len(month["series"]) == 30
    assert month["series"][-1]["at"].endswith("T00:00:00Z")
    tools = {t["tool"]: t for t in month["tools"]}
    assert tools["old_tool"]["calls"] == 7 and tools["run_terminal_command"]["calls"] == 21
    assert month["kpis"]["calls"] == 20 + 10 + 7
    year = tool_stats.telemetry_analytics(range_id="1y")
    assert year["range"]["hours"] == 8760 and len(year["series"]) == 365 and year["kpis"]["calls"] == 37


def test_analytics_judge_and_storage(seeded):
    data = tool_stats.telemetry_analytics()
    judge = data["judge"]
    assert (judge["total"], judge["allow"], judge["ask"], judge["deny"], judge["cached"], judge["avg_ms"]) == (3, 1, 1, 1, 1, 20)
    assert judge["by_tool"] == [{"tool": "run_terminal_command", "total": 3, "allow": 1, "ask": 1, "deny": 1}]
    assert len(judge["recent"]) == 3 and judge["recent"][0]["reasons"] == ["why"]
    assert set(judge["recent"][0]) == {"created_at", "tool", "verdict", "answer", "model", "p_dangerous", "p_secrets", "ms",
                                       "reasons"}
    assert tool_stats.telemetry_analytics(tool="read_file")["judge"]["total"] == 0
    assert data["storage"] == {"hourly_rows": 9, "daily_rows": 1, "failure_rows": 0, "hourly_days": 30, "daily_days": 365}
