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
        "SELECT SUM(calls) AS calls, SUM(out_chars) AS out_chars, SUM(truncated) AS truncated FROM tool_call_stats "
        "WHERE tool='stats_read' AND status='ok' AND phase=''")
    assert (int(row["calls"]), int(row["out_chars"]), int(row["truncated"])) == (2, 150, 1)
    row = db.fetchone("SELECT SUM(calls) AS calls FROM tool_call_stats WHERE tool='stats_read' AND phase='code'")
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
    # Hosts, accounts and tokens a message may carry unquoted.
    ("ssh: Could not resolve hostname blk-prod.internal: Name or service not known",
     "ssh: Could not resolve hostname <host>: Name or service not known"),
    ("ssh: connect to hostname blk port 22: refused", "ssh: connect to hostname <name> port <n>: refused"),
    ("curl: (6) Could not resolve host: api.mycompany.com", "curl: (<n>) Could not resolve host: <host>"),
    ("ERROR 1045: Access denied for user root@localhost", "ERROR <n>: Access denied for user <email>"),
    ("psql: FATAL: password authentication failed for user alice",
     "psql: FATAL: password authentication failed for user <name>"),
    ("Invalid API key: sk_live_51AbCdEfGh12345678", "Invalid API key: <token>"),
    ("token AbCdEfGhIjKlMnOpQrStUvWx is invalid", "token <token> is invalid"),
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
    # PowerShell: the call operator, a quoted program path, an assignment, try blocks; an exit after the program.
    ("& \"C:\\Program Files\\Python\\py.exe\" -m pytest", "py"),
    ("$out = git push origin dev", "git"),
    ("try { & git push } catch { Write-Host $_ }", "git"),
    ("make test; exit $?", "make"),
    # Quoted multiline scripts and flags/dots are not extracted as failing binaries.
    ('node -e "const a = 1;\nreturn a;"', "node"),
    ("python3 -c 'import sys; sys.exit(1)'", "python3"),
    ("sed -n '1,5p' file.txt", "sed"),
    ("grep '.cx-use' file.txt; -n", "grep"),
    # A shell given a whole script names the script's program; wrapper options and return are not programs.
    ('cmd /c "npm test && echo done"', "npm"),
    ("cmd /c npm test", "npm"),
    ("powershell -Command \"Get-Item x; node build.js\"", "node"),
    ("sudo -n systemctl restart app", "systemctl"),
    ("sudo -u www git pull", "git"),
    ("command -v node", "node"),
    ("check() { make lint || return 1; }; check", "check"),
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


@pytest.mark.parametrize("code, os, bucket", [
    (127, "", "127"), (130, "linux", "signal"), (130, "windows", "other"), (-1073741819, "windows", "win"),
    (3221225477, "", "win"), (3, "", "other"),
])
def test_an_exit_code_bucket_tells_a_signal_from_a_windows_status(code, os, bucket):
    assert tool_stats.exit_bucket(code, os) == bucket


def test_counts_carry_where_a_call_ran_and_repeats_of_one_runs_failure(fresh_db):
    ctx = {"model": "openrouter/acme/stats-dims-1.5", "mode": "code_only", "agent": "sub", "source": "openrouter"}
    error = {"status": "error", "kind": "unknown_tool", "error": "Unknown tool 'shx'"}
    for run in ("dims-run-a", "dims-run-a", "dims-run-a", "dims-run-b"):
        tool_stats.record("shx", error, run=run, **ctx)
    tool_stats.record("run_terminal_command", {"status": "done", "exit_code": 3221225477, "command": "py.exe x"},
                      os="windows", run="dims-run-a", **ctx)
    # A call that went on in the background is neither a success nor an issue: its end is counted apart.
    tool_stats.record("run_code", {"status": "done", "execution_status": "running"}, run="dims-run-a", **ctx)
    stats = tool_stats.summary(hours=1)
    [issue] = [i for i in stats["issues"] if i["tool"] == "shx"]
    # Run a hit it three times: two repeats. Run b's first is no repeat.
    assert (issue["n"], issue["repeats"], issue["modes"], issue["os"]) == (4, 2, {"code_only": 4}, {"none": 4})
    [win] = [i for i in stats["issues"] if i["tool"] == "run_terminal_command" and i["kind"] == "win"]
    assert (win["sig"], win["os"]) == ("py", {"windows": 1})
    assert stats["by_family"]["stats-dims-1-5"]["calls"] == 6
    assert stats["by_mode"]["code_only"]["calls"] == stats["by_agent"]["sub"]["calls"] == 6
    assert stats["by_os"]["windows"]["exit"] == 1 and stats["by_source"]["openrouter"]["repeats"] == 2
    moved = stats["by_tool"]["run_code"]
    assert (moved["moved"], moved["ok"], moved["failure_rate"]) == (1, 0, None)
    assert not [i for i in stats["issues"] if i["tool"] == "run_code"]


def test_a_repeat_is_the_same_failure_on_the_same_thing_and_pgrep_finding_none_is_no_exit(fresh_db):
    ctx = {"model": "stats-model-repeat", "run": "repeat-run"}
    missing = {"status": "error", "error": "No such file or directory (exit 1)"}
    # One Promise.all of reads of different missing files: no repeats; the same file again: one.
    for path in ("a.py", "b.py", "c.py", "a.py"):
        tool_stats.record("read_file", {**missing, "path": path}, phase="code", **ctx)
    tool_stats.record("run_terminal_command", {"status": "done", "exit_code": 1, "command": "pgrep -f worker"}, **ctx)
    tool_stats.record("read_file", {"status": "done", "path": "app.log", "read_fallback": True}, phase="code", **ctx)
    stats = tool_stats.summary(hours=1)
    [issue] = [i for i in stats["issues"] if "stats-model-repeat" in i["models"]]
    assert (issue["tool"], issue["n"], issue["repeats"]) == ("read_file", 4, 1)
    assert stats["by_model"]["stats-model-repeat"]["exit"] == 0
    assert stats["notes"]["read_file.read_fallback"]["n"] == 1


def test_context_names_mode_and_agent_from_the_session():
    diag = {"model": "m", "source_type": "claude", "run_id": "r1"}
    sub = {"code_only": True, "requester": {"role": "subagent"}}
    assert tool_stats.context(diag, sub) == {"model": "m", "source": "claude", "run": "r1", "mode": "code_only",
                                             "agent": "sub"}
    assert tool_stats.context(diag, {"coding": True, "unattended": True})["mode"] == "coding"
    assert tool_stats.context(diag, {"unattended": True, "requester": {"role": "main"}})["agent"] == "auto"
    assert tool_stats.context({}, {"assistant": True}) == {"model": "", "source": "", "run": "", "mode": "chat",
                                                           "agent": "assistant"}


def test_a_very_long_error_line_is_signed_at_once():
    from tests.core.helpers import quick

    assert quick(tool_stats.signature, "a." * 20_000) == quick(tool_stats.signature, "a." * 200)
    assert len(quick(tool_stats.signature, "no such file " + "a" * 50_000)) <= 128
