"""Dispatch regressions. All tool effects and command snapshots are scripted."""
import json
from unittest.mock import Mock

import pytest

from app import agent_catalog, chat_output, chat_store, chat_tools, skills, tool_stats
from app.chat_generation import parsing, policy, tool_jobs, tool_runner
from tests.core.helpers import quick_user
from tests.core.tools._support import new_thread
from tests.core.tools.test_code_mode_runner import scripted
from tests.core.tools.test_step_gate import Exec, call, one_round
from tests.core.tools.test_strict_effects import run
from tests.core.tools.test_tool_loading import run_tool


@pytest.mark.parametrize("literal", ["<function=grep></function>", "<invoke name='grep'></invoke>"])
def test_json_envelope_keeps_xml_in_arguments(literal):
    body = json.dumps({"name": "write_file", "arguments": {"path": "a", "content": literal}})
    text, calls = parsing.extract_text_tool_calls(f"<tool_call>{body}</tool_call>after", coding=True)
    assert text == "after"
    [item] = calls
    assert item["function"]["name"] == "write_file"
    assert json.loads(item["function"]["arguments"])["content"] == literal


@pytest.mark.parametrize("coding", [True, False])
def test_xml_preserves_memory_tool_and_string_fields(coding):
    xml = ("<function=remember><parameter=name>42</parameter><parameter=description>note</parameter>"
           "<parameter=body>false</parameter></function>")
    _, [item] = parsing.extract_text_tool_calls(xml, coding=coding)
    assert item["function"]["name"] == "remember"
    assert json.loads(item["function"]["arguments"]) == {"name": "42", "description": "note", "body": "false"}
    assert chat_tools.suggest_tool("read_file", '{"query":"abc","queries":[]}', coding=False) == "read_file"


def test_missing_or_invalid_delta_index_follows_id_across_calls():
    bucket = {}
    for key in ("a", "b"):
        parsing._take_calls(bucket, {"id": key, "function": {"name": "grep", "arguments": '{"pattern":"'}})
    parsing._take_calls(bucket, {"id": "b", "index": "bad", "function": {"arguments": 'y"}'}})
    parsing._take_calls(bucket, {"id": "a", "function": {"arguments": 'x"}'}})
    assert [(c["id"], json.loads(c["function"]["arguments"])) for c in bucket.values()] == [
        ("a", {"pattern": "x"}), ("b", {"pattern": "y"})]


@pytest.mark.parametrize("value", [[], 0, False])
def test_non_object_native_arguments_do_not_run_as_empty_object(value, ssh_host):
    bucket = {}
    parsing._take_calls(bucket, {"function": {"name": "list_dir", "arguments": value}})
    execute = Exec()
    [job], _ = one_round(ssh_host, list(bucket.values()), execute)
    assert not execute.calls and job.trace["kind"] == "invalid_arguments"


def test_provider_overload_boilerplate_excludes_diagnostics():
    report = {"content": "The server was busy because the backup was running."}
    assert not policy._promote_provider_content_error(report).get("error")
    retry = {"content": "The server was busy. Please try again later."}
    assert policy._promote_provider_content_error(retry)["error"]


def test_tool_schema_errors_are_not_model_capabilities():
    assert not policy._TOOLS_UNSUPPORTED.search("Invalid tools[0].function.parameters")
    assert not policy._TOOLS_UNSUPPORTED.search("Unknown field 'tools[2].schema'")
    assert policy._TOOLS_UNSUPPORTED.search("Model does not support tools")


def test_string_background_does_not_bypass_deadline_gate(ssh_host, monkeypatch):
    scripted(monkeypatch, background=True)
    execute = Exec()
    jobs, _ = one_round(ssh_host, [call(0, "run_code", code="1", description="check", background="true"),
                                   call(1, "write_file", path="a", content="x")], execute)
    assert not execute.calls and jobs[1].trace["kind"] == "not_run"


def test_output_falls_back_to_message_when_delta_has_no_text():
    out = chat_output.Output({})
    for delta in ({}, {"role": "assistant"}, {"content": "b"}):
        out.apply({"choices": [{"delta": delta, "message": {"content": "a"}}]})
    assert out.stored()["content"] == "aab"


def test_failed_skill_load_does_not_suppress_preload(monkeypatch):
    monkeypatch.setattr(skills, "load", lambda *_: "Skill `demo` loaded (origin=user).")
    monkeypatch.setattr(skills, "script_bundle", lambda *_: None)
    monkeypatch.setattr(skills, "description_for", lambda *_: "demo")
    attempt = {"id": "c0", "function": {"name": "load_skill", "arguments": '{"name":"demo"}'}}
    messages = [{"role": "assistant", "tool_calls": [attempt]},
                {"role": "tool", "tool_call_id": "c0", "content": "Unknown skill."},
                {"role": "user", "content": "/demo"}]
    kwargs = dict(user_id=1, run_id="turn", invoke={"name": "demo"})
    loaded, event = tool_jobs.apply_skill_preload(messages, **kwargs)
    assert event and loaded[-1]["content"].startswith("Skill `demo` loaded")
    assert tool_jobs.apply_skill_preload(loaded, **kwargs)[1] is None


def test_command_read_keeps_running_snapshot_if_row_finishes(ssh_host, monkeypatch):
    _, tid = new_thread(ssh_host.uid)
    monkeypatch.setattr(chat_store, "command_rows", lambda *_: {"job": {"status": "done"}})
    monkeypatch.setattr(chat_store, "command_trace", lambda *_: {"status": "done", "exit_code": 7})
    execute = Exec({None: {"status": "running"}})
    [job], _ = run(ssh_host, execute, calls=[call(0, "get_command_output", id="job")], thread_id=tid, code_only=False)
    assert job.trace["execution_status"] == "running" and job.trace.get("exit_code") is None


def test_plan_index_only_lists_loadable_tools(fresh_db):
    text, _ = run_tool("search_tools", {"query": "index"}, uid=quick_user(), session={"subagent_type": "plan"})
    payload = json.loads(text)
    assert {row["name"] for row in payload["index"]} == set(payload["packs"]["workspace"])
    assert "read_file" in payload["packs"]["workspace"]
    assert all(names and set(names) <= set(agent_catalog.PLAN_TOOLS) for names in payload["packs"].values())


def test_non_string_queries_do_not_spend_search_budget(fresh_db, monkeypatch):
    budgets = {}
    search = Mock(side_effect=AssertionError("unexpected search"))
    monkeypatch.setattr(chat_tools, "search_bulk", search)
    _, trace = run_tool("web_search", {"queries": [None, False], "query": 12}, uid=quick_user(), budgets=budgets)
    assert trace["kind"] == "no_valid_query" and not budgets and not search.called


def test_malformed_tool_names_are_filtered_before_restriction_checks(fresh_db):
    text, trace = run_tool("search_tools", {"names": [{}, "grep"]}, uid=quick_user(), session={"subagent_type": "plan"})
    assert trace["status"] == "done" and json.loads(text)["loaded"] == ["grep"]


def test_unparseable_error_codes_fall_back_to_status():
    for value in ("²", "9" * 5000):
        assert policy._error_code_and_message({"code": value, "status": "503"})[0] == 503


def test_failed_pre_execution_checkpoint_does_not_record_success(ssh_host, monkeypatch):
    record = Mock()
    monkeypatch.setattr(tool_stats, "record", record)
    execute = Exec()

    def persist(jobs):
        if jobs[0].started and not jobs[0].done:
            raise tool_runner.CheckpointFailed("interrupted")

    with pytest.raises(tool_runner.CheckpointFailed):
        run(ssh_host, execute, calls=[call(0, "read_file", path="a")], persist=persist, code_only=False)
    assert not execute.calls and not record.called


def test_handoff_marker_fits_inside_display_limit():
    out = chat_output.Output({})
    out.fold_handoff("a" * 25000 + "end", "compact")
    summary = out.stored()["segments"][-1]["summary"]
    assert len(summary) == 24000 and "cut for display" in summary and summary.endswith("end")
