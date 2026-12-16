"""run_code telemetry contracts. The worker and every host call are scripted."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import chats, code_mode, tool_failures, tool_stats
from app.chat_generation import tool_runner
from tests.core.helpers import quick_user

MODEL = "stats-contracts"


def test_ownership_is_not_a_model_error_and_javascript_subtypes_keep_their_issue_kind(fresh_db):
    for error in ("Error: Stopped: the run_code call that made it has ended: code it left running cannot call tools",
                  "SyntaxError: unexpected token", "ReferenceError: missing",
                  "TypeError: undefined", "other error"):
        tool_stats.record("run_code", {"status": "error", "kind": "code_error", "error": error}, model=MODEL)
    tool_stats.record("run_code", {"status": "error", "error": "Stopped: this run_code call has ended."}, model=MODEL)
    for kind, stats_kind in (("code_error", "run_ended"), ("code_error", "call_failed"), ("command_failed", "")):
        tool_stats.record("run_code", {"status": "error", "kind": kind, "stats_kind": stats_kind,
                                       "error": "TypeError: from another tool", "sig": "scripted"}, model=MODEL)
    data = tool_stats.telemetry_analytics(model=MODEL)
    assert {r["key"]: r["n"] for r in data["by_kind"]} == {
        "run_ended": 3, "code_error": 4, "command_failed": 1, "call_failed": 1}
    assert {r["kind"]: r["likely_cause"] for r in data["issues"]} == {
        "run_ended": "fuse", "code_error": "model", "command_failed": "command", "call_failed": "cascade"}
    assert {r["kind"]: r["n"] for r in data["notes"]} == {"syntax_error": 1, "reference_error": 1, "type_error": 1}


def test_snippet_notes_pair_bounded_batch_and_reuse_buckets_with_final_outcomes(fresh_db):
    for calls, status, reuse in ((0, "error", True), (1, "done", False), (2, "done", True), (4, "done", True),
                                 (1000, "error", False), (1, "running", True)):
        tool_stats.snippet_outcome(calls, status, reuse, model=MODEL)
        tool_stats.record("run_code", {"status": status, "calls": calls}, model=MODEL)
    data = tool_stats.telemetry_analytics(model=MODEL)
    assert data["kpis"]["calls"] == 6
    assert {r["kind"]: r["n"] for r in data["notes"]} == {
        "calls_0_error": 1, "calls_1_ok": 1, "calls_2_4_ok": 2, "calls_5p_error": 1,
        "reuse_ok": 2, "reuse_error": 1, "no_reuse_ok": 1, "no_reuse_error": 1}


def test_payload_uses_all_outcomes_but_latency_only_uses_calls_that_ran(fresh_db):
    tool_stats.count("read_file", "ok", model=MODEL, in_chars=10, out_chars=20, ms=12)
    tool_stats.count("read_file", "moved", model=MODEL, in_chars=30, out_chars=40, truncated=True, ms=100)
    tool_stats.count("read_file", "not_run", model=MODEL, in_chars=5)
    data = tool_stats.telemetry_analytics(model=MODEL)
    for row in (data["kpis"], data["tools"][0], data["phase_split"]["direct"]):
        assert (row["avg_in_chars"], row["avg_out_chars"], row["truncation_rate"], row["avg_ms"]) == (15, 20, 0.3333, 12)
    assert data["phase_split"]["code"]["avg_in_chars"] is None


def _round(monkeypatch, run, execute_tool=None):
    monkeypatch.setattr(code_mode, "run", run)
    call = {"id": "call-1", "type": "function", "function": {"name": "run_code", "arguments": '{"code":"1"}'}}
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))

    async def go():
        async for item in tool_runner.run_tools([call], user_id=quick_user(), thread_id=1, request=request,
                                                allowed_urls=set(), completion_i=0, budgets={}, coding=True,
                                                diag={"model": MODEL}, execute_tool=execute_tool):
            if isinstance(item, list):
                return item

    return asyncio.run(go())


@pytest.mark.parametrize("phase", ["code", "code_bg"])
def test_only_missing_exists_probes_are_normal_answers(fresh_db, monkeypatch, phase):
    logged = []
    monkeypatch.setattr(tool_failures, "record", lambda **kw: logged.append(kw["kind"]))

    async def run(arguments, *, call, background, **kw):
        read = call if phase == "code" else background.call
        for path, probe in (("missing", True), ("missing", False), ("denied", True)):
            _, trace = await read("read_file", {"path": path}, probe=probe)
            assert trace["status"] == "error"  # The worker still needs the raw response to return false.
        return "ok", {"status": "done"}

    async def execute(name, arguments, **kw):
        kind = "permission_denied" if "denied" in arguments else "not_found"
        return "Not found", {"status": "error", "kind": kind, "error": "Not found"}

    _round(monkeypatch, run, execute)
    data = tool_stats.telemetry_analytics(model=MODEL, phase=phase)
    assert logged == ["not_found", "permission_denied"]
    k = data["kpis"]
    assert (k["ok"], k["error"], k["repeats"], k["out_chars"]) == (1, 2, 0, 3 * len("Not found"))
    assert [(r["key"], r["n"]) for r in data["notes"]] == [("read_file.exists_missing", 1)]


@pytest.mark.parametrize("value_cut, result_limit, cuts", [(False, 100, 0), (True, 100, 1), (False, 10, 1)])
def test_model_cuts_count_but_row_clips_do_not(fresh_db, monkeypatch, value_cut, result_limit, cuts):
    monkeypatch.setattr(chats, "TOOL_OUTPUT_MAX", 5)
    monkeypatch.setattr(tool_runner, "CODE_RESULT_CHARS", result_limit)
    monkeypatch.setattr(code_mode, "keep", lambda owner, text: "fake-result")

    async def run(arguments, **kw):
        return "x" * 20, {"status": "done", "truncated": value_cut}

    [job] = _round(monkeypatch, run)
    assert job.trace["truncated"] and job.trace["output_retained_chars"] == 5
    k = tool_stats.telemetry_analytics(model=MODEL)["kpis"]
    assert (k["truncated"], k["out_chars"]) == (cuts, 20)
