"""A project's working root across tool rounds, compaction and recovery."""
from unittest.mock import AsyncMock, patch

import pytest

from app import agent_hub, chat_prompts, chat_recovery, chat_runs, chat_runtime, chat_store, chats
from app import context_meter, hosts, memory
from tests.core.agents._support import child, coding_user, parent_and_thread, set_running, tool_result
from tests.core.helpers import fake_provider, run_async, run_turn, text_frames, tool_call_frames, wait_run
from tests.core.tools._support import FakeConnector, FakeFS, FakeShell, make_host

ROOT = "~/acorn"
RULE = "Run the orchard checks."


@pytest.fixture
def project(fresh_db, monkeypatch):
    uid = coding_user()
    host = make_host(uid, "atlas", auth_type="agent", agent_os="linux")
    made = hosts.add_project(uid, host, {"name": "Field notes", "remote_path": ROOT})
    fs = FakeFS()
    fs.write(f"{fs.home}/acorn/AGENTS.md", RULE)
    monkeypatch.setattr(agent_hub, "call", FakeConnector(fs, FakeShell(fs)))
    return uid, host, made, fs


def _assert_bound(system):
    assert chat_prompts.session_frame(project_session=False) not in system
    assert chat_prompts.session_frame(project_session=True, bound_label=f"atlas cwd={ROOT}") in system
    assert RULE in system


@pytest.mark.parametrize("after", [1, 2])
def test_compaction_on_or_after_the_binding_write_keeps_project_context(project, after):
    uid, _, made, _ = project
    chats.set_user_context(uid, memory=True)
    memory.save(uid, project_id=made["id"], type="project", name="harvest", description="Spring yields", body="Details")
    calls = [
        tool_call_frames([("write", "write_file", {"host": "atlas", "path": f"{ROOT}/report", "content": "a"})]),
        tool_call_frames([("read", "read_file", {"path": "report"})]),
    ]
    summary = AsyncMock(return_value="Saved the report.")

    def compact_once(*args, **kwargs):
        return len(provider.bodies) == after and not summary.await_count

    with fake_provider(*calls[:after], text_frames("done")) as provider, \
            patch.object(chat_runtime.settings, "memory_enabled", True), \
            patch.object(chat_runtime, "summarize_conversation", summary), \
            patch.object(context_meter, "should_auto_compact", compact_once):
        _, run = run_async(run_turn(uid, "write a report"))
    assert run["status"] == "completed"
    summary.assert_awaited_once()
    system = provider.bodies[-1]["messages"][0]["content"]
    _assert_bound(system)
    assert "Spring yields" in system
    assert run["request"]["prompt_snapshot"]["system"] == system
    first, following = [body["messages"] for body in provider.bodies[:2]]
    assert following[-1]["role"] == "user" and ROOT in following[-1]["content"]
    if after == 2:
        assert following[:len(first)] == first
        assert RULE in following[-1]["content"]
    [toast] = [frame["fuse"]["message"] for row in chat_store.events_after(uid, 0) if row["type"] == "run.progress"
               for frame in row["payload"]["events"] if (frame.get("fuse") or {}).get("event") == "toast"]
    assert made["name"] in toast and "atlas" in toast


async def _run(uid, run):
    task = await chat_runs.start(chat_runs.internal_request(uid), {"id": uid}, run)
    await wait_run(task)
    assert chat_store.get_run(uid, run["id"])["status"] == "completed"


@pytest.mark.parametrize("bound", [False, True])
def test_restart_repairs_a_missed_binding_but_keeps_a_correct_frozen_prompt(project, bound):
    uid, host, _, _ = project
    thread, run = parent_and_thread(uid)
    frame = chat_prompts.session_frame(project_session=bound, bound_label=f"atlas cwd={ROOT}" if bound else "")
    saved = {"system": frame + ("\n" + RULE if bound else ""), "tools": []}
    chat_store.save_turn_progress(run["id"], run["request"]["messages"], extra={"prompt_snapshot": saved})
    # The durable binding can land before a tool round saves its notice.
    assert chats.promote_working_session(uid, thread["id"], host_id=host, path=f"{ROOT}/report", tool="write_file")
    set_running(run["id"])
    chat_recovery.recover_runs()
    with fake_provider(text_frames("continued")) as provider:
        run_async(_run(uid, run))
    [body] = provider.bodies
    assert not body.get("tools")
    system = body["messages"][0]["content"]
    _assert_bound(system)
    if bound:
        assert system == saved["system"]


@pytest.mark.parametrize("restart", [False, True])
def test_child_on_a_different_host_uses_that_hosts_default_in_prompt_and_tools(project, restart):
    uid, host, made, fs = project
    other = make_host(uid, "other", default_cwd="/srv/birch", auth_type="agent", agent_os="linux")
    fs.write("/srv/birch/marker", "child workspace")
    thread = chats.create_thread(uid, model="offline", kind="project", host_id=host, project_id=made["id"])
    parent = chat_store.start_turn(uid, thread["id"], "delegate", thread["revision"], None)["run"]
    worker = child(uid, thread, parent, host_id=other)

    if restart:
        stale = chat_prompts.session_frame(project_session=True, bound_label=f"other cwd={ROOT}")
        chat_store.save_turn_progress(worker["id"], worker["request"]["messages"], extra={"prompt_snapshot": {"system": stale}})
        set_running(worker["id"])
        chat_recovery.recover_runs()
    with fake_provider(tool_call_frames([("read", "read_file", {"path": "marker"})]), text_frames("done")) as provider:
        run_async(_run(uid, worker))
    first, second = provider.bodies
    system = first["messages"][0]["content"]
    assert "/srv/birch" in system and ROOT not in system and RULE not in system
    assert "child workspace" in tool_result(second, "read")
