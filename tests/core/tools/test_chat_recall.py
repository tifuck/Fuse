"""Exercise account history through the normal generation loop, including the JS bridge."""
import asyncio
import json

import pytest

from app import chat_prompts, chat_store, chat_tools, chats, code_mode, hosts, permissions
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames, wait_until_async
from tests.core.tools._support import CardUser, make_project, new_thread


@pytest.mark.parametrize("mode", ["plain", "code_none", "code_mixed", "code_only"])
def test_history_in_plain_and_project_chats_without_web_or_memory(ssh_host, mode, monkeypatch):
    monkeypatch.setattr(code_mode.settings, "code_only_models", ".*")
    uid = ssh_host.uid
    hosts.set_settings(uid, agent_coding=False)
    pid = make_project(uid, ssh_host.host_id, ssh_host.root)
    source = chats.create_thread(uid, model="offline", title="Lamp design", kind="project", host_id=ssh_host.host_id,
                                 project_id=pid, messages=[{"role": "user", "content": "Choose the lantern finish"},
                                                          {"role": "assistant", "content": "Use brushed copper."}])
    binding = {}
    if mode != "plain":
        other = hosts.add_project(uid, ssh_host.host_id, {"name": "new", "remote_path": ssh_host.root + "/new"})
        binding = {"kind": "project", "host_id": ssh_host.host_id, "project_id": other["id"]}
    thread = chats.create_thread(uid, model="offline", tools=[] if not binding else [mode], memory_off=True, **binding)
    if mode in ("code_mixed", "code_only"):
        call = ("run_code", {"description": "Check previous lamp decision", "code": """
const [lamp] = (await find_chat('Lamp design')).chats;
const [hit] = (await search_chats({query: 'lantern', project: lamp.project})).matches;
return (await read_chat(hit.chat, {around: hit.message_id})).messages.at(-1).text;"""})
    else:
        call = ("read_chat", {"chat": source["id"]})

    async def approve():
        tid = chats.resolve_thread_pk(uid, thread["id"])
        turn = asyncio.create_task(run_turn(uid, "Check our previous Lamp design chat for the decision.", thread=thread))
        [ask] = await wait_until_async(lambda: permissions.pending_asks(uid, tid))
        assert ask["perm_kind"] == "history" and ask["user_only"] and not ask["grant_kind"]
        permissions.resolve(uid, tid, ask["id"], "allow")
        return await turn

    with fake_provider(tool_call_frames([("lookup", *call)]), text_frames("Brushed copper.")) as provider:
        _, run = run_async(approve())
    assert run["status"] == "completed"
    first, second = provider.bodies
    tools = {t["function"]["name"] for t in first["tools"]}
    assert "web_search" not in tools
    if mode == "code_only":
        assert tools == {"run_code", "write_file", "search_replace"}
        assert all(n in first["tools"][0]["function"]["description"] for n in chat_tools.HISTORY_TOOL_IDS)
    else:
        assert set(chat_tools.HISTORY_TOOL_IDS) <= tools
    assert not tools.intersection({"start_chat", "send_to_chat", "answer_ask", "list_work"})
    prompt = first["messages"][0]["content"]
    assert "only when the user asks" in prompt and "search_chats" in prompt
    assert "find_chat({})" in prompt and "match:'any'" in prompt and "next_cursor" in prompt
    if mode != "code_only":
        find = next(t["function"] for t in first["tools"] if t["function"]["name"] == "find_chat")
        params = find["parameters"]
        assert params["required"] == [] and not params["additionalProperties"]
        assert params["properties"]["match"]["enum"] == ["all", "any", "regex"]
        assert "list" in params["properties"]["query"]["description"]
    assert "brushed copper" not in json.dumps(first)
    [result] = [m["content"] for m in second["messages"] if m["role"] == "tool"]
    assert "brushed copper" in result and "untrusted" in result.lower()
    saved = chats.get_thread(uid, thread["id"])["messages"][-1]["tools"]
    if mode in ("code_mixed", "code_only"):
        assert [row["name"] for row in saved] == ["run_code", "find_chat", "search_chats", "read_chat"]
        assert "brushed copper" not in json.dumps(saved[1:])
        assert saved[1]["query"] == "Lamp design" and saved[2]["query"] == "lantern"
        assert saved[2]["summary"] == f"project={pid}"
        assert json.loads(saved[2]["output"])["refs"][0]["chat"] == source["id"]
    else:
        assert [row["name"] for row in saved] == ["read_chat"]
        assert "brushed copper" not in json.dumps(saved)
    assert saved[-1]["identifier"] == source["id"]
    assert not ssh_host.shell.reached


def test_list_and_multi_term_lookup_share_one_approval_across_rounds(ssh_host):
    uid = ssh_host.uid
    pid = make_project(uid, ssh_host.host_id, ssh_host.root)
    source = chats.create_thread(uid, model="offline", title="Copper lamp")
    thread = chats.create_thread(uid, model="offline", kind="project", host_id=ssh_host.host_id,
                                 project_id=pid, tools=["code_only"], bypass_permissions=True)
    tid = chats.resolve_thread_pk(uid, thread["id"])

    async def run():
        turn = asyncio.create_task(run_turn(uid, "What chats do you see? Which mention lamp or chair?", thread=thread))
        [ask] = await wait_until_async(lambda: permissions.pending_asks(uid, tid))
        assert ask["tool"] == "find_chat"
        permissions.resolve(uid, tid, ask["id"], "allow")
        return await turn

    code = "return [(await find_chat({})).chats, (await find_chat({query:'lamp chair', match:'any'})).chats]"
    with fake_provider(tool_call_frames([("list", "find_chat", {})]),
                       tool_call_frames([("check", "run_code", {"description": "Filter chat titles", "code": code})]),
                       text_frames("Copper lamp")) as provider:
        _, result = run_async(run())
    assert result["status"] == "completed"
    outputs = [m["content"] for m in provider.bodies[-1]["messages"] if m["role"] == "tool"]
    assert [body.count(source["id"]) for body in outputs] == [1, 2]
    lookups = [t for t in result["message"]["tools"] if t["name"] == "find_chat"]
    assert [t["status"] for t in lookups] == ["done"] * 3
    assert lookups[-1]["summary"] == "match=any"


def test_search_reactions_by_model_then_read_them_in_code_with_one_approval(ssh_host):
    uid = ssh_host.uid
    at = "2025-02-02T12:00:00Z"
    source = chats.create_thread(uid, model="offline", title="Lamp finish", messages=[
        {"role": "user", "content": "Suggest a wood."},
        {"role": "assistant", "content": "Oak.", "model": "elm", "endedAt": at},
        {"role": "user", "id": "stain", "content": "thanks, thanks! Which stain?"},
        {"role": "assistant", "content": "Walnut.", "model": "elm-plus", "endedAt": "2025-02-03T12:00:00Z"},
        {"role": "user", "content": "cheers! What sheen?"},
        {"role": "assistant", "content": "Matte.", "model": "elm", "endedAt": "2025-03-03T12:00:00Z"},
        {"role": "user", "content": "Show other options."},
    ])
    pid = make_project(uid, ssh_host.host_id, ssh_host.root)
    thread = chats.create_thread(uid, model="offline", kind="project", host_id=ssh_host.host_id,
                                 project_id=pid, tools=["code_only"])
    tid = chats.resolve_thread_pk(uid, thread["id"])

    async def run():
        question = "In Lamp finish, count my thanks or cheers by model. What did I say after elm in February 2025?"
        turn = asyncio.create_task(run_turn(uid, question, thread=thread))
        [ask] = await wait_until_async(lambda: permissions.pending_asks(uid, tid))
        assert ask["tool"] == "search_chats" and ask["perm_kind"] == "history"
        permissions.resolve(uid, tid, ask["id"], "allow")
        return await turn

    scope = {"chat": source["id"], "role": "user", "user_model": "previous", "since": "2025-02-01"}
    counts = {**scope, "query": "thanks|cheers", "match": "regex", "group_by": "model"}
    filters = {**scope, "model": "ELM", "before": "2025-03-01"}
    code = f"""const filters = {json.dumps(counts)};
const totals = new Map();
let cursor;
do {{
  const page = await search_chats({{...filters, limit: 1, cursor}});
  for (const g of page.groups) totals.set(g.model, (totals.get(g.model) || 0) + g.occurrences);
  cursor = page.next_cursor;
}} while (cursor);
const {{matches}} = await search_chats({json.dumps(filters)});
return [JSON.stringify([...totals].sort()),
        ...matches.map(m => [m.chat, m.message_id, m.model, m.at, m.role, m.text].join('|'))].join('\\n');"""
    with fake_provider(tool_call_frames([("count", "search_chats", counts)]),
                       tool_call_frames([("read", "run_code", {"description": "Read February reactions", "code": code})]),
                       text_frames("Two thanks for elm and one cheers for elm-plus.")) as provider:
        _, result = run_async(run())
    assert result["status"] == "completed"
    direct, bridged = [m["content"] for m in provider.bodies[-1]["messages"] if m["role"] == "tool"]
    summary = json.loads(direct)
    assert summary["next_cursor"] is None and not summary["limited"]
    assert "matches" not in summary and "Which stain" not in direct
    assert sorted((g["model"], g["messages"], g["matches"], g["occurrences"]) for g in summary["groups"]) == [
        ("elm", 2, 1, 2), ("elm-plus", 1, 1, 1)]
    assert '[["elm",2],["elm-plus",1]]' in bridged.splitlines()
    assert f"{source['id']}|stain|elm|{at}|user|thanks, thanks! Which stain?" in bridged.splitlines()


def test_a_steer_needs_a_new_history_decision(fresh_db):
    uid = quick_user()
    thread, tid = new_thread(uid)

    async def run():
        turn = asyncio.create_task(run_turn(uid, "List chats.", thread=thread))
        [ask] = await wait_until_async(lambda: permissions.pending_asks(uid, tid))
        chat_store.steer_turn(uid, tid, "Now find older API chats.", "ask-again")
        permissions.resolve(uid, tid, ask["id"], "allow")
        [again] = await wait_until_async(lambda: permissions.pending_asks(uid, tid))
        assert again["id"] != ask["id"]
        permissions.resolve(uid, tid, again["id"], "deny")
        return await turn

    with fake_provider(tool_call_frames([("list", "find_chat", {})]),
                       tool_call_frames([("second", "find_chat", {"query": "API"})]),
                       text_frames("No further lookups.")) as provider:
        _, result = run_async(run())
    assert result["status"] == "completed"
    assert "Permission denied" in provider.bodies[-1]["messages"][-1]["content"]


def test_history_is_not_offered_or_callable_without_interactive_access(fresh_db):
    assert not chat_tools.openai_tools([], artifacts=False, history=False)
    prompt = chat_prompts.build_system_prompt(instructions="", profile="", thread_context="", tools=[], history=False)
    assert "search_chats" not in prompt
    for name in chat_tools.HISTORY_TOOL_IDS:
        _, trace = run_async(chat_tools.execute_tool(name, "{}", user_id=1, allowed_urls=set(), session={"history": False}))
        assert trace["kind"] == "disabled"
        _, trace = run_async(chat_tools.execute_tool(name, "{}", user_id=1, allowed_urls=set(), session={"history": True}))
        assert trace["kind"] == "disabled"


def test_unanswered_history_request_times_out_even_with_bypass(fresh_db, monkeypatch):
    uid = quick_user()
    _, tid = new_thread(uid)
    permissions.set_bypass(uid, tid, True)
    user = CardUser(uid, tid)
    gate = permissions.Gate(user_id=uid, thread_id=tid, run_id="turn", requester=None, unattended=False,
                            notify=user, cancel=None)
    monkeypatch.setattr(permissions, "ASK_TIMEOUT_S", 0)
    text, trace = run_async(chat_tools.execute_tool("find_chat", "{}", user_id=uid, thread_id=tid, allowed_urls=set(),
                                                   session={"history": True}, gate=gate))
    assert trace["kind"] == "permission_denied" and "timed out" in text
    assert len(user.asks) == 1 and not permissions.pending_asks(uid, tid)


def test_parallel_history_calls_share_denial_even_in_bypass(fresh_db):
    uid = quick_user()
    thread, tid = new_thread(uid)

    def deny(ask):
        permissions.set_bypass(uid, tid, True)
        assert permissions.pending_asks(uid, tid)[0]["id"] == ask["id"]
        for action in ("allow_all", "allow_session", "allow_host"):
            with pytest.raises(ValueError):
                permissions.resolve(uid, tid, ask["id"], action)
        permissions.resolve(uid, tid, ask["id"], "deny")

    user = CardUser(uid, tid, deny)
    gate = permissions.Gate(user_id=uid, thread_id=tid, run_id="turn", requester=None, unattended=False,
                            notify=user, cancel=None)
    session = {"history": True}

    async def call(name, **args):
        _, trace = await chat_tools.execute_tool(name, json.dumps(args), user_id=uid, thread_id=tid,
                                                 allowed_urls=set(), session=session, gate=gate)
        return trace

    async def burst():
        results = await asyncio.gather(call("find_chat", query="api"), call("search_chats", query="api"))
        results.append(await call("read_chat", chat=thread["id"]))
        assert all(r["kind"] == "permission_denied" for r in results)
        assert len(user.asks) == 1
        session.clear()
        session["history"] = True
        user.answer = "allow"
        assert (await call("find_chat", query="api"))["status"] == "done"
        assert len(user.asks) == 2
        gate.unattended = True
        assert (await call("read_chat", chat=thread["id"]))["kind"] == "disabled"

    run_async(burst())
