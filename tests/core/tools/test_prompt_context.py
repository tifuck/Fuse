"""Prompt prefixes and the model-facing results of tools that maintain chat context."""
import json

from app import agent_catalog, chat_prompts, chat_tools, chats, memory, permissions
from tests.core.helpers import quick_user
from tests.core.tools._support import CardUser, new_thread
from tests.core.tools.test_tool_loading import run_tool


def test_chats_with_different_notes_share_the_project_and_memory_prefix():
    def prompt(note):
        return chat_prompts.build_system_prompt(
            instructions="", profile="", tools=[], coding=True, project_session=True,
            project_agents="Project convention", memory="full", memory_index="Saved preference",
            thread_context=note, temp_dir="c-" + note)

    first, second = prompt("alpha"), prompt("beta")
    prefix, _, tail = first.partition("This-chat notes")
    assert "Project convention" in prefix and "Saved preference" in prefix
    assert second.startswith(prefix) and "alpha" in tail and "alpha" not in second


def test_memory_after_a_project_binding_uses_the_project_in_the_same_turn(ssh_host):
    uid = ssh_host.uid
    thread, tid = new_thread(uid)
    gate = permissions.Gate(user_id=uid, thread_id=tid, run_id="", requester=None, unattended=False,
                            notify=CardUser(uid, tid), cancel=None)
    session = {"memory": "full", "project_id": None}
    _, rec = run_tool("write_file", {"path": "src/new.py", "content": "x"}, uid=uid, thread_id=tid,
                      gate=gate, bound_host_id=ssh_host.host_id, bound_cwd=ssh_host.root, session=session)
    assert rec["status"] == "done", rec
    pid = chats.get_thread(uid, thread["id"])["project_id"]
    assert pid is not None
    _, rec = run_tool("remember", {"name": "project-goal", "type": "project", "description": "Goal", "body": "Details"},
                      uid=uid, thread_id=tid, session=session)
    assert rec["status"] == "done"
    assert "project-goal" in memory.index(uid, pid) and "project-goal" not in memory.index(uid)


def test_credential_shaped_memory_names_never_enter_the_prompt_index(fresh_db):
    uid = quick_user()
    args = {"name": "sk-" + "a" * 30, "type": "user", "description": "Label", "body": "Details"}
    text, rec = run_tool("remember", args, uid=uid, session={"memory": "full"})
    assert rec["status"] == "error" and args["name"] not in text
    assert args["name"] not in memory.index(uid)


def test_search_schema_describes_the_batch_that_will_run():
    search = chat_tools.openai_tools(["web_search"])[0]["function"]
    spec = search["parameters"]["properties"]["queries"]
    batch = [f"query {i}" for i in range(spec["maxItems"] + 1)]
    assert chat_tools.merge_queries({"queries": batch}) == batch[:-1]


def test_pack_lookup_does_not_repeat_preloaded_schemas_but_names_still_return_parameters():
    loaded = []
    text, _ = run_tool("search_tools", {"query": "workspace"}, uid=1, loaded=loaded)
    assert json.loads(text)["tools"] and loaded == list(agent_catalog.WORKSPACE_NAMES)
    text, rec = run_tool("search_tools", {"query": "workspace"}, uid=1, loaded=loaded)
    result = json.loads(text)
    assert rec["status"] == "done" and result["already_loaded"] == loaded and not result.get("tools")
    text, _ = run_tool("search_tools", {"names": ["read_file"]}, uid=1, loaded=loaded)
    assert "path" in json.loads(text)["tools"][0]["parameters"]["properties"]


def test_todo_acknowledgement_keeps_the_full_plan_only_on_the_trace():
    items = [{"content": f"Task {i} " + "x" * 150} for i in range(41)]
    text, trace = run_tool("todo_write", {"todos": items}, uid=1)
    assert "Task" not in text and "first 40" in text
    assert [t["content"] for t in trace["todos"]] == [t["content"] for t in items[:40]]
