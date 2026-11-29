"""Tool-call stats: every settled call (successes too) is counted per hour,
tool, phase, model, status and kind, written in batches that add up, and read
back as failure rates; a real turn's calls land there through the tool runner."""
from unittest.mock import patch

from app import db, tool_stats
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames


def test_calls_fold_into_hourly_rows_and_rates(fresh_db):
    model = "stats-model-a"
    tool_stats.record("stats_read", {"status": "done", "output_chars": 100}, model=model, latency_ms=10)
    tool_stats.record("stats_read", {"status": "done", "output_chars": 50, "truncated": True}, model=model, latency_ms=30)
    tool_stats.record("stats_read", {"status": "error", "error": "unknown tool"}, model=model, latency_ms=20)
    tool_stats.record("stats_read", {"status": "error", "kind": "not_run", "error": "[Fuse] Not run"}, model=model)
    tool_stats.flush()
    # A second batch adds to the same hour's rows.
    tool_stats.record("stats_read", {"status": "interrupted", "kind": "interrupted"}, phase="code", model=model, latency_ms=5)
    tool_stats.record("stats_read", {"status": "done"}, phase="code", model=model, latency_ms=40)
    stats = tool_stats.summary(hours=1)
    read = stats["by_tool"]["stats_read"]
    assert (read["calls"], read["ok"], read["error"], read["interrupted"], read["not_run"]) == (6, 3, 1, 1, 1)
    # Only calls that ran count for the rate and the latency.
    assert (read["failure_rate"], read["avg_ms"], read["max_ms"]) == (0.25, 25, 40)
    assert stats["by_model"][model]["calls"] == 6
    assert stats["by_kind"]["unknown_tool"] >= 1
    row = db.fetchone(
        "SELECT SUM(calls) AS calls, SUM(out_chars) AS out_chars, SUM(truncated) AS truncated FROM tool_stats_hourly "
        "WHERE tool='stats_read' AND status='ok' AND phase=''")
    assert (int(row["calls"]), int(row["out_chars"]), int(row["truncated"])) == (2, 150, 1)
    row = db.fetchone("SELECT SUM(calls) AS calls FROM tool_stats_hourly WHERE tool='stats_read' AND phase='code'")
    assert int(row["calls"]) == 2


def test_counting_and_flushing_never_raise(fresh_db):
    tool_stats.record("stats_odd", {"status": "done", "output_chars": "lots"})
    with patch.object(db, "tx", side_effect=RuntimeError("boom")):
        tool_stats.flush()


def test_a_real_turn_counts_its_tool_calls(fresh_db):
    uid = quick_user()
    with fake_provider(tool_call_frames([("c1", "summon_stats_dragon", {"color": "red"})]), text_frames("Sorry.")):
        _, run = run_async(run_turn(uid, "summon a dragon"))
    assert run["status"] == "completed"
    stats = tool_stats.summary(hours=1)
    dragon = stats["by_tool"]["summon_stats_dragon"]
    assert (dragon["calls"], dragon["error"], dragon["failure_rate"]) == (1, 1, 1.0)
    assert stats["by_kind"]["unknown_tool"] >= 1
