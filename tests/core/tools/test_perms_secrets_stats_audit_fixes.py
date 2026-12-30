"""Permission operands, secret registry round trips and telemetry aggregates."""
import asyncio
from datetime import datetime, timezone

import pytest

from app import db, permissions, secret_guard, secret_scan, tool_failures, tool_stats
from tests.core.helpers import quick_user
from tests.core.tools._support import make_host, new_thread


@pytest.fixture
def stats(fresh_db, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 15, 12, 30, tzinfo=timezone.utc)

    monkeypatch.setattr(tool_stats, "datetime", Clock)
    monkeypatch.setattr(tool_stats, "_pending", {})
    monkeypatch.setattr(tool_stats, "_sigs", {})
    return tool_stats


def test_subagent_endings_are_not_extra_calls(stats):
    stats.count("spawn_subagent", "ok")
    stats.subagent(None, "failed")
    data = stats.summary()
    assert data["calls"] == data["by_tool"]["spawn_subagent"]["calls"] == 1
    assert data["jobs"]["spawn_subagent"]["error"] == 1
    assert data["issues"][0]["models"]["unknown"]["of"] == 1


def test_anonymous_job_rate_uses_all_anonymous_jobs(stats):
    stats.count("monitor", "ok", phase="job", n=9)
    stats.count("monitor", "error", phase="job", kind="failed")
    issue, = stats.telemetry_analytics()["issues"]
    assert issue["models"] == {"unknown": {"n": 1, "of": 10, "rate": 0.1}}


def test_cause_filters_numerators_not_call_totals(stats):
    stats.count("read_file", "ok", n=8)
    stats.count("read_file", "error", kind="invalid_arguments")
    stats.count("read_file", "error", kind="upstream_error")
    data = stats.telemetry_analytics(cause="model")
    for group in (data["kpis"], data["tools"][0], data["series"][-1], data["phase_split"]["direct"]):
        assert (group["calls"], group["ran"], group["error"], group["failure_rate"]) == (10, 10, 1, 0.1)
    issue, = data["issues"]
    assert issue["models"]["unknown"]["of"] == 10
    assert data["by_cause"] == [{"key": "model", "n": 1}]


def test_estimated_latency_never_exceeds_observed_maximum(stats):
    stats.count("read_file", "ok", ms=1)
    k = stats.telemetry_analytics()["kpis"]
    assert k["p50_ms"] == k["p95_ms"] == k["max_ms"] == 1


def test_summary_includes_rollups_but_not_buckets_before_the_window(stats):
    stats.count("read_file", "ok")
    stats.count("read_file", "error", kind="failed", n=2)
    stats.count("read_file", "exit", n=4)
    stats.flush()
    db.execute("UPDATE tool_call_stats SET hour=? WHERE status='error'", (stats._hour(40 * 24),))
    db.execute("UPDATE tool_call_stats SET hour=? WHERE status='exit'", (stats._hour(1),))
    stats.rollup_and_prune()
    assert stats.summary(hours=1)["calls"] == 1
    assert stats.summary(hours=2160)["by_tool"]["read_file"]["calls"] == 7


def test_fingerprint_returns_the_shared_prefix(fresh_db):
    prefix = "x" * 160
    for suffix in ("a", "b"):
        tool_failures.record(tool_name="read_file", error=prefix + suffix)
    group, = tool_failures.fingerprints()
    assert (group["error"], group["n"]) == (prefix, 2)


def test_quoted_reader_operands_stay_whole():
    assert permissions.extract_shell_paths('cat "/work/My Project/report.txt"', "/work", False) == [
        ("/work/My Project/report.txt", False)]
    assert ("/etc/hosts", False) in permissions.extract_shell_paths("su -c 'cat /etc/hosts'", "/work", False)


def test_read_grant_accepts_quoted_separator_but_not_another_command(fresh_db):
    uid = quick_user()
    _, tid = new_thread(uid)
    host = make_host(uid, default_cwd="/work")
    permissions.add_grant(uid, tid, host, "dir_read", "/reports")
    gate = permissions.Gate(user_id=uid, thread_id=tid, run_id="run", requester=None, unattended=True,
                            notify=None, cancel=None)

    def allowed(command):
        return asyncio.run(permissions.review(tool="run_terminal_command", args={"command": command}, user_id=uid,
                                              host_id=host, host_alias="box", root="/work", windows=False, gate=gate)).allowed

    assert allowed("cat '/reports/Q1;final.txt'")
    assert not allowed("cat '/reports/Q1;final.txt'; cat /reports/Q2")


def test_linux_panel_distinguishes_work_root_by_case(fresh_db, monkeypatch):
    uid = quick_user()
    _, tid = new_thread(uid)
    host = dict(id=make_host(uid), host="box", disabled=False, windows=False, active=True, path="/TMP")
    monkeypatch.setattr(permissions, "roots_summary", lambda *_: {"hosts": [host]})
    panel = permissions.panel_for(uid, tid)
    assert [r["path"] for r in panel["hosts"][0]["roots"]] == ["/tmp", "/TMP"]


def test_raw_spelling_wins_in_an_existing_registry():
    items = [secret_guard.Item(1, "A", "Alpha789!", "Other123!", False, 0, False, True),
             secret_guard.Item(2, "B", "Alpha789%21", "Third654%32", False, 0, False, True)]
    registry = secret_guard.SecretMap(items)
    masked = secret_guard.mask_text(registry, items[1].real)
    assert masked == items[1].fake
    assert secret_guard.restore_text(registry, masked) == items[1].real


@pytest.mark.parametrize("first, second", [("Alpha789!", "Alpha789%21"), ("Alpha789%21", "Alpha789!")])
def test_registration_rejects_ambiguous_spellings(fresh_db, first, second):
    uid = quick_user()
    secret_guard.add_manual(uid, "A", first)
    with pytest.raises(ValueError, match="overlaps"):
        secret_guard.add_manual(uid, "B", second)


def test_manual_registration_keeps_the_scanned_source_and_old_placeholder(fresh_db):
    uid = quick_user()
    value = "Alpha789!"
    secret_guard.offer(uid, 3, "box", secret_scan.find(".env", f"DB_PASSWORD={value}"))
    offer, = secret_guard.offers(uid)
    secret_guard.decide(uid, [offer["id"]])
    old = secret_guard.mask_text(secret_guard.map_for(uid), value)
    assert old != value
    assert secret_guard.add_manual(uid, "NEW_NAME", value, env=True) == offer["id"]
    assert secret_guard.restore_text(secret_guard.map_for(uid), old) == value
    assert secret_guard.overview(uid)["items"][0]["path"] == ".env"
    assert secret_guard.env_values(uid, ["NEW_NAME"]) == {"NEW_NAME": value}


def test_multiline_quote_preserves_opening_line_spaces():
    assert secret_scan.parse('  TOKEN = "first  \n second"  ') == [(1, "TOKEN", "first  \n second")]


def test_windows_depth_precedes_the_file_cap():
    deep = [rf"a\child{i}\.env" for i in range(secret_scan.MAX_FILES)]
    assert secret_scan.pick_files(deep + [r"z\.env"])[0] == r"z\.env"
