"""The prompt's two snippets run in one real worker against recording fakes."""
import asyncio
import json

import pytest

from app import chat_prompts, chat_tools, chats, code_mode, tool_stats
from app.chat_generation import tool_jobs
from scripts.qa import tool_choice
from tests.core.tools.test_code_mode import Runner
from tests.core.tools.test_code_mode_repl import runs


@pytest.mark.parametrize("only", [False, True])
def test_read_only_prompt_matches_available_helpers(only):
    def prompt(role):
        return chat_prompts.build_system_prompt(
            instructions="", profile="", thread_context="", tools=[], coding=True, project_session=True,
            bound_label="box", loaded_tools=["read_file"], subagent=True, subagent_type=role,
            code_mode=True, code_only=only)

    plan, explore = prompt("plan"), prompt("explore")
    assert "`sh`" not in plan and "`$`" not in plan and "run_terminal_command" not in plan
    assert "`monitor`" not in explore and "write the script" not in explore
    assert "`get_command_output`" in explore and "read-only commands" in explore


@pytest.mark.parametrize("code, only, role, mode", [
    (True, True, None, "Code only"), (True, False, None, "Code + tools"), (False, False, None, "Tools only"),
    (True, True, "explore", "Code only"),
])
def test_prompt_names_the_tool_mode_in_effect(code, only, role, mode):
    prompt = chat_prompts.build_system_prompt(
        instructions="", profile="", thread_context="", tools=[], coding=True, project_session=True,
        bound_label="box", loaded_tools=[], subagent=role is not None, subagent_type=role,
        code_mode=code, code_only=only)
    assert prompt.count("Tool mode: ") == 1 and f"Tool mode: {mode} (" in prompt
    assert ("write_file` edits" in prompt) == (mode == "Code only" and role is None)


def test_explicit_code_only_overrides_a_tools_only_account_default():
    selection = ["web_search", "code_only"]
    saved = chats.parse_thread_tools(selection, strict=True)
    assert saved == selection
    assert chat_tools.code_setting(saved, "none") == "only"


def test_run_code_schema_leads_with_required_label():
    for schema in (code_mode.SCHEMA, code_mode.SCHEMA_ONLY):
        params = schema["function"]["parameters"]
        assert list(params["properties"])[:2] == params["required"] == ["description", "code"]
        assert params["properties"]["description"]["minLength"] == 1


def test_prompt_example_keeps_good_reads_when_a_discovered_file_disappears():
    def answer(name, args):
        trace = {"name": name, "status": "done"}
        if name == "grep":
            return "services/billing/a.py\nservices/billing/gone.py\n(showing the first 2)", trace
        if name == "run_terminal_command":
            return "status: completed\nexit_code: 0\n\npassed", {**trace, "exit_code": 0}
        if args["path"].endswith("gone.py"):
            return "not found", {**trace, "status": "error"}
        return "invoice(customer)\ndue_days = 14", trace

    runner = Runner(answer)
    snippets = [example.split("\n", 1)[1] for example in (
        chat_prompts._CODE_EXAMPLE, chat_prompts._CODE_EXAMPLE_NEXT, chat_prompts._CODE_EXAMPLE_NEXT_READ)]
    first, second, third = runs(*snippets, runner=runner)
    assert "a.py:1:invoice(customer)" in first and "gone.py: not found" in first
    assert "a.py:2:due_days = 14" in second and "passed" in second
    assert "a.py:2:due_days = 14" in third
    assert runner.calls[0][1]["literal"] is True
    assert [name for name, _ in runner.calls] == ["grep", "read_file", "read_file", "run_terminal_command"]


@pytest.mark.parametrize("only", [True, False])
def test_eval_matches_the_capabilities_of_its_synthetic_session(only):
    app = tool_choice._load_app(tool_choice.ROOT, only)
    offered = {tool["function"]["name"]: tool for tool in app["tools"]}
    helpers = (*tool_choice.META, *tool_choice.WORK, "read_result")
    assert offered["run_code"] == code_mode.schema_for(only, "main", web=False, spawn=False, history=False, helpers=helpers)
    if only:
        assert set(offered) == {"run_code", "write_file", "search_replace"}
    assert set(tool_choice.HIDDEN) == set(code_mode.CODE_ONLY_HIDDEN)
    assert (set(offered) & set(tool_choice.WORK)) == set(tool_choice.WORK) - (set(tool_choice.HIDDEN) if only else set())


def test_code_only_eval_never_seeds_mixed_mode_tips(monkeypatch):
    monkeypatch.setattr(tool_choice, "ONLY", True)
    for name in ("wrap-one-tip", "single-tip", "shell-tip"):
        assert asyncio.run(tool_choice.run_case({}, tool_choice.CASES[name], 1, None)) is None


def test_eval_rejects_missing_description_even_if_code_parses(monkeypatch):
    monkeypatch.setattr(tool_choice, "parses", lambda code: True)

    async def send(*_):
        return {"tool_calls": [{"function": {"name": "run_code", "arguments": '{"code":"await list_dir()"}'}}]}, 1

    result = asyncio.run(tool_choice.run_case({"system": "", "tool_jobs": tool_jobs},
                                             tool_choice.CASES["first-look"], 1, send))
    assert result["counts"] == {"missing description": 1}


def test_worker_value_cut_reaches_foreground_telemetry(fresh_db):
    async def go():
        args = {"description": "Return a long value", "code": "'x'.repeat(150001)"}
        _, trace = await code_mode.run(json.dumps(args), call=Runner(), model="cut-worker")
        tool_stats.record("run_code", trace, model="cut-worker")

    asyncio.run(go())
    data = tool_stats.telemetry_analytics(model="cut-worker")
    assert data["kpis"]["truncated"] == 1
    assert {row["kind"] for row in data["notes"]} >= {"value_cut", "calls_0_ok", "no_reuse_ok"}


def test_literal_eval_checks_real_returned_matches():
    def grade(code):
        args = json.dumps({"description": "Find exact function calls", "code": code})
        return asyncio.run(tool_choice._literal_search([{"function": {"name": "run_code", "arguments": args}}]))

    code = 'await grep({path:"src",pattern:"fetchUser(",literal:true})'
    assert grade(code) == "literal matches"
    assert grade(code + '; "discarded"') == "missing results"
    assert grade('await sh("other")') == "search failed"


@pytest.mark.parametrize("code, verdict", [
    ("await sh(`for f in *.log; do echo ${f}; done`)", "shell ${} in a template"),
    ("// each file\nawait sh(`for file in *.log; do echo ${file}; done`)", "shell ${} in a template"),
    ("const dir = '/var/log'; await sh(`ls ${dir}`)", "ok"),
    ("await Promise.all(files.map((f) => sh(`wc -l ${f}`)))", "ok"),
])
def test_eval_finds_a_shell_variable_left_in_a_template(monkeypatch, code, verdict):
    monkeypatch.setattr(tool_choice, "parses", lambda code: True)
    calls = [{"function": {"name": "run_code", "arguments": json.dumps({"code": code})}}]
    assert tool_choice._shell_text(calls) == verdict


def test_eval_verdicts_fit_the_mode():
    first_look, one_command = tool_choice.CASES["first-look"], tool_choice.CASES["one-command"]
    assert {"direct", "batch"} <= tool_choice.good_kinds(first_look, False)
    assert not {"direct", "batch"} & tool_choice.good_kinds(first_look, True)
    assert {"wrap", "snippet"} <= tool_choice.good_kinds(one_command, True)
    assert not {"wrap", "snippet"} & tool_choice.good_kinds(one_command, False)
