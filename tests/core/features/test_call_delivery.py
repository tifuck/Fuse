"""Only the caller's explicit direction reaches the selected chat."""
import asyncio

import pytest

from app import call_delivery, chat_queue, chat_runs, chat_store, chats, db, run_inbox
from tests.core.helpers import fake_provider, quick_user, run_async, text_frames, tool_call_frames, wait_run
from tests.core.runs._support import fake_tools, settle, start_run, tool_thread
from tests.core.threads._support import runs_of

from ._support import make_host, make_project


_SETTINGS = {"kind": "chat", "host_id": None, "project_id": None, "model": "offline", "tools": [],
             "context": "selected context", "reasoning_effort": "high", "memory_off": True}


def _target(uid, thread=None, root=None):
    public = thread["id"] if thread else None
    return {"pk": chats.resolve_thread_pk(uid, public), "thread_id": public, "root_id": root, "waiting": False,
            **{k: (thread or _SETTINGS)[k] for k in ("host_id", "project_id", "kind", "model")}}


def _send(uid, target, mode="queue", text="direction", key="call:one"):
    return call_delivery.deliver(uid, target, _SETTINGS, mode, text, key)


def test_concurrent_save_creates_one_chat_and_one_held_item(fresh_db):
    uid = quick_user()
    blank = _target(uid)

    async def scenario():
        first, retry = await asyncio.gather(_send(uid, blank, "save"), _send(uid, blank, "save"))
        assert first == retry
        chat_runs.sweep_wakes()
        await settle()
        return first

    with fake_provider() as provider:
        result = run_async(scenario())
    thread, = chats.list_threads(uid)
    assert result == {"thread_id": thread["id"], "status": "saved"}
    assert thread["memory_off"] and not provider.bodies and not runs_of(uid, thread["id"])
    pk = chats.resolve_thread_pk(uid, thread["id"])
    item, = chat_queue.items(uid, pk)
    assert item["held"] and item["text"] == "direction" and not chat_queue.pending_threads()
    assert item["id"].startswith(chat_queue.SAVED_PREFIX)  # Resume leaves it alone
    with pytest.raises(chats.ChatValidationError):
        run_async(_send(uid, blank, "queue"))
    with pytest.raises(chats.ChatValidationError):
        run_async(_send(uid, blank, "save", "changed"))
    with pytest.raises(chats.ChatValidationError):
        chat_queue.put(uid, pk, {**item, "text": "changed"}, release=True)
    with pytest.raises(chats.ChatValidationError, match="from the queue"):
        chat_store.start_turn(uid, pk, item["text"], None, chat_queue.command_id(item["id"]))
    assert chat_queue.put(uid, pk, {**item, "model": "different"}, release=True) is False
    assert chat_queue.next_item(uid, pk)["model"] == "offline"


def test_new_project_chat_requires_an_owned_binding_and_keeps_the_projects_permissions(fresh_db):
    uid, other = quick_user(), quick_user("other@core.test")
    host = make_host(uid)
    project = make_project(uid, host)
    db.execute("UPDATE user_projects SET default_permissions='bypass' WHERE id=?", (project,))
    target = {**_target(uid), "kind": "project", "host_id": host, "project_id": project}
    options = {**_SETTINGS, "kind": "project", "host_id": host, "project_id": project}
    with pytest.raises(chats.ChatValidationError, match="not found"):
        run_async(call_delivery.deliver(other, target, options, "save", "direction", "one"))
    assert not chats.list_threads(other)
    saved = run_async(call_delivery.deliver(uid, target, options, "save", "direction", "one"))
    thread = chats.get_thread(uid, saved["thread_id"])
    assert thread["project_id"] == project and thread["host_id"] == host
    assert thread["bypass_permissions"] and not thread["auto_permissions"]


def test_refused_dispatch_rolls_back_the_new_chat(fresh_db, monkeypatch):
    uid = quick_user()
    monkeypatch.setattr(chat_queue, "PER_THREAD", 0)
    with pytest.raises(chats.ChatValidationError, match="queue is full"):
        run_async(_send(uid, _target(uid), "save"))
    assert not chats.list_threads(uid)


def test_idle_queue_retry_starts_one_turn_with_selected_settings(fresh_db):
    uid = quick_user()
    target = _target(uid, chats.create_thread(uid, model="old"))

    async def scenario():
        first = await _send(uid, target)
        await settle()
        assert await _send(uid, target) == first
        return first

    with fake_provider(text_frames("done")) as provider:
        assert run_async(scenario()) == {"thread_id": target["thread_id"], "status": "sent"}
    assert len(provider.bodies) == 1
    thread = chats.get_thread(uid, target["thread_id"])
    assert thread["model"] == "offline" and thread["context"] == "selected context"
    assert [m["content"] for m in thread["messages"] if m["role"] == "user"] == ["direction"]
    other = _target(uid, chats.create_thread(uid))
    with pytest.raises(chats.ChatValidationError, match="different request"):
        run_async(_send(uid, other))
    assert not runs_of(uid, other["thread_id"])


def test_busy_queue_sends_once_after_the_root_without_interrupting(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    run = chat_store.start_turn(uid, thread["id"], "original", None, None)["run"]
    target = _target(uid, thread, run["id"])

    async def scenario():
        assert (await _send(uid, target))["status"] == "queued"
        assert not chat_store.get_run(uid, run["id"])["cancel_requested"]
        chat_store.finish_run(run["id"], {"content": "done"}, "completed")
        chat_runs.sweep_wakes()
        await settle()
        assert (await _send(uid, target))["status"] == "sent"

    with fake_provider(text_frames("next")) as provider:
        run_async(scenario())
    assert len(provider.bodies) == 1 and not chat_queue.items(uid, target["pk"])
    assert len(runs_of(uid, thread["id"])) == 2


def test_queue_rechecks_workspace_at_commit_and_admission(fresh_db):
    uid, other = quick_user(), quick_user("other@core.test")
    host = make_host(uid)
    project = make_project(uid, host)
    thread = chats.create_thread(uid, model="offline")
    run = chat_store.start_turn(uid, thread["id"], "original", None, None)["run"]
    target = _target(uid, thread, run["id"])
    with pytest.raises(chats.ChatValidationError, match="not found"):
        run_async(_send(other, target, "save"))
    with pytest.raises(chats.ChatValidationError, match="binding changed"):
        run_async(_send(uid, {**target, "thread_id": "another"}, "save"))
    assert run_async(_send(uid, target))["status"] == "queued"
    chat_store.finish_run(run["id"], {"content": "done"}, "completed")
    chats.move_thread_to_project(uid, thread["id"], host, project)
    with pytest.raises(chats.ChatValidationError, match="binding changed"):
        run_async(_send(uid, target, "save", key="two"))
    with fake_provider() as provider, pytest.raises(chats.ChatValidationError, match="binding changed"):
        run_async(chat_runs.start_queued(uid, target["pk"]))
    item, = chat_queue.items(uid, target["pk"])
    assert not provider.bodies and item["held"]
    with pytest.raises(chats.ChatValidationError, match="binding changed"):
        chat_queue.put(uid, target["pk"], item, release=True)


@pytest.mark.parametrize("before", [True, False])
def test_open_question_holds_a_direction_even_if_it_arrives_after_queueing(fresh_db, before):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    target = _target(uid, thread)
    pk = target["pk"]
    if not before:
        run = chat_store.start_turn(uid, pk, "original", None, None)["run"]
        assert run_async(_send(uid, target))["status"] == "queued"
        chat_store.finish_run(run["id"], {"content": "done"}, "completed")
    db.execute("INSERT INTO chat_questions(thread_id,user_id,question,options,created_at) VALUES(?,?,?,?,?)",
               (pk, uid, "Choose?", '["a","b"]', db.now()))
    with fake_provider() as provider:
        if before:
            assert run_async(_send(uid, target))["status"] == "held"
        assert run_async(chat_runs.start_queued(uid, pk)) is None
    assert not provider.bodies and chat_queue.items(uid, pk)[0]["held"]
    assert db.fetchone("SELECT question FROM chat_questions WHERE thread_id=?", (pk,))[0] == "Choose?"


def test_permission_is_never_approved_or_bypassed(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    run = chat_store.start_turn(uid, thread["id"], "original", None, None)["run"]
    target = _target(uid, thread, run["id"])
    db.execute("INSERT INTO chat_permission_asks(id,user_id,thread_id,run_id,status,kind,tool,created_at,expires_at) "
               "VALUES(?,?,?,?,?,?,?,?,?)", ("ask", uid, target["pk"], run["id"], "pending", "path", "read_file",
                                            db.now(), "2999-01-01T00:00:00Z"))
    with pytest.raises(chats.ChatValidationError, match="waiting"):
        run_async(_send(uid, target, "steer"))
    assert run_async(_send(uid, target))["status"] == "queued"  # after the live run, not instead of its question
    assert db.fetchone("SELECT status FROM chat_permission_asks WHERE id='ask'")[0] == "pending"


def test_stale_steer_never_retargets_a_new_root(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    run = chat_store.start_turn(uid, thread["id"], "original", None, None)["run"]
    target = _target(uid, thread, run["id"])
    chat_store.finish_run(run["id"], {"content": "done"}, "completed")
    chat_store.start_turn(uid, thread["id"], "another", None, None)
    with pytest.raises(chats.ChatValidationError, match="active run changed"):
        run_async(_send(uid, target, "steer"))
    assert not chat_queue.items(uid, target["pk"])
    assert [m["content"] for m in chats.get_thread(uid, thread["id"])["messages"] if m["role"] == "user"] == ["original", "another"]


def test_steer_reaches_the_run_like_a_typed_one_and_lands_once(fresh_db):
    uid = quick_user()

    async def scenario():
        tools.hold()
        thread, run, task = await start_run(uid, "original", thread=tool_thread(uid))
        await asyncio.wait_for(tools.started.wait(), 5)
        target = _target(uid, thread, run["id"])
        with run_inbox.listen(run["id"]) as arrival:
            first, retry = await asyncio.gather(*(_send(uid, target, "steer", "check avocados") for _ in range(2)))
            assert first == retry == {"thread_id": thread["id"], "status": "steered"}
            assert arrival.done() and not task.done()
        tools.gate.set()
        await wait_run(task, 5)
        await settle()

    with fake_tools() as tools, fake_provider(tool_call_frames([("c1", "web_search", {"query": "x"})]),
                                              text_frames("done")) as provider:
        run_async(scenario())
    assert len(provider.bodies) == 2
    users = [m for m in provider.bodies[1]["messages"] if m["role"] == "user"]
    assert sum(str(m["content"]).count("check avocados") for m in users) == 1
