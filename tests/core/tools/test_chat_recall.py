"""Exercise account history through the normal generation loop, including the JS bridge."""
import json

import pytest

from app import chat_prompts, chat_tools, chats, hosts
from tests.core.helpers import fake_provider, run_async, run_turn, text_frames, tool_call_frames
from tests.core.tools._support import make_project


@pytest.mark.parametrize("mode", ["plain", "code_none", "code_mixed", "code_only"])
def test_history_in_plain_and_project_chats_without_web_or_memory(ssh_host, mode):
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
    with fake_provider(tool_call_frames([("lookup", *call)]), text_frames("Brushed copper.")) as provider:
        _, run = run_async(run_turn(uid, "Check our previous Lamp design chat for the decision.", thread=thread))
    assert run["status"] == "completed"
    first, second = provider.bodies
    tools = {t["function"]["name"] for t in first["tools"]}
    assert set(chat_tools.HISTORY_TOOL_IDS) <= tools and "web_search" not in tools
    assert not tools.intersection({"start_chat", "send_to_chat", "answer_ask", "list_work"})
    prompt = first["messages"][0]["content"]
    assert "only when the user asks" in prompt and "search_chats" in prompt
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


def test_history_is_not_offered_or_callable_without_interactive_access(fresh_db):
    assert not chat_tools.openai_tools([], artifacts=False, history=False)
    prompt = chat_prompts.build_system_prompt(instructions="", profile="", thread_context="", tools=[], history=False)
    assert "search_chats" not in prompt
    for name in chat_tools.HISTORY_TOOL_IDS:
        _, trace = run_async(chat_tools.execute_tool(name, "{}", user_id=1, allowed_urls=set(), session={"history": False}))
        assert trace["kind"] == "disabled"
