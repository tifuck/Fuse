"""Code-mode dispatch through a fake REPL. No command or monitor is launched."""
import asyncio

import pytest

from app import artifacts, chat_output, chat_tools, code_mode, permissions, workspace
from app.chat_generation import tool_jobs, tool_runner
from tests.core.tools._support import new_thread
from tests.core.tools.test_code_mode_runner import _Connected, scripted
from tests.core.tools.test_step_gate import Exec, call


def run(host, execute, *, calls=None, persist=None, thread_id=None, **session):
    async def go():
        events = []
        async for item in tool_runner.run_tools(
                calls or [call(0, "run_code", code="fake()", description="Test helpers")],
                user_id=host.uid, thread_id=thread_id, allowed_urls=set(), request=_Connected(),
                completion_i=0, budgets={}, coding=True, persist=persist, execute_tool=execute,
                session={"coding": True, "bound_host_id": host.host_id, "bound_cwd": host.root,
                         "code_only": True, **session}):
            if isinstance(item, list):
                return item, events
            events.append(item)

    return asyncio.run(go())


def stored(events):
    output = chat_output.Output({})
    for event in events:
        output.apply({"fuse": event})
    return output.stored()


def test_code_only_refuses_even_unknown_direct_calls_before_ordering(ssh_host):
    execute = Exec()
    calls = [call(0, "kill_command", id="job"), call(1, "read_result", id="r_x"), call(2, "future_tool"),
             call(3, "write_file", path="a", content="x" * 390_000),
             call(4, "search_replace", path="a", old_string="x", new_string="y")]
    jobs, _ = run(ssh_host, execute, calls=calls)
    assert [name for name, *_ in execute.calls] == ["write_file", "search_replace"]
    assert all(j.trace["kind"] == "not_in_mode" for j in jobs[:3])
    assert 'await read_result("id")' in jobs[1].text


def test_refused_direct_host_changes_stop_later_edits_on_that_host_only(ssh_host):
    execute = Exec()
    calls = [
        call(0, "write_file", path="before.txt", content="ok"),
        call(1, "run_terminal_command", command="git checkout -b fix"),
        call(2, "write_file", path="same-host.txt", content="nope"),
        call(3, "search_replace", path="same-host.txt", old_string="a", new_string="b"),
        call(4, "run_code", code="1", description="Commit"),
        call(5, "write_file", host="other", path="other-host.txt", content="ok"),
    ]
    jobs, _ = run(ssh_host, execute, calls=calls)
    assert [j.trace["kind"] if j.trace.get("status") == "error" else "done" for j in jobs] == [
        "done", "not_in_mode", "not_run", "not_run", "not_run", "done",
    ]
    assert [name for name, *_ in execute.calls] == ["write_file", "write_file"]
    assert "run_terminal_command git checkout -b fix failed earlier" in jobs[2].text

    execute = Exec()
    copy_calls = [
        call(0, "copy_file", path="a.tgz", to_host=["other"]),
        call(1, "write_file", host="other", path="after-copy.txt", content="nope"),
    ]
    jobs, _ = run(ssh_host, execute, calls=copy_calls)
    assert [j.trace["kind"] for j in jobs] == ["not_in_mode", "not_run"]
    assert not execute.calls


def test_has_load_skill_pair_recognizes_nested_and_batch_loads():
    nested = [{"role": "tool", "tool_call_id": "c1", "content": "ok",
               "_fuse_loaded_skills": ["alpha (host=box)", "ref-only (file=docs.md)"]}]
    assert tool_jobs._has_load_skill_pair(nested, "ALPHA")
    assert not tool_jobs._has_load_skill_pair(nested, "ref-only")
    direct_batch = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c2", "type": "function", "function": {"name": "load_skill", "arguments": '{"names":["Beta","Gamma"]}'}},
        ]},
        {"role": "tool", "tool_call_id": "c2", "content": "Loaded 2 of 2 skills.\n\n## Beta — loaded\nbody\n\n## Gamma — loaded\nbody"},
    ]
    assert tool_jobs._has_load_skill_pair(direct_batch, "gamma")
    assert not tool_jobs._has_load_skill_pair(direct_batch, "delta")


def test_strict_mode_does_not_suggest_direct_fallbacks(ssh_host, small_code_result):
    execute = Exec()
    calls = [call(0, "run_code", code="x" * 400_000), call(1, "run_code", code="fake()")]
    jobs, _ = run(ssh_host, execute, calls=calls, allow_spawn=True, code_mode=False)
    assert not execute.calls and all("direct" not in j.text for j in jobs)
    cut = tool_jobs._code_clip("x" * 30_000, "r_1")
    assert 'await read_result("r_1"' in cut and "call of its own" not in cut


@pytest.mark.parametrize("code_only", [True, False])
def test_unoffered_helpers_cannot_reach_either_executor(ssh_host, monkeypatch, code_only):
    execute = Exec()
    results = []

    async def snippet(arguments, *, call, background, **kwargs):
        for invoke in (call, background.call):
            for name in ("write_file", "spawn_subagent", "create_artifact", "kill_command", "read_file"):
                _, trace = await invoke(name, {"path": "sample", "id": "job"})
                results.append(trace.get("kind") or trace["status"])
        return "ok", {"name": "run_code", "status": "done"}

    monkeypatch.setattr(code_mode, "run", snippet)
    _, tid = new_thread(ssh_host.uid)
    run(ssh_host, execute, code_only=code_only, code_helpers=("read_file",), thread_id=tid)
    assert results == (["denied"] * 4 + ["done"]) * 2
    assert [name for name, *_ in execute.calls] == ["read_file", "read_file"]


def test_nested_effects_keep_ids_not_bodies_across_checkpoints(ssh_host, monkeypatch):
    scripted(monkeypatch, [("spawn_subagent", {"prompt": "PRIVATE TASK", "description": "Check docs"}),
                           ("create_artifact", {"title": "Report", "html": "PRIVATE PAGE"}),
                           ("remember", {"name": "topic", "description": "PRIVATE NOTE", "body": "PRIVATE BODY"})])
    snapshots = []

    def persist(jobs):
        if jobs[-1].parent and not jobs[0].done:
            snapshots.append(tool_jobs._provider_snapshot([], jobs)[-1].get("content"))

    async def execute(name, arguments, *, on_started, **kwargs):
        if name == "spawn_subagent":
            on_started({"name": name, "status": "running", "child_id": "worker-1"})
            return "started", {"name": name, "status": "running", "child_id": "worker-1"}
        if name == "create_artifact":
            return "saved", {"name": name, "status": "done", "identifier": "page-1", "version": 2}
        return "saved", {"name": name, "status": "done"}

    jobs, events = run(ssh_host, execute, persist=persist)
    assert any("outcome unknown (id: worker-1)" in s for s in snapshots)
    assert any("create_artifact Report: outcome unknown" in s for s in snapshots)
    assert "spawn_subagent Check docs: running (id: worker-1)" in snapshots[-1]
    assert "create_artifact Report: done (id: page-1) v2" in snapshots[-1]
    assert "remember topic: done" in snapshots[-1]
    assert "PRIVATE" not in str(snapshots) + str([j.arguments for j in jobs[1:]])
    assert stored(events)["tools"][2]["identifier"] == "page-1"


def test_monitor_id_is_not_a_row_id_and_inspection_finishes_only_the_wait(ssh_host, monkeypatch):
    replies = []

    async def snippet(arguments, *, call, **kwargs):
        for name, args in (("monitor", {"description": "Read events", "command": "watch"}),
                           ("get_command_output", {"id": "job"}), ("kill_command", {"id": "job"})):
            _, trace = await call(name, args)
            replies.append((trace["status"], trace["job_id"]))
        return "ok", {"name": "run_code", "status": "done"}

    async def execute(name, arguments, *, on_started, **kwargs):
        trace = {"name": name, "status": "running", "id": "job", "child_id": "job", "background": True,
                 "state": "cancelling" if name == "kill_command" else "running"}
        if name == "monitor":
            on_started(trace)
        return "receipt", trace

    monkeypatch.setattr(code_mode, "run", snippet)
    jobs, events = run(ssh_host, execute)
    assert replies == [("running", "job"), ("running", "job"), ("done", "job")]
    head, monitor, wait, stop = stored(events)["tools"]
    assert [row["id"] for row in (head, monitor, wait, stop)] == [j.event_id for j in jobs]
    assert all(row["parent"] == head["id"] for row in (monitor, wait, stop))
    assert monitor["status"] == "running" and wait["status"] == stop["status"] == "done"
    assert wait["execution_status"] == "running" and "execution_status" not in stop


def test_websocket_watch_uses_the_repls_egress_gate(ssh_host, monkeypatch):
    scripted(monkeypatch, [("monitor", {"url": "wss://example.invalid", "description": "Read events"})])
    reviews = []

    async def deny(gate, name, args):
        reviews.append((gate.scope, name, args["url"]))
        return permissions.ReviewResult(allowed=False, kind="permission_denied", detail="No")

    monkeypatch.setattr(permissions, "review_egress", deny)
    execute = Exec()
    monkeypatch.setattr(workspace, "execute", execute)
    (head, watch), _ = run(ssh_host, chat_tools.execute_tool)
    assert reviews == [(head.event_id, "monitor", "wss://example.invalid")]
    assert not execute.calls and watch.trace["kind"] == "permission_denied"


def test_nested_permissions_pause_the_snippet_until_resolved(ssh_host, monkeypatch):
    pauses = []
    clock = None

    async def snippet(arguments, *, call, paused, **kwargs):
        nonlocal clock
        clock = paused
        await call("load_skill", {"name": "sample"})
        return "ok", {"name": "run_code", "status": "done"}

    async def execute(name, arguments, *, gate, **kwargs):
        for status in ("pending", "allowed"):
            gate._notify({"event": "permission", "kind": "tool_permission", "id": "ask", "status": status})
            pauses.append(clock())
        return "loaded", {"name": name, "status": "done"}

    monkeypatch.setattr(code_mode, "run", snippet)
    _, events = run(ssh_host, execute)
    assert pauses == [True, False]
    assert [e["status"] for e in events if e["event"] == "permission"] == ["pending", "allowed"]


def test_nested_public_artifact_still_needs_approval(ssh_host, monkeypatch):
    ident = artifacts.create(ssh_host.uid, title="Page", html="<p>first</p>", visibility="public")["identifier"]
    scripted(monkeypatch, [("update_artifact", {"identifier": ident, "html": "<p>second</p>"})])
    _, tid = new_thread(ssh_host.uid)
    (_, update), _ = run(ssh_host, chat_tools.execute_tool, thread_id=tid, unattended=True,
                         code_helpers=("update_artifact",))
    assert update.trace["kind"] == "permission_denied"
    assert artifacts.view(artifacts.get_owned(ssh_host.uid, ident))["version"] == 1


def test_nested_proposals_reach_the_confirmation_cards_not_the_tool_traces(ssh_host, monkeypatch):
    scripted(monkeypatch, [("propose_skill", {"name": "sample"}), ("propose_task", {"name": "Report"})])
    results = {"propose_skill": {"proposal_id": "draft", "slug": "sample", "files": ["SKILL.md"]},
               "propose_task": {"proposal_id": "task", "card": {"name": "Report"}}}

    async def execute(name, arguments, **kwargs):
        return "proposed", {"name": name, "status": "done", **results[name]}

    _, events = run(ssh_host, execute)
    message = stored(events)
    assert [(p["kind"], p["id"]) for p in message["permissions"]] == [("skill_save", "draft"), ("task_save", "task")]
    assert all(not {"proposal_id", "files", "card"}.intersection(e) for e in events if e["event"] == "tool")


def test_only_helpers_request_structured_catalog_and_memory_results(ssh_host, monkeypatch):
    scripted(monkeypatch, [("search_tools", {}), ("recall", {})])
    calls = []

    async def execute(name, arguments, *, raw=False, **kwargs):
        calls.append((name, raw))
        return "{}", {"name": name, "status": "done"}

    run(ssh_host, execute, code_only=False, calls=[call(0, "search_tools"), call(1, "recall"),
                                                  call(2, "run_code", code="fake()")])
    assert sorted(calls) == [("recall", False), ("recall", True), ("search_tools", False), ("search_tools", True)]


@pytest.mark.parametrize("nested", [True, False])
def test_skill_batch_preserves_bodies_and_private_labels_in_both_transcripts(ssh_host, monkeypatch, nested):
    labels = [f"example-skill-{i}" for i in range(2 if nested else 8)]
    args = {"names": labels}
    body = "".join(f"## {label}\n" + "a" * 24_000 for label in labels)

    async def execute(name, arguments, **kwargs):
        return body, {"name": name, "status": "done", "_fuse_loaded_skills": labels, "preview": ", ".join(labels)[:800]}

    async def snippet(arguments, *, call, **kwargs):
        text, _ = await call("load_skill", args)
        return text, {"name": "run_code", "status": "done"}

    monkeypatch.setattr(code_mode, "run", snippet)
    jobs, events = run(ssh_host, execute, code_only=nested, calls=None if nested else [call(0, "load_skill", **args)])
    assert [j.name for j in jobs].count("load_skill") == 1
    assert stored(events)["tools"][-1]["preview"] == ", ".join(labels)
    assert not any("_fuse_loaded_skills" in e for e in events)
    for messages in (tool_jobs._tool_messages(jobs), tool_jobs._provider_snapshot([], jobs)):
        assert messages[-1]["_fuse_loaded_skills"] == labels
        assert messages[-1]["content"] == body
