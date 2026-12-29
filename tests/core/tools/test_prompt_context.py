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


def test_fresh_turn_refreshes_changed_project_rules_but_keeps_the_prefix_when_unchanged(ssh_host):
    from unittest.mock import AsyncMock, patch

    from app import hosts
    from tests.core.helpers import fake_provider, run_async, run_turn, text_frames

    uid = ssh_host.uid
    project = hosts.add_project(uid, ssh_host.host_id, {"name": "example", "remote_path": ssh_host.root})
    thread = chats.create_thread(uid, model="offline", kind="project", host_id=ssh_host.host_id,
                                 project_id=project["id"])
    rules = [("", ""), ("AGENTS.md", "rule-v1"), ("AGENTS.md", "rule-v1"), ("AGENTS.md", "rule-v2")]
    with patch("app.workspace.load_project_agents", new=AsyncMock(side_effect=rules)), \
            fake_provider(*(text_frames("ok") for _ in rules)) as provider:
        for i in range(len(rules)):
            _, run = run_async(run_turn(uid, f"task {i}", thread=thread))
            assert run["status"] == "completed"
            thread = chats.get_thread(uid, thread["id"])
    prompts = [request["messages"][0]["content"] for request in provider.bodies]
    assert "rule-v1" not in prompts[0] and "rule-v1" in prompts[1]
    assert prompts[1] == prompts[2]
    assert "rule-v2" in prompts[3] and "rule-v1" not in prompts[3]


def test_memory_after_a_project_binding_uses_the_project_in_the_same_turn(ssh_host):
    uid = ssh_host.uid
    chats.set_user_context(uid, memory_mode="confirm")
    thread, tid = new_thread(uid)
    gate = permissions.Gate(user_id=uid, thread_id=tid, run_id="r1", requester={"role": "main"}, unattended=False,
                            notify=CardUser(uid, tid, "allow"), cancel=None)
    session = {"memory": "confirm", "project_id": None}
    _, rec = run_tool("write_file", {"path": "src/new.py", "content": "x"}, uid=uid, thread_id=tid,
                      gate=gate, bound_host_id=ssh_host.host_id, bound_cwd=ssh_host.root, session=session)
    assert rec["status"] == "done", rec
    pid = chats.get_thread(uid, thread["id"])["project_id"]
    assert pid is not None
    _, rec = run_tool("remember", {"name": "project-goal", "type": "project", "scope": "project", "description": "Goal", "body": "Details"},
                      uid=uid, thread_id=tid, gate=gate, session=session)
    assert rec["status"] == "done", rec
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


def test_discovery_index_fits_and_keeps_all_tool_names():
    for author in (False, True):
        raw = agent_catalog.pack_search_result([], added=[], index_only=True, author=author)
        assert json.loads(raw).get("index") == agent_catalog.index()


def test_recall_keeps_all_requested_bodies_in_the_model_result(fresh_db):
    from app.chat_generation.tool_jobs import _tool_result_clip

    uid = quick_user()
    chats.set_user_context(uid, memory_mode="read")
    names = [f"entry-{i}" for i in range(memory.RECALL_MAX)]
    for name in names:
        memory.save(uid, name=name, type="user", description="Style", body="x" * memory.BODY_MAX)
    text, trace = run_tool("recall", {"names": names}, uid=uid, session={"memory": "read"})
    assert trace["status"] == "done" and len(text) > 40_000
    assert _tool_result_clip("recall", text) == text


def test_todo_acknowledgement_keeps_the_full_plan_only_on_the_trace():
    items = [{"content": f"Task {i} " + "x" * 150} for i in range(41)]
    text, trace = run_tool("todo_write", {"todos": items}, uid=1)
    assert "Task" not in text and "first 40" in text
    assert [t["content"] for t in trace["todos"]] == [t["content"] for t in items[:40]]
