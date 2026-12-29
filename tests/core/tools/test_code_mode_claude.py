"""run_code changes after Claude Code's Code Mode: code-only agents, the
step-cost framing, notes beside a value, per-run counts, the console part,
and the early move to the background in unattended chats."""
from __future__ import annotations

import asyncio
import json
import re

from app import agent_catalog, chat_prompts, chat_tools, chats, code_mode
from app.chat_generation import tool_jobs, tool_runner
from app.chat_generation.tool_jobs import ToolJob
from tests.core.agents._support import coding_user, tool_names, tool_result
from tests.core.helpers import fake_provider, run_async, run_turn, text_frames, tool_call_frames
from tests.core.runs._support import fake_tools
from tests.core.tools._support import make_project, new_thread
from tests.core.tools.test_code_mode import Runner, _Connected, one_round, project_thread, run_code, value_of
from tests.core.tools.test_code_mode_repl import Moves

BASE = dict(instructions="", profile="", thread_context="", tools=[], coding=True, project_session=True,
            bound_label="box", loaded_tools=list(agent_catalog.WORKSPACE_NAMES))


def test_code_only_is_every_model_and_agent_by_default_and_follows_the_settings(monkeypatch):
    from app.config import Settings

    defaults = Settings.model_fields
    monkeypatch.setattr(code_mode, "available", lambda: True)
    monkeypatch.setattr(code_mode.settings, "code_only_models", defaults["code_only_models"].default)
    for kind in ("main", "general-purpose", "explore", "plan"):
        assert code_mode.code_only("zai/glm-5.3", kind) and code_mode.code_only("claude/claude-opus-5-5", kind)
    monkeypatch.setattr(code_mode.settings, "code_only_models", "claude-")
    assert not code_mode.code_only("zai/glm-5.3", "main")
    monkeypatch.setattr(code_mode.settings, "code_only_agents", "explore")
    assert not code_mode.code_only("claude/claude-opus-5-5", "main")
    monkeypatch.setattr(code_mode.settings, "code_only_models", "")
    assert not code_mode.code_only("claude/claude-opus-5-5", "general-purpose")
    monkeypatch.setattr(code_mode.settings, "code_only_models", "(")
    assert not code_mode.code_only("claude/claude-opus-5-5", "general-purpose")


def test_a_code_only_prompt_has_no_direct_file_tools_to_choose():
    only = chat_prompts.build_system_prompt(**BASE, code_mode=True, code_only=True)
    assert "`run_code` is your file and shell tool, apart from the direct edits below" in only
    assert "calling them directly fails" in only
    assert "A snippet with one call is fine" in only
    assert "Pictures (png, jpg, webp, gif) also go through `await read_file(path)` inside `run_code`" in only
    assert "Pass `background: true` to `run_terminal_command` inside `run_code` only" in only
    assert "direct `search_replace` or `write_file` call" in only and "Choosing, for each step" not in only
    loaded = next(line for line in only.splitlines() if line.startswith("Loaded tools:"))
    assert "read_file" not in loaded and "In code, use the file functions" in only
    hybrid = chat_prompts.build_system_prompt(**BASE, code_mode=True)
    assert "Choosing, for each step" in hybrid and "each step is a full model round trip" in hybrid
    explore = chat_prompts.build_system_prompt(**{**BASE, "loaded_tools": ["read_file"]}, code_mode=True, code_only=True,
                                               subagent=True, subagent_type="explore")
    assert "Every read, search and command in this session" in explore


def test_a_turn_for_a_code_only_model_offers_run_code_and_no_direct_file_tools(ssh_host, monkeypatch):
    monkeypatch.setattr(code_mode.settings, "code_only_models", "^offline$")
    monkeypatch.setattr(code_mode.settings, "code_only_agents", "main")

    async def body():
        with fake_provider(text_frames("ok")) as provider:
            await run_turn(ssh_host.uid, "look around", thread=project_thread(ssh_host))
        return provider.bodies[0]

    sent = run_async(body())
    names = {t["function"]["name"] for t in sent["tools"]}
    assert "run_code" in names and not names & set(code_mode.CODE_ONLY_HIDDEN)
    # Long edits and new files go direct: their text needs no JavaScript string around it.
    assert {"search_replace", "write_file"} <= names
    run_code = next(t for t in sent["tools"] if t["function"]["name"] == "run_code")
    assert "declare function $(" in run_code["function"]["description"]
    assert names == {"run_code", "write_file", "search_replace"}
    assert "search_tools" in run_code["function"]["description"]
    assert "`run_code` is your file and shell tool" in sent["messages"][0]["content"]


def test_a_code_only_agents_direct_file_call_is_refused_with_the_run_code_form(ssh_host):
    make_project(ssh_host.uid, ssh_host.host_id, ssh_host.root)
    _, thread_id = new_thread(ssh_host.uid)
    call = {"id": "call-1", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "a"})}}

    async def go():
        async for item in tool_runner.run_tools(
                [call], user_id=ssh_host.uid, allowed_urls=set(), request=_Connected(), completion_i=0, budgets={},
                thread_id=thread_id, loaded=list(agent_catalog.WORKSPACE_NAMES), execute_tool=chat_tools.execute_tool,
                session={"coding": True, "bound_host_id": ssh_host.host_id, "bound_cwd": ssh_host.root, "run_id": "",
                         "code_only": True}):
            if isinstance(item, list):
                return item

    [job] = asyncio.run(go())
    assert job.trace["status"] == "error" and "call it inside run_code" in tool_jobs._tool_messages([job])[1]["content"]


def test_a_value_says_which_helper_names_stayed_local_and_when_a_promise_became_text():
    text, _ = run_code("const file = 'a.py';\nfile", Runner())
    assert "this run's own `file` stayed in this run" in text
    text, _ = run_code("const p = read_file('a');\n'got ' + p", Runner())
    assert text.startswith("got [object Promise]") and "turned a promise into text" in text
    text, _ = run_code("const body = await read_file('a');\n'got ' + body", Runner())
    assert "turned a promise into text" not in text


def test_a_reader_chained_without_await_gets_the_parentheses_hint():
    text, trace = run_code("file('a').text().split('\\n')", Runner())
    assert trace["status"] == "error" and "`.text()` returns a promise" in text


def test_calls_the_gate_refused_are_listed_with_their_reason_and_counted():
    def answer(name, args):
        if name == "run_terminal_command":
            return "The user denied it", {"name": name, "status": "error", "kind": "permission_denied"}
        return "From host box:\nok", {"name": name, "status": "done", "host": "box"}

    text, trace = run_code("await read_file('a');\ntry { await sh('rm -r build'); } catch (e) {}\n'went on'", Runner(answer))
    assert text.startswith("went on") and "Calls refused while this ran (1):\n- run_terminal_command rm -r build: The user denied it" in text
    assert {k: trace[k] for k in ("outcome", "calls", "failed_calls", "refused_calls", "lane")} == {
        "outcome": "ok", "calls": 2, "failed_calls": 1, "refused_calls": 1, "lane": "foreground"}
    assert trace["code_chars"] > 0


def test_console_output_comes_apart_from_the_value_and_a_cut_part_names_its_key():
    text, _ = run_code("console.log('note');\n42", Runner())
    assert text.startswith("<result>\n42\n</result>\n<console>\nnote\n</console>\n")
    text, _ = run_code("({big: 'x\\n'.repeat(30000), n: 1})", Runner())
    assert re.search(r"characters \d+-\d+ of 60000 cut from big: a variable holding this text has them as \.slice\(", text)


def test_an_unattended_run_without_a_timeout_moves_to_the_background_early():
    moves = Moves()

    async def go():
        text, trace = await code_mode.run(json.dumps({"code": "await sleep(2500);\n'late'", "description": "Slow"}),
                                          call=Runner(), kernel=("u", 9, ""), background=moves.background, detach_s=1)
        return text, trace, await moves.jobs["j1"]

    text, trace, (result, ok) = asyncio.run(go())
    assert trace["background"] and "after 1 s" in text and ok and result.startswith("late")


def _first_request(h, tools, project):
    thread = chats.create_thread(h.uid, model="offline", tools=tools, kind="project", host_id=h.host_id,
                                 project_id=project)

    async def body():
        with fake_provider(text_frames("ok")) as provider:
            await run_turn(h.uid, "look around", thread=thread)
        return provider.bodies[0]

    sent = run_async(body())
    return {t["function"]["name"] for t in sent["tools"]}, sent["messages"][0]["content"]


def test_the_three_code_modes_offer_run_code_alone_beside_the_tools_or_not_at_all(ssh_host, monkeypatch):
    from app import hosts

    monkeypatch.setattr(code_mode.settings, "code_only_models", ".*")
    hosts.set_settings(ssh_host.uid, agent_coding=True)
    project = make_project(ssh_host.uid, ssh_host.host_id, ssh_host.root)
    monkeypatch.setattr("app.search.egress.available", lambda uid: True)
    direct = set(code_mode.CODE_ONLY_WORKSPACE) | {"web_search", "fetch_url", "monitor", "load_skill", "copy_file"}
    names, system = _first_request(ssh_host, ["web_search"], project)
    assert "run_code" in names and not names & direct and "is your file and shell tool" in system
    assert "`web_search` and `fetch_url` only inside `run_code`" in system
    names, system = _first_request(ssh_host, ["web_search", chat_tools.CODE_MIXED], project)
    assert "run_code" in names and direct <= names
    assert "Use run_code for most steps" in system and "is your only file and shell tool" not in system
    names, system = _first_request(ssh_host, ["web_search", chat_tools.CODE_NONE], project)
    assert "run_code" not in names and direct <= names and "run_code" not in system


def test_code_only_web_calls_must_come_from_run_code(fresh_db, monkeypatch):
    uid = coding_user()
    monkeypatch.setattr(code_mode.settings, "code_only_models", ".*")
    monkeypatch.setattr("app.search.egress.available", lambda uid: True)
    thread = chats.create_thread(uid, model="offline", tools=["web_search", "code_only"])
    search = {"queries": ["python pathlib"]}
    fetch = {"url": "https://docs.python.org/3/library/pathlib.html"}
    direct = tool_call_frames([("s", "web_search", search), ("f", "fetch_url", fetch)])
    code = f"[await web_search({json.dumps(search)}), await fetch_url({json.dumps(fetch)})]"
    nested = tool_call_frames([("c", "run_code", {"description": "Read docs", "code": code})])
    with fake_tools() as web, fake_provider(direct, nested, text_frames("done")) as provider:
        run_async(run_turn(uid, "look up pathlib", thread=thread))
    first, retry, result = provider.bodies
    assert not tool_names(first) & {"web_search", "fetch_url"}
    for call_id in ("s", "f"):
        assert "call it inside run_code" in tool_result(retry, call_id)
    assert web.calls == [("web_search", search), ("fetch_url", fetch)]
    assert all(f"result of {name}" in tool_result(result, "c") for name, _ in web.calls)


def test_a_subagent_takes_the_chats_code_mode_of_now_over_its_parents_turn():
    assert chat_tools.code_setting(chat_tools.parse_tool_names(["code_mixed", "code_none"])) == "none"
    assert chat_tools.code_setting(["web_search"]) == "only"
    assert chat_tools.with_code_setting(["web_search", "code_mixed"], ["code_none"]) == ["web_search", "code_none"]
    assert chat_tools.with_code_setting(["code_none"], ["web_search"]) == []


def test_a_chat_without_its_own_code_mode_follows_the_accounts_default():
    assert chat_tools.code_setting(["web_search"], "mixed") == "mixed"
    assert chat_tools.code_setting(["code_only"], "mixed") == "only"
    assert chat_tools.code_setting([], "bogus") == "only"
    assert chat_tools.parse_tool_names(["code_only", "web_search", "code_mixed"]) == ["web_search", "code_mixed"]


def _round(h, thread_id, call, session):
    async def go():
        async for item in tool_runner.run_tools(
                [call], user_id=h.uid, allowed_urls=set(), request=_Connected(), completion_i=0, budgets={},
                thread_id=thread_id, loaded=list(agent_catalog.WORKSPACE_NAMES), execute_tool=chat_tools.execute_tool,
                session=session):
            if isinstance(item, list):
                return item

    return asyncio.run(go())


def test_a_picture_read_from_code_is_shown_to_the_model(ssh_host):
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (40, 20), "red").save(out, format="PNG")
    ssh_host.fs.write(f"{ssh_host.root}/shot.png", out.getvalue())
    text, jobs, _ = one_round(ssh_host, "(await read_file('shot.png')).split('\\n')[0]")
    assert text.startswith("Image: PNG, 40×20")
    sent = tool_jobs._tool_messages(jobs)
    assert any(part.get("type") == "image_url" for m in sent if isinstance(m.get("content"), list) for part in m["content"])


def test_a_code_only_agent_is_told_to_stop_and_still_has_no_direct_tools_once_run_code_cannot_run(ssh_host, monkeypatch):
    make_project(ssh_host.uid, ssh_host.host_id, ssh_host.root)
    _, thread_id = new_thread(ssh_host.uid)
    ssh_host.fs.write(f"{ssh_host.root}/a.txt", "hello\n")
    session = {"coding": True, "bound_host_id": ssh_host.host_id, "bound_cwd": ssh_host.root, "run_id": "",
               "code_only": True}
    monkeypatch.setattr(code_mode, "_no_sandbox", True)
    code = {"id": "c1", "type": "function", "function": {"name": "run_code", "arguments": json.dumps(
        {"code": "await read_file('a.txt')", "description": "Read"})}}
    [ran] = _round(ssh_host, thread_id, code, session)
    assert ran.trace["kind"] == "unavailable"
    said = tool_jobs._tool_messages([ran])[1]["content"]
    assert "stop and tell the user" in said and "directly" not in said
    read = {"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "a.txt"})}}
    [job] = _round(ssh_host, thread_id, read, session)
    assert session["code_only"] is True
    assert job.trace["status"] == "error" and "call it inside run_code" in tool_jobs._tool_messages([job])[1]["content"]


def test_files_returned_under_a_key_each_come_back_whole_as_direct_reads_did():
    # Two source files of 40,000 characters: one step, as two direct reads were, not a slice a step.
    text, trace = run_code("({a: 'a line\\n'.repeat(5714), b: 'b line\\n'.repeat(5714)})", Runner())
    assert trace["status"] == "done" and " cut" not in text
    assert text.count("a line\n") == 5714 and text.count("b line") == 5714
    assert len(tool_jobs._code_clip(text)) == len(text)


def test_a_batch_joined_into_one_string_comes_back_whole_up_to_the_value_limit():
    # Joined notes exceed the per-key limit but fit the whole result.
    text, trace = run_code("['a', 'b', 'c'].map((k) => `${k} note\\n`.repeat(3000)).join('\\n')", Runner())
    assert trace["status"] == "done" and " cut" not in text
    assert all(text.count(f"{k} note\n") == 3000 for k in "abc")


def test_only_a_top_level_string_gets_the_full_value_limit():
    full, _ = run_code(f"'x'.repeat({code_mode.VALUE_CHARS})", Runner())
    assert value_of(full) == "x" * code_mode.VALUE_CHARS
    over, _ = run_code(f"'x'.repeat({code_mode.VALUE_CHARS + 1})", Runner())
    assert f"of {code_mode.VALUE_CHARS + 1} cut:" in over


def test_arrays_and_json_only_objects_keep_the_smaller_limit():
    for code in ("['x'.repeat(63002)]", "({notes: 'x'.repeat(63002)})"):
        text, trace = run_code(code, Runner())
        assert trace["status"] == "done"
        assert "cut: filter or slice" in text
        assert len(value_of(text)) <= code_mode.PART_CHARS


def test_a_cut_marker_names_the_slice_that_gets_exactly_what_is_missing():
    whole = "".join(f"row {i}\n" for i in range(20000))
    text, _ = run_code("Array.from({length: 20000}, (_, i) => `row ${i}\\n`).join('')", Runner())
    start, end, total, a, b = map(int, re.search(
        r"\[… characters (\d+)-(\d+) of (\d+) cut: a variable holding this text has them as \.slice\((\d+), (\d+)\)", text).groups())
    assert (start, end, total) == (a, b, len(whole)) and len(whole) > code_mode.VALUE_CHARS
    head, _, rest = text.partition("\n[… characters ")
    tail = rest.partition(" …]\n")[2].split("\n[Fuse:")[0]
    assert head + whole[start:end] + tail == whole


def test_parts_that_pass_the_whole_value_share_it_and_json_parts_get_no_slice_hint():
    text, _ = run_code("({a: 'a\\n'.repeat(24000), b: 'b\\n'.repeat(24000), c: 'c\\n'.repeat(24000), "
                       "d: 'd\\n'.repeat(24000), rows: Array.from({length: 20000}, (_, i) => i)})", Runner())
    assert len(text) <= tool_jobs.CODE_RESULT_CHARS and all(f"cut from {k}:" in text for k in "abcd")
    assert "cut from rows: filter or slice the data in its variable" in text


def _code_step(n, calls=0, **trace):
    head = ToolJob(0, f"c{n}", "run_code", "{}", f"ts_{n}_0", done=True, trace={"status": "done", **trace})
    kids = [ToolJob(0, f"c{n}", "read_file", "{}", f"ts_{n}_0_c{i}", parent=f"ts_{n}_0", done=True, trace={"status": "done"})
            for i in range(calls)]
    return [head, *kids]


def test_the_page_tip_follows_run_code_steps_in_a_row_that_made_no_call():
    state, tip = tool_jobs.page_tip(_code_step(0, calls=2))
    assert not tip
    state, tip = tool_jobs.page_tip(_code_step(1), state)
    assert not tip
    state, tip = tool_jobs.page_tip(_code_step(2), state)
    assert "Your last 2 run_code calls made no tool calls" in tip and "50,000 characters a key, 150,000 in all" in tip
    # A run that makes a call ends the row; a failed run or one started in the background is no such step.
    state, tip = tool_jobs.page_tip(_code_step(3, calls=1), state)
    assert state[0] == 0 and not tip
    for n, extra in ((4, {"status": "error"}), (5, {"background": True})):
        state, tip = tool_jobs.page_tip(_code_step(n, **extra), state)
        assert state[0] == 0 and not tip
    given = 0
    for n in range(6, 20):
        state, tip = tool_jobs.page_tip(_code_step(n), state)
        given += bool(tip)
    assert given == tool_jobs.PAGE_TIPS - 1
