"""Tool-call stats: every settled call (successes too) is counted per hour,
tool, phase, model, status, kind and signature, written in batches that add
up, and read back as rates and issues; signatures keep an error's message,
not the user's text; a real turn's calls land there through the tool runner."""
import secrets
from unittest.mock import patch

import pytest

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


def test_a_command_that_exits_non_zero_is_an_exit_not_a_tool_failure(fresh_db):
    model = "stats-model-exit"
    tool_stats.record("run_terminal_command", {"status": "done", "exit_code": 127,
                                               "command": "cd /srv/app && rg TODO src | tail -n 3"}, model=model)
    # A search that found nothing is no failure.
    tool_stats.record("run_terminal_command", {"status": "done", "exit_code": 1, "command": "grep -r TODO src"}, model=model)
    stats = tool_stats.summary(hours=1)
    counts = stats["by_model"][model]
    assert (counts["ok"], counts["exit"], counts["failure_rate"], counts["exit_rate"]) == (1, 1, 0.0, 0.5)
    [issue] = [i for i in stats["issues"] if model in i["models"]]
    assert (issue["status"], issue["kind"], issue["sig"]) == ("exit", "127", "rg")


def test_errors_are_counted_by_signature_and_an_sh_failure_by_its_program(fresh_db):
    model = "stats-model-sig"
    tool_stats.record("run_code", {"status": "error", "kind": "code_error",
                                   "error": "ReferenceError: require is not defined\n    at line 2"}, model=model)
    tool_stats.record("run_code", {"status": "error", "kind": "command_failed", "sig": "exit 1 npm",
                                   "error": "sh npm test -- --token abc: exited 1"}, model=model)
    issues = {(i["kind"], i["sig"]) for i in tool_stats.summary(hours=1)["issues"] if model in i["models"]}
    assert issues == {("code_error", "ReferenceError: require is not defined"), ("command_failed", "exit 1 npm")}


@pytest.mark.parametrize("text, sig", [
    ("ReferenceError: fetch is not defined\n    at line 3", "ReferenceError: fetch is not defined"),
    ("TypeError: Cannot read properties of undefined (reading 'split')",
     "TypeError: Cannot read properties of undefined (reading split)"),
    ("read_file notes/q3 plan.md: File not found", "read_file: File not found"),
    ("Error: run_terminal_command make deploy PASSWORD=x: permission denied", "run_terminal_command: permission denied"),
    ("open '/home/bob/notes.txt' failed after 3 tries", "open <s> failed after <n> tries"),
    ("GET https://example.com/a?b=1 for bob@example.com failed", "GET <url> for <email> failed"),
    ("cannot stat /etc/app/conf.d: denied", "cannot stat <path>: denied"),
    ("job 9f3c2a71b0 not found", "job <id> not found"),
])
def test_a_signature_keeps_the_message_not_the_users_text(text, sig):
    assert tool_stats.signature(text) == sig


@pytest.mark.parametrize("command, name", [
    ("cd /srv/app && npm test | tail -n 20", "npm"),
    ("FOO=1 sudo ./scripts/run.sh --fast", "run.sh"),
    ("set -e; pytest -q", "pytest"),
    ("$(curl x)", "<cmd>"),
    # A heredoc's body and terminator, loop and if words, PowerShell's pipe tail and a subshell are not the program.
    ("python3 - <<'PY'\nimport sys\nsys.exit(1)\nPY", "python3"),
    ("for f in *.py; do ruff check $f; done", "ruff"),
    ("if [ -f Makefile ]; then make test; fi", "make"),
    ("Get-Content app.log | Select-String ERROR | Out-String", "Select-String"),
    ("(cd web && npm run build)", "npm"),
])
def test_a_failed_commands_program_skips_plumbing_wrappers_and_paths(command, name):
    assert tool_stats.program(command) == name


def test_an_issue_says_which_models_hit_it_at_what_rate_and_who_likely_acts(fresh_db):
    a, b = "stats-spread-a", "stats-spread-b"
    for model, errors in ((a, 3), (b, 0)):
        for i in range(10):
            trace = {"status": "error", "error": "unknown tool"} if i < errors else {"status": "done"}
            tool_stats.record("stats_spread_tool", trace, model=model)
        tool_stats.record("stats_spread_tool", {"status": "error", "kind": "internal_exception", "error": "Tool failed."},
                          model=model)
    # schema_meta outlives the fixture's emptying: a sha of this run's own, removed after.
    sha = secrets.token_hex(20)
    db.execute("INSERT INTO schema_meta(key, value) VALUES(?, ?)", ("deployed:" + sha, db.now()))
    try:
        stats = tool_stats.summary(hours=1)
    finally:
        db.execute("DELETE FROM schema_meta WHERE key=?", ("deployed:" + sha,))
    issues = {i["kind"]: i for i in stats["issues"] if i["tool"] == "stats_spread_tool"}
    # One model's slip, at its own rate (out of its calls of the tool), against a fault every model hits.
    some, every = issues["unknown_tool"], issues["internal_exception"]
    assert (some["spread"], some["likely_cause"]) == ("some_models", "model")
    assert some["models"] == {a: {"n": 3, "of": 11, "rate": round(3 / 11, 4)}}
    assert (every["spread"], every["likely_cause"]) == ("all_models", "fuse")
    assert some["first_hour"] == some["last_hour"] == db.now()[:13] + ":00:00Z"
    per_model = stats["by_tool_model"]["stats_spread_tool"]
    assert (per_model[a]["error"], per_model[b]["error"], per_model[b]["calls"]) == (4, 1, 11)
    assert sha[:12] in [d["sha"] for d in stats["deploys"]]


def test_counting_and_flushing_never_raise(fresh_db):
    tool_stats.record("stats_odd", {"status": "done", "output_chars": "lots"})
    tool_stats.job({"status": object()})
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
