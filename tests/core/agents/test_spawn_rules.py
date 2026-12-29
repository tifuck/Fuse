"""Who may spawn what: depth, admission caps, agent types, model and folder.

Admission (chat_store.start_child_run) is checked on the database; the tool
surface (agents.spawn) with the worker start stubbed; and what a child may
actually call through real runs (the provider faked per run).
"""
import json
from unittest.mock import AsyncMock, patch

import pytest

from app import agents, chat_children, chat_runs, chat_store, chats, db
from app.chat_generation.tool_jobs import ToolJob, _running_event
from app.chat_store import SpawnCapError
from tests.core.agents._support import (
    agent_host, agent_of, bind_parent, child, coding_user, parent_and_thread, routed_provider, tool_names, tool_result,
)
from tests.core.helpers import quick_user, run_async, run_turn, text_frames, tool_call_frames


def _spawn(uid, thread, parent, **args):
    args.setdefault("prompt", "inspect")
    args.setdefault("description", "Inspect")
    with patch.object(chat_runs, "start", new=AsyncMock(return_value=None)):
        return run_async(agents.spawn(user={"id": uid}, request=None, parent_run_id=parent["id"],
                                      thread_id=thread["id"], arguments=json.dumps(args)))


def _child_count(uid, thread_pk):
    return db.fetchone("SELECT COUNT(*) AS c FROM chat_runs WHERE user_id=? AND thread_id=? AND parent_run_id IS NOT NULL",
                       (uid, thread_pk))["c"]


# -- depth ------------------------------------------------------------------

def test_with_nested_spawn_off_only_the_main_agent_spawns(fresh_db):
    uid = coding_user()
    thread, root = parent_and_thread(uid)
    first = child(uid, thread, root)
    assert first["agent_depth"] == 1
    with pytest.raises(SpawnCapError, match="max depth|nested spawn is off"):
        child(uid, thread, first, prompt="grand")


def test_nested_spawn_stops_at_depth_three(fresh_db):
    uid = coding_user(nested=True)
    thread, parent = parent_and_thread(uid)
    for depth in (1, 2, 3):
        parent = child(uid, thread, parent, allow_nested_spawn=True, description=f"d{depth}")
        assert parent["agent_depth"] == depth
    with pytest.raises(SpawnCapError, match="max depth"):
        child(uid, thread, parent, allow_nested_spawn=True)


def test_a_finished_or_stopping_parent_cannot_spawn(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    chat_store.request_cancel(uid, parent["id"])
    with pytest.raises(SpawnCapError, match="not active"):
        child(uid, thread, parent)
    chat_store.finish_run(parent["id"], {"content": "ok"}, "cancelled")
    with pytest.raises(SpawnCapError, match="not active"):
        child(uid, thread, parent)
    assert _child_count(uid, parent["thread_id"]) == 0


# -- admission caps --------------------------------------------------------

def test_live_tree_cap_counts_only_running_children(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    with patch.object(chat_children, "LIVE_TREE_CHILDREN", 2):
        first = child(uid, thread, parent, prompt="a")
        child(uid, thread, parent, prompt="b")
        with pytest.raises(SpawnCapError, match="live children"):
            child(uid, thread, parent, prompt="c")
        chat_store.finish_run(first["id"], {"content": "x"}, "failed")
        # Finished history never blocks a new spawn.
        assert child(uid, thread, parent, prompt="c")["status"] == "queued"


def test_per_agent_spawn_cap_is_not_spent_by_resumes(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    with patch.object(chat_children, "PER_AGENT_PARENT", 2):
        made = [child(uid, thread, parent, prompt=f"c{i}") for i in range(2)]
        for row in made:
            chat_store.finish_run(row["id"], {"content": "done"}, "completed")
        with pytest.raises(SpawnCapError, match="already spawned 2"):
            child(uid, thread, parent, prompt="overflow")
        resumed = child(uid, thread, parent, prompt="continue", resume_from_id=made[0]["id"])
    assert resumed["id"] == made[0]["id"] and resumed["status"] == "queued"


def test_user_and_process_live_caps(fresh_db):
    uid = coding_user()
    other = coding_user("other@core.test")
    thread, parent = parent_and_thread(uid)
    other_thread, other_parent = parent_and_thread(other)
    # Live runs count roots too: each user has one queued root here.
    with patch.object(chat_children, "LIVE_USER_RUNS", 2):
        child(uid, thread, parent)
        with pytest.raises(SpawnCapError, match="live agents for this user"):
            child(uid, thread, parent, prompt="again")
        assert child(other, other_thread, other_parent)["status"] == "queued"
    with patch.object(chat_children, "LIVE_PROCESS_RUNS", 4):
        with pytest.raises(SpawnCapError, match="capacity"):
            child(other, other_thread, other_parent, prompt="third")


def test_a_failed_worker_start_fails_the_child_and_refunds_the_spawn(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    with patch.object(chat_runs, "start", new=AsyncMock(side_effect=RuntimeError("worker boom"))):
        text, trace = run_async(agents.spawn(user={"id": uid}, request=None, parent_run_id=parent["id"],
                                             thread_id=thread["id"], arguments='{"prompt":"p","description":"d"}'))
    # The internal error stays in the log; the model and transcript get a generic one.
    assert trace["status"] == "error" and text == "Subagent could not start"
    assert chat_store.get_run(uid, trace["child_id"])["status"] == "failed"
    assert int(chat_store.get_run(uid, parent["id"])["request"]["agent"].get("spawns_used") or 0) == 0


# -- tool surface ------------------------------------------------------------

def test_a_new_spawn_needs_a_description_and_a_prompt(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    text, trace = _spawn(uid, thread, parent, description="")
    assert trace["status"] == "error" and "description is required" in text
    _, trace = _spawn(uid, thread, parent, prompt="  ")
    assert trace["status"] == "error"
    assert _child_count(uid, parent["thread_id"]) == 0


def test_spawn_rejects_retired_slots_and_mistyped_arguments_before_start(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    for key, value in (("scratch", "brief"), ("prompt", {}), ("subagent_type", "explorer"),
                       ("task_id", 123), ("task_id", " "), ("background", "false")):
        text, trace = _spawn(uid, thread, parent, **{key: value})
        assert trace["kind"] == "invalid_args" and key in text
    assert _child_count(uid, parent["thread_id"]) == 0


def test_prompt_limit_is_lossless_for_start_live_followup_and_resume(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    prompt = "é" * chats.CONTENT_MAX
    finished = _finished_with_transcript(uid, thread, parent)
    live = child(uid, thread, parent)
    for args in ({}, {"task_id": live["id"]}, {"task_id": finished["id"]}):
        text, trace = _spawn(uid, thread, parent, prompt=prompt + "!", background=True, **args)
        assert trace["kind"] == "invalid_args" and "100,001" in text and "100,000" in text and "path" in text
    assert _child_count(uid, parent["thread_id"]) == 2
    assert not agent_of(uid, live["id"]).get("pending_followups")
    assert chat_store.get_run(uid, finished["id"])["status"] == "completed"
    for args in ({}, {"task_id": live["id"]}, {"task_id": finished["id"]}):
        _, trace = _spawn(uid, thread, parent, prompt=prompt, background=True, **args)
        assert trace["status"] == "running"
        row = chat_store.get_run(uid, trace["child_id"])["request"]
        if args.get("task_id") == live["id"]:
            assert [m["text"] for m in row["agent"]["pending_followups"]] == [prompt]
        else:
            assert row["messages"][-1]["content"] == prompt


def test_background_spawn_returns_running_at_once(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    started = []
    with patch.object(chat_runs, "start", new=AsyncMock(return_value=None)):
        text, trace = run_async(agents.spawn(user={"id": uid}, request=None, parent_run_id=parent["id"], thread_id=thread["id"],
                                             on_started=started.append,
                                             arguments=json.dumps({"prompt": "p", "description": "d", "background": True})))
    assert (trace["status"], trace["background"]) == ("running", True)
    assert started[0]["background"] is True and 'state="running"' in text
    assert chat_store.get_run(uid, trace["child_id"])["request"]["agent"]["background"] is True


def test_explore_and_plan_children_preload_only_read_tools(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    writes = {"write_file", "search_replace"}
    general = set(child(uid, thread, parent)["request"]["agent"]["loaded_tools"])
    explore = set(child(uid, thread, parent, subagent_type="explore")["request"]["agent"]["loaded_tools"])
    plan = set(child(uid, thread, parent, subagent_type="plan")["request"]["agent"]["loaded_tools"])
    assert writes <= general
    assert "read_file" in explore and not explore & writes and "monitor" not in explore
    assert "read_file" in plan and not plan & (writes | {"run_terminal_command", "monitor"})


def test_a_restricted_parent_only_spawns_its_own_type_with_nesting_off(fresh_db):
    uid = coding_user(nested=True)
    thread, root = parent_and_thread(uid)
    explorer = child(uid, thread, root, subagent_type="explore", allow_nested_spawn=True)
    text, trace = _spawn(uid, thread, explorer, subagent_type="general-purpose", background=True)
    # agents.spawn forces the child's type and turns nesting off; admission
    # then refuses a grandchild of a non-nesting depth-1 agent.
    assert trace["status"] == "error" and ("max depth" in text or "nested spawn is off" in text)
    assert _child_count(uid, root["thread_id"]) == 1


def test_explore_child_cannot_load_or_call_write_tools(fresh_db):
    uid = coding_user(nested=True)
    write = tool_call_frames([("w1", "write_file", {"path": "/tmp/x", "content": "pwned"})])
    load = tool_call_frames([("s1", "search_tools", {"query": "files"})])
    spawn = tool_call_frames([("c1", "spawn_subagent", {"prompt": "audit it", "description": "Audit",
                                                        "subagent_type": "explore"})])
    with patch("app.workspace.execute", new_callable=AsyncMock) as workspace, \
            routed_provider(go=[spawn, text_frames("done")],
                            **{"audit it": [load, write, text_frames("read-only report")]}) as provider:
        _, run = run_async(run_turn(uid, "go"))

    assert run["status"] == "completed"
    first, after_load, after_write = provider.bodies["audit it"]
    for body in provider.bodies["audit it"]:
        names = tool_names(body)
        assert not names & {"write_file", "search_replace", "monitor", "spawn_subagent"}, names
    assert "read_file" in tool_names(first)
    assert "read-only" in tool_result(after_load, "s1")
    assert "write_file" not in tool_names(after_load)
    refused = tool_result(after_write, "w1")
    assert "pwned" not in refused
    workspace.assert_not_called()


@pytest.mark.parametrize("kind, name", [
    ("explore", "write_file"), ("explore", "search_replace"),
    ("plan", "write_file"), ("plan", "search_replace"), ("plan", "run_terminal_command"), ("plan", "monitor"),
])
def test_a_restricted_child_is_refused_a_write_or_shell_tool_even_when_loaded(kind, name):
    import asyncio

    from app import chat_tools

    with patch("app.workspace.execute", new_callable=AsyncMock) as workspace:
        text, rec = asyncio.run(chat_tools.execute_tool(
            name, json.dumps({"path": "/tmp/x", "content": "hi", "command": "echo hi"}), user_id=1, allowed_urls=set(),
            coding=True, loaded=[name], session={"subagent_type": kind, "run_id": "r1"}))
    assert (rec["status"], rec["kind"]) == ("error", "denied") and kind in text
    workspace.assert_not_called()


def test_spawn_tools_are_offered_to_a_child_only_when_nesting_is_on(fresh_db):
    for nested in (False, True):
        uid = coding_user(f"n{nested}@core.test", nested=nested)
        spawn = tool_call_frames([("c1", "spawn_subagent", {"prompt": "sub task", "description": "Sub"})])
        with routed_provider(go=[spawn, text_frames("done")], **{"sub task": [text_frames("ok")]}) as provider:
            run_async(run_turn(uid, "go"))
        assert "spawn_subagent" in tool_names(provider.bodies["go"][0])
        assert ("spawn_subagent" in tool_names(provider.bodies["sub task"][0])) is nested


# -- model -----------------------------------------------------------------

CATALOG = [
    {"id": "grok-4.6", "name": "Grok 4.6", "type": "grok"},
    {"id": "openrouter/x-ai/grok-4.6", "name": "Grok 4.6", "type": "openrouter"},
    {"id": "glm-5.3", "name": "GLM 5.3", "type": "zai"},
    {"id": "nanogpt/glm-5.3", "name": "GLM 5.3", "type": "nanogpt"},
]


def test_child_model_is_the_parents_unless_a_catalog_model_is_named(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    with patch("app.opencode.model_options", new=AsyncMock(return_value=CATALOG)):
        _, cloned = _spawn(uid, thread, parent, background=True)
        _, exact = _spawn(uid, thread, parent, model="openrouter/x-ai/grok-4.6", background=True)
        _, family = _spawn(uid, thread, parent, model="glm", background=True)
        unknown_text, unknown = _spawn(uid, thread, parent, model="no-such-model", background=True)
        ambiguous_text, ambiguous = _spawn(uid, thread, parent, model="grok", background=True)

    model = lambda trace: chat_store.get_run(uid, trace["child_id"])["request"]["model"]
    assert model(cloned) == parent["request"]["model"]
    assert model(exact) == "openrouter/x-ai/grok-4.6"
    # A bare family prefers the plan provider over a relisting reseller.
    assert model(family) == "glm-5.3"
    assert unknown["kind"] == "unknown_model" and "Unknown model" in unknown_text
    assert ambiguous["status"] == "error" and "Ambiguous" in ambiguous_text
    assert _child_count(uid, parent["thread_id"]) == 3


def test_a_long_model_search_drops_whole_entries_and_stays_valid_json(fresh_db):
    catalog = [{"id": f"grok-{n:02d}-" + "x" * 200, "name": f"Grok {n} " + "y" * 200, "type": "grok"} for n in range(48)]
    with patch("app.opencode.model_options", new=AsyncMock(return_value=catalog)):
        text, _ = run_async(agents.search_models(user_id=1, arguments=json.dumps({"query": "grok"})))
    found = json.loads(text)
    assert len(text) <= agents._MODEL_RESULT_CHARS and "truncated" in found["note"]
    assert found["models"] and [m["id"] for m in found["models"]] == [m["id"] for m in catalog[:len(found["models"])]]


def test_resume_keeps_the_childs_model_and_a_live_follow_up_cannot_change_it(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    worker = child(uid, thread, parent, model="grok-4.6", background=True)
    text, trace = _spawn(uid, thread, parent, task_id=worker["id"], model="glm-5.3", prompt="more")
    assert trace["status"] == "error" and "Cannot change model" in text

    chat_store.save_turn_progress(worker["id"], [{"role": "user", "content": "inspect"}, {"role": "assistant", "content": "a"}])
    chat_store.finish_run(worker["id"], {"content": "done"}, "completed")
    _, trace = _spawn(uid, thread, parent, task_id=worker["id"], prompt="continue", background=True)
    assert trace["child_id"] == worker["id"]
    assert chat_store.get_run(uid, worker["id"])["request"]["model"] == "grok-4.6"


def test_a_child_on_the_parents_model_thinks_as_hard_as_the_parent(fresh_db):
    uid = coding_user()
    thread = chats.create_thread(uid, model="offline")
    parent = chat_store.start_turn(uid, thread["id"], "Hello", thread["revision"], None, reasoning_effort="xhigh")["run"]
    same = child(uid, thread, parent)
    other = child(uid, thread, parent, model="other-model")
    assert same["request"]["reasoning_effort"] == "xhigh"
    assert "reasoning_effort" not in other["request"]


# -- host and folder ---------------------------------------------------------

def test_child_cwd_is_reviewed_against_the_parents_folder(fresh_db):
    uid = coding_user()
    host, _ = agent_host(uid)
    thread, parent = parent_and_thread(uid)
    bind_parent(uid, parent, host["id"], "/srv/app")
    for cwd in ("/etc", "/", "../.."):
        _, trace = _spawn(uid, thread, parent, cwd=cwd, background=True)
        assert (trace["status"], trace.get("kind")) == ("error", "permission_denied"), cwd
    _, trace = _spawn(uid, thread, parent, cwd="lib", background=True)
    assert chat_store.get_run(uid, trace["child_id"])["request"]["agent"]["bound_cwd"] == "/srv/app/lib"
    _, inherited = _spawn(uid, thread, parent, background=True)
    agent = chat_store.get_run(uid, inherited["child_id"])["request"]["agent"]
    assert (agent["bound_host_id"], agent["bound_cwd"]) == (host["id"], "/srv/app")


def test_a_child_on_another_host_does_not_inherit_the_parents_folder(fresh_db):
    uid = coding_user()
    home, _ = agent_host(uid, "home")
    other, _ = agent_host(uid, "other")
    thread, parent = parent_and_thread(uid)
    bind_parent(uid, parent, home["id"], "/srv/app")
    _, trace = _spawn(uid, thread, parent, host=other["alias"], background=True)
    agent = chat_store.get_run(uid, trace["child_id"])["request"]["agent"]
    assert (agent["bound_host_id"], agent["bound_cwd"]) == (other["id"], "")
    text, trace = _spawn(uid, thread, parent, host="localhost", background=True)
    assert trace["status"] == "error"
    _, trace = _spawn(uid, thread, parent, host="nope", background=True)
    assert trace["status"] == "error"


def test_a_resumed_child_keeps_its_own_host_and_folder_unless_given_new_ones(fresh_db):
    uid = coding_user()
    home, _ = agent_host(uid, "home")
    other, _ = agent_host(uid, "other")
    thread, parent = parent_and_thread(uid)
    bind_parent(uid, parent, home["id"], "/srv/app")

    def finished(trace):
        chat_store.save_turn_progress(trace["child_id"], [{"role": "user", "content": "inspect"}, {"role": "assistant", "content": "a"}])
        chat_store.finish_run(trace["child_id"], {"content": "done"}, "completed")
        return trace["child_id"]

    def resume(worker, **args):
        _, trace = _spawn(uid, thread, parent, task_id=worker, prompt="continue", background=True, **args)
        assert trace["child_id"] == worker
        agent = agent_of(uid, worker)
        return agent["bound_host_id"], agent["bound_cwd"]

    worker = finished(_spawn(uid, thread, parent, cwd="wt", background=True)[1])
    assert resume(worker) == (home["id"], "/srv/app/wt")
    finished({"child_id": worker})
    assert resume(worker, cwd="lib") == (home["id"], "/srv/app/lib")
    remote = finished(_spawn(uid, thread, parent, host=other["alias"], background=True)[1])
    assert resume(remote) == (other["id"], "")


def test_one_users_spawn_cannot_target_another_users_run_or_host(fresh_db):
    uid = coding_user()
    intruder = quick_user("intruder@core.test")
    thread, parent = parent_and_thread(uid)
    intruder_host, _ = agent_host(intruder, "theirs")
    text, trace = _spawn(intruder, thread, parent)
    assert trace["status"] == "error"
    _, trace = _spawn(uid, thread, parent, host=intruder_host["alias"], background=True)
    assert trace["status"] == "error"
    assert _child_count(uid, parent["thread_id"]) == 0


def test_a_child_keeps_the_chats_code_mode(fresh_db):
    # A chat set to tools only runs its subagents that way too: they take the parent's tools.
    uid = coding_user()
    thread = chats.create_thread(uid, model="offline", tools=["code_none"])
    parent = chat_store.start_turn(uid, thread["id"], "Hello", thread["revision"], None)["run"]
    kid = child(uid, thread, parent)
    assert "code_none" in chat_store.get_run(uid, kid["id"])["request"]["tools"]


# -- arguments, task_id and duplicate spawns -----------------------------------

def _finished_with_transcript(uid, thread, parent, status="completed", **kw):
    row = child(uid, thread, parent, **kw)
    chat_store.save_turn_progress(row["id"], [{"role": "user", "content": "inspect"}, {"role": "assistant", "content": "a"}])
    chat_store.finish_run(row["id"], {"content": "done"}, status)
    return row


def test_unknown_spawn_arguments_are_refused_but_legacy_resume_from_still_resumes(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    text, trace = _spawn(uid, thread, parent, name="Inspect", resume=True)
    assert trace["kind"] == "invalid_args" and text.startswith("unknown argument(s): name, resume;")
    assert _child_count(uid, parent["thread_id"]) == 0

    worker = _finished_with_transcript(uid, thread, parent)
    _, trace = _spawn(uid, thread, parent, resume_from=worker["id"], prompt="continue", background=True)
    assert trace["child_id"] == worker["id"] and _child_count(uid, parent["thread_id"]) == 1


def test_id_and_task_id_name_a_child_in_every_subagent_tool(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    done, live = _finished_with_transcript(uid, thread, parent), child(uid, thread, parent)
    for key in ("id", "task_id"):
        args = json.dumps({key: done["id"], "timeout_ms": 0})
        for call in (agents.get_output, agents.kill):
            _, trace = run_async(call(user_id=uid, arguments=args, thread_id=thread["id"]))
            assert trace["child_id"] == done["id"] and trace["status"] == "done"
        _, trace = _spawn(uid, thread, parent, **{key: live["id"]}, prompt=f"by {key}", background=True)
        assert trace["child_id"] == live["id"]
    # A blank name is skipped, and of two children task_id's is meant, as spawn_subagent reads them.
    for args in ({"id": "  ", "task_id": live["id"]}, {"id": done["id"], "task_id": live["id"]}):
        for name in ("get_subagent_output", "kill_subagent"):
            assert _running_event(ToolJob(0, "c", name, json.dumps(args), "ts_0_0"))["child_id"] == live["id"]
        _, trace = run_async(agents.get_output(user_id=uid, arguments=json.dumps({**args, "timeout_ms": 0}), thread_id=thread["id"]))
        assert trace["child_id"] == live["id"] and trace["status"] == "running"
    _, trace = _spawn(uid, thread, parent, id=done["id"], prompt="again", background=True)
    assert trace["child_id"] == done["id"] and _child_count(uid, parent["thread_id"]) == 2
    run_async(agents.kill(user_id=uid, arguments=json.dumps({"id": " ", "task_id": live["id"]}), thread_id=thread["id"]))
    assert chat_store.get_run(uid, live["id"])["status"] not in chat_store.ACTIVE


def test_a_command_row_takes_no_task_id():
    for name in ("get_command_output", "kill_command"):
        assert "child_id" not in _running_event(ToolJob(0, "c", name, json.dumps({"task_id": "job"}), "ts_0_0"))
        assert _running_event(ToolJob(0, "c", name, json.dumps({"id": "job"}), "ts_0_0"))["child_id"] == "job"


def test_steering_a_live_child_is_not_a_resume_even_after_settlement(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    worker = child(uid, thread, parent, background=True)
    _, steer = _spawn(uid, thread, parent, task_id=worker["id"], prompt="Check the lexer too")
    assert steer["steered"] and not steer.get("resumed")
    with patch.object(chat_store, "queue_followup", return_value=False):
        _, refused = _spawn(uid, thread, parent, task_id=worker["id"], prompt="One more check")
    assert refused["kind"] == "steer_failed" and not refused.get("steered")
    chat_store.finish_run(worker["id"], {"content": "All checked"}, "completed")
    messages = chats.parse_messages([{"role": "assistant", "content": "", "tools": [steer, refused]}], strict=True)
    with db.tx() as conn:
        chat_store.settle_spawn_traces(conn, uid, messages)
    sent, rejected = messages[0]["tools"]
    assert sent["steered"] and sent["summary"] == "All checked"
    assert rejected["status"] == "error" and rejected["error"] == refused["error"]


def test_a_resume_keeps_the_childs_title_and_is_marked_resumed(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    worker = _finished_with_transcript(uid, thread, parent, status="failed", description="Map the parser")
    _, trace = _spawn(uid, thread, parent, task_id=worker["id"], description="Resume parser map", prompt="continue", background=True)
    assert trace["description"] == "Map the parser" and trace["resumed"] is True
    assert agent_of(uid, worker["id"])["description"] == "Map the parser"
    _, fresh = _spawn(uid, thread, parent, background=True)
    assert "resumed" not in fresh


def test_task_id_is_trimmed_and_resolved_and_an_unknown_one_is_named(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    worker = _finished_with_transcript(uid, thread, parent)
    text, trace = _spawn(uid, thread, parent, task_id="no-such-child", prompt="continue")
    assert trace["kind"] == "not_found" and "'no-such-child' matches no subagent" in text

    _, trace = _spawn(uid, thread, parent, task_id=f"  {worker['id'][:8]} ", prompt="continue", background=True)
    assert trace["child_id"] == worker["id"] and _child_count(uid, parent["thread_id"]) == 1


def test_a_new_spawn_repeating_a_resumable_childs_label_says_how_to_resume_it(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    old = _finished_with_transcript(uid, thread, parent, status="failed", description="Fix Login")
    gone = _finished_with_transcript(uid, thread, parent, description="Audit")
    db.execute(f"UPDATE chat_runs SET {db.set_provider_sql()} WHERE id=?", (None, gone["id"]))

    text, trace = _spawn(uid, thread, parent, description="fix login", background=True)
    assert trace["child_id"] != old["id"]
    assert f"Note: earlier subagent {old['id']} 'Fix Login' (failed)" in text and f"task_id={old['id']}" in text
    text, _ = _spawn(uid, thread, parent, description="Audit", background=True)
    assert "Note:" not in text


def test_version_token_never_resolves_to_another_model_version(fresh_db):
    catalog = [
        {"id": "gpt-4.1", "name": "GPT 4.1", "type": "chatgpt"},
        {"id": "gpt-4.5", "name": "GPT 4.5", "type": "chatgpt"},
    ]
    with patch("app.opencode.model_options", new=AsyncMock(return_value=catalog)):
        model, err = run_async(agents.resolve_spawn_model(user_id=1, slug="gpt-5", parent_model="offline"))
    assert model == "" and "Unknown model 'gpt-5'" in err
    assert agents._match_entries(catalog, "gpt-5") == []
    assert [m["id"] for m in agents._match_entries(catalog, "gpt-4.1")] == ["gpt-4.1"]

