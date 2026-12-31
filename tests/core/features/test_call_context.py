"""Private call context reads display state, never a worker's provider conversation."""
import json

import pytest

from app import call_context, chats, db, secret_guard
from tests.core.helpers import quick_user

from ._support import make_host, make_project


def test_unsaved_target_is_checked_without_creating_a_chat(fresh_db):
    uid = quick_user()
    host = make_host(uid)
    project = make_project(uid, host, "Compass")
    binding = {"kind": "project", "host_id": str(host), "project_id": str(project), "title": "forged"}
    state = call_context.snapshot(uid, None, binding)
    assert state["pk"] is state["thread_id"] is state["root_id"] is None
    assert (state["kind"], state["host_id"], state["project_id"]) == ("project", host, project)
    assert state["context"]["project"] == "Compass" and "forged" not in json.dumps(state)
    for invalid in ({**binding, "host_id": host + 1}, {**binding, "project_id": True}, {**binding, "kind": "chat"}):
        with pytest.raises(chats.ChatValidationError):
            call_context.snapshot(uid, None, invalid)
    with pytest.raises(chats.ChatValidationError):
        call_context.snapshot(quick_user("other@core.test"), None, binding)
    assert call_context.snapshot(uid, None, {})["kind"] == "chat"
    assert not db.fetchone("SELECT id FROM chat_threads WHERE user_id=?", (uid,))


def test_existing_target_uses_server_binding_and_rechecks_access(fresh_db):
    uid = quick_user()
    host = make_host(uid)
    project = make_project(uid, host)
    public = chats.create_thread(uid, model="worker", kind="project", host_id=host, project_id=project)["id"]
    state = call_context.snapshot(uid, public, {"kind": "chat", "model": "forged"})
    assert state["pk"] == chats.resolve_thread_pk(uid, public) and state["thread_id"] == public
    assert (state["kind"], state["host_id"], state["project_id"], state["model"]) == ("project", host, project, "worker")
    with pytest.raises(chats.ChatValidationError):
        call_context.snapshot(quick_user("other@core.test"), public, {})
    db.execute("UPDATE user_hosts SET disabled=1 WHERE id=?", (host,))
    with pytest.raises(chats.ChatValidationError):
        call_context.snapshot(uid, public, {})


def test_secret_decisions_block_dispatch_without_exposing_offers(fresh_db, monkeypatch):
    uid = quick_user()
    public = chats.create_thread(uid, model="offline")["id"]
    pk = chats.resolve_thread_pk(uid, public)
    monkeypatch.setattr(secret_guard, "waiting", lambda user, thread: (user, thread) == (uid, pk))
    assert call_context.snapshot(uid, public, {})["waiting"] is True
    with pytest.raises(chats.ChatValidationError):
        call_context.snapshot(uid, str(pk), {})


def test_history_is_bounded_masked_and_omits_private_fields(fresh_db):
    uid = quick_user()
    phrase = "fictional marmalade"
    secret_guard.add_manual(uid, "sample", phrase, env=True)
    public = chats.create_thread(uid, title=phrase, model="offline")["id"]
    pk = chats.resolve_thread_pk(uid, public)
    messages = [{"id": str(i), "role": "user", "content": "many words " * 200 + str(i)} for i in range(14)]
    messages += [
        {"id": "wake", "role": "user", "auto": True, "content": "hidden wake"},
        {"id": "ask", "role": "user", "content": f"Review {phrase} password=hidden", "attachments": [{"data": "hidden file"}]},
        {"id": "answer", "role": "assistant", "content": "Done", "reasoning": "hidden thought",
         "tools": [{"name": "read_file", "output": "hidden data"}]},
    ]
    db.execute("UPDATE chat_threads SET messages=?,unread=1 WHERE id=?", (json.dumps(messages), pk))
    state = call_context.snapshot(uid, public, {})
    history = state["context"]["history"]
    assert len(history) == 8 and max(len(m["text"]) for m in history) <= 1210
    assert "Review" in history[-2]["text"] and history[-1] == {"role": "assistant", "text": "Done"}
    assert phrase not in json.dumps(state) and "hidden" not in json.dumps(state)
    assert db.fetchone("SELECT unread FROM chat_threads WHERE id=?", (pk,))["unread"]


def test_live_delta_tasks_children_and_approvals_refresh_together(fresh_db):
    uid = quick_user()
    public = chats.create_thread(uid, model="offline")["id"]
    pk = chats.resolve_thread_pk(uid, public)
    base = {"content": "Checking", "tools": [{"name": "run_code", "status": "done", "description": "Inspect changes",
                                              "output": "hidden output", "code": "hidden code"}]}
    delta = [{"content": 8, "tools": 1}, {"content": " files", "reasoning": "hidden thought", "tools": [
        {"name": "todo_write", "status": "done", "todos": [{"status": "in_progress", "content": "Check tests"}]}]}]
    for run, parent, status in (("root", None, "running"), ("child", "root", "queued"), ("old", "root", "completed")):
        request = {"agent": {"description": "Review docs"}, "messages": ["hidden prompt"]}
        db.execute("""INSERT INTO chat_runs(id,user_id,thread_id,parent_run_id,status,request,message_id,message,
                      message_delta,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                   (run, uid, pk, parent, status, json.dumps(request), run, json.dumps(base), json.dumps(delta), db.now(), db.now()))
    db.execute("""INSERT INTO chat_permission_asks(id,user_id,thread_id,run_id,status,kind,tool,command,created_at,expires_at)
                  VALUES ('ask',?,?,'child','pending','command','run_terminal_command','hidden command',?,'2999-01-01T00:00:00Z')""",
               (uid, pk, db.now()))
    state = call_context.snapshot(uid, public, {})
    assert state["root_id"] == "root" and state["waiting"] is True
    context = state["context"]
    assert context["pending_approvals"] == 1 and context["children"] == [{"status": "queued", "task": "Review docs"}]
    assert context["worker"]["latest_text"] == "Checking files" and context["worker"]["last_action"] == "Inspect changes"
    assert "Check tests" in context["worker"]["tasks"] and "hidden" not in json.dumps(state)
    db.execute("UPDATE chat_permission_asks SET status='denied' WHERE id='ask'")
    db.execute("UPDATE chat_runs SET status='completed' WHERE id='root'")
    state = call_context.snapshot(uid, public, {})
    assert state["waiting"] is False and state["root_id"] is None and state["context"]["children"]
