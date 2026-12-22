"""Failed tool-call log: root-cause classification, clipping that keeps the
useful end of a traceback, fingerprint grouping, retention, and a real turn
whose hallucinated tool call lands in the log."""
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from app import db, tool_failures
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames


@pytest.mark.parametrize("text, kind", [
    ("unknown tool", "unknown_tool"),
    ("Tool is not loaded. Call search_tools", "tool_not_loaded"),
    ("arguments were invalid JSON", "invalid_arguments"),
    ("rg: regex parse error:\n    print(\nunclosed group", "invalid_arguments"),
    ("Tool error: no valid query.", "no_valid_query"),
    ("Search budget for this turn is exhausted.", "budget_exhausted"),
    ("Search rate limit reached. Try again shortly.", "rate_limited"),
    ("That URL is not an allowed public HTTPS address.", "not_allowed"),
    ("Refused to fetch a non-public address.", "not_allowed"),
    ("Page returned HTTP 403.", "upstream_error"),
    ("agent timed out", "upstream_error"),
    # A timed-out permission ask is a denial, not an outage.
    ("Permission request timed out (no user response).", "permission_denied"),
    # The Auto-mode judge's refusal is policy, not the user's decision.
    ("Permission denied by Jev (Auto mode automation), not by the user.", "judge_denied"),
    ("subagent not found", "not_found"),
    # A missing file or path is not_found, not a generic tool_error.
    ("cat: notes.txt: No such file or directory", "not_found"),
    ("Cannot find path 'C:\\app\\x' because it does not exist.", "not_found"),
    ("GetFileAttributesEx C:\\app\\x: The system cannot find the path specified. (exit 1)", "not_found"),
    ("open C:\\app\\x.txt: The system cannot find the file specified. (exit 1)", "not_found"),
    ("unknown host alias", "not_found"),
    ("vault locked", "vault_locked"),
    ("agent is offline", "unavailable"),
    ("unknown skill", "unknown_skill"),
    ("Page returned HTTP 404 (not found).", "not_found"),
    ("edits[0]: old_string is not unique (3 occurrences)", "invalid_arguments"),
    ("grep: missing closing parenthesis (exit 2)", "invalid_arguments"),
    ("chat_title option 1 must be text of 1-80 characters", "invalid_arguments"),
    ("file is larger than 2000000 characters; pass offset and limit to read part of it", "too_large"),
    ("line 4 is longer than the connector's 64KB read frame; inspect it with grep", "too_large"),
    ("file is not UTF-8 text (exit 1)", "not_text"),
    ("image read requires read_binary support; update the connector", "outdated_connector"),
    ("refusing to use the Fuse temp dir: /tmp/fuse is not a directory owned by this account", "unsafe_temp"),
    ("mystery", "tool_error"),
    ("", "tool_error"),
])
def test_errors_are_bucketed_by_root_cause(text, kind):
    assert tool_failures.classify(text) == kind


def test_an_explicit_kind_wins_over_the_text():
    assert tool_failures.classify("unknown tool", kind="internal_exception") == "internal_exception"
    assert tool_failures.classify("unknown tool", kind="not-a-kind") == "unknown_tool"


def test_a_generic_tool_error_still_reads_the_text_and_a_judges_denial_is_its_own():
    assert tool_failures.classify("edits[0]: old_string is not unique", kind="tool_error") == "invalid_arguments"
    assert tool_failures.classify("Permission denied by Jev (Auto mode automation)", kind="permission_denied") == "judge_denied"
    assert tool_failures.classify("Permission denied by user.", kind="permission_denied") == "permission_denied"


def test_run_code_failures_keep_their_kind_whatever_the_output_says():
    # A failed command's output can read like any bucket ("not found", "timed out", "permission denied").
    error = "sh npm test: exited 1\n--- output ---\nError: module not found; request timed out"
    assert tool_failures.classify(error, kind="command_failed") == "command_failed"
    assert tool_failures.classify("read_file a.txt: file not found", kind="code_error") == "code_error"


def test_run_code_limits_and_runner_failures_keep_their_kind():
    # By its text a run_code timeout read as an upstream outage.
    for kind in ("timeout", "memory", "cpu", "worker", "busy"):
        assert tool_failures.classify("run_code timed out after 300000ms.", kind=kind) == kind


def test_a_record_round_trips_with_its_fields_clipped(fresh_db):
    uid = quick_user()
    trace = "Traceback (most recent call last):\n" + "  frame\n" * 1000 + "TypeError: cannot unpack coroutine"
    new_id = tool_failures.record(
        tool_name="web_search", error="Tool error: no valid query.", kind="no_valid_query",
        arguments='{"query":"' + "x" * 9000, call_id="call_0", user_id=uid, thread_id=7, run_id="run-1",
        model="glm-5.3-flash", source_type="zai", round_index=2, phase="search", latency_ms=123,
        trace={"name": "web_search", "status": "error", "blob": "y" * 9000}, exception=trace,
        reasoning="r" * 5000, user_text="who won the game",
    )
    assert new_id
    [row] = tool_failures.recent()
    assert (row["error_kind"], row["model"], row["round_index"], row["user_id"]) == ("no_valid_query", "glm-5.3-flash", 2, uid)
    assert len(row["arguments"]) == tool_failures.ARGUMENTS_MAX
    assert len(row["reasoning"]) == tool_failures.REASONING_MAX
    # The traceback keeps its last lines, where the exception is named.
    assert len(row["exception"]) == tool_failures.EXCEPTION_MAX
    assert row["exception"].endswith("TypeError: cannot unpack coroutine")
    # An oversized trace stays parseable JSON with its key fields.
    assert row["trace"]["truncated"] is True and row["trace"]["name"] == "web_search"


def test_filters_summary_and_fingerprints_group_one_failure_once(fresh_db):
    common = "Page returned HTTP 403. " + "x" * 150
    for n in range(4):
        tool_failures.record(tool_name="fetch_url", error=common + f" request {n}", model="a" if n < 3 else "b")
    tool_failures.record(tool_name="fetch_url", error="Page returned HTTP 500.", model="b")
    tool_failures.record(tool_name="web_search", error="unknown tool", model="b", user_id=42)
    assert len(tool_failures.recent(kind="upstream_error")) == 5
    assert len(tool_failures.recent(tool="web_search")) == 1
    assert len(tool_failures.recent(model="b")) == 3
    assert len(tool_failures.recent(user_id=42)) == 1
    summary = tool_failures.summary(hours=24)
    assert summary["total"] == 6
    assert summary["by_kind"] == {"upstream_error": 5, "unknown_tool": 1}
    assert summary["by_tool"] == {"fetch_url": 5, "web_search": 1}
    prints = tool_failures.fingerprints(hours=24)
    # Errors that differ only after the first 160 characters are one cluster.
    assert [(p["tool_name"], p["n"], p["models"]) for p in prints][0] == ("fetch_url", 4, 2)
    assert len(prints) == 3
    pack = tool_failures.analysis_pack(limit=10, hours=24)
    assert set(pack) >= {"guide", "summary", "rates", "fingerprints", "recent"}


def test_old_rows_are_pruned_to_the_retention_window(fresh_db):
    with patch.object(tool_failures, "PRUNE_EVERY", 1), patch.object(tool_failures, "RETENTION_ROWS", 3):
        ids = [tool_failures.record(tool_name="t", error=f"e{n}") for n in range(6)]
    assert all(ids)
    assert [r["error"] for r in tool_failures.recent()] == ["e5", "e4", "e3"]


def test_rows_older_than_the_age_limit_are_pruned(fresh_db):
    old = tool_failures.record(tool_name="t", error="old")
    db.execute("UPDATE tool_failures SET created_at=? WHERE id=?", ("2020-01-01T00:00:00Z", old))
    with patch.object(tool_failures, "PRUNE_EVERY", 1):
        tool_failures.record(tool_name="t", error="new")
    assert [r["error"] for r in tool_failures.recent()] == ["new"]


def test_secrets_are_scrubbed_from_every_stored_text(fresh_db):
    token = "ghp_" + "a1B2c3D4e5" * 3 + "f6G7h8"
    tool_failures.record(
        tool_name="run_terminal_command", error=f"auth failed for https://bob:hunter22@git.example.com with {token}",
        arguments='{"command": "PGPASSWORD=hunter22 psql -c \'select 1\'", "header": "Authorization: Bearer abcdefgh12345"}',
        trace={"name": "run_terminal_command", "command": "export API_KEY=zzzz9999yyyy"},
        reasoning=f"use {token}", user_text="my key is sk-proj-" + "Q" * 30,
    )
    [row] = tool_failures.recent()
    stored = " ".join(str(row[k]) for k in ("error", "arguments", "trace", "reasoning", "user_text"))
    for value in ("hunter22", token, "abcdefgh12345", "zzzz9999yyyy", "Q" * 30):
        assert value not in stored
    assert "PGPASSWORD=<secret>" in row["arguments"] and row["trace"]["name"] == "run_terminal_command"


def test_recording_never_raises(fresh_db):
    with patch.object(db, "tx", side_effect=RuntimeError("boom")):
        assert tool_failures.record(tool_name="x", error="y") is None
    assert tool_failures.record(tool_name="x", error="y", trace={"bad": object()}) is not None


def test_a_hallucinated_tool_call_in_a_real_turn_is_logged(fresh_db):
    uid = quick_user()
    with fake_provider(tool_call_frames([("c1", "summon_dragon", {"color": "red"})]), text_frames("Sorry.")):
        _, run = run_async(run_turn(uid, "summon a dragon"))
    assert run["status"] == "completed"
    [row] = tool_failures.recent(user_id=uid)
    assert (row["tool_name"], row["error_kind"], row["call_id"]) == ("summon_dragon", "unknown_tool", "c1")
    assert row["run_id"] == run["id"] and '"red"' in row["arguments"]
    assert row["user_text"].startswith("summon a dragon")


def test_the_script_does_not_reexec_from_its_own_venv(tmp_path, monkeypatch):
    # A copy with a venv of its own; the sandbox raises on any exec.
    source = Path(__file__).resolve().parents[3] / "scripts" / "tool_failures.py"
    script = tmp_path / "scripts" / "tool_failures.py"
    python = tmp_path / "venv" / "bin" / "python"
    for path in (script, python):
        path.parent.mkdir(parents=True)
    script.write_text(source.read_text())
    python.touch()
    monkeypatch.setenv("DATABASE_POOL_SIZE", "1")
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
    monkeypatch.setitem(sys.modules, "app", None)
    with pytest.raises(ModuleNotFoundError):
        runpy.run_path(str(script))
