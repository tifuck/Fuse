"""The next turn after a transcript save deletes the subagent runs whose spawn
was edited away, and only those: a kept spawn keeps its child and the child's
own children, a report still owed to the thread is never deleted, and a spawn
the message could not record (past the trace cap, or before a compaction) is
not taken for an orphan. The save alone deletes nothing, so Redo after Undo
finds them."""
from app import chat_store, chats, db
from app.chat_schema import TOOL_TRACE_MAX

from ._support import child, coding_user, parent_and_thread


def _trace(run):
    return {"id": f"call_{run['id'][:8]}", "name": "spawn_subagent", "status": "done", "child_id": run["id"]}


def _finish(run, **message):
    chat_store.finish_run(run["id"], {"content": "report", **message}, "completed")


def _exists(run):
    return db.fetchone("SELECT 1 FROM chat_runs WHERE id=?", (run["id"],)) is not None


def _save(uid, thread_id, edit, root):
    view = chats.get_thread(uid, thread_id)
    messages = [edit(dict(m)) if m["id"] == root["message_id"] else dict(m) for m in view["messages"]]
    return chats.update_thread(uid, thread_id, messages=messages, expected_revision=view["revision"])


def _next_turn(uid, thread_id):
    run = chat_store.start_turn(uid, thread_id, "next", chats.get_thread(uid, thread_id)["revision"], None)["run"]
    _finish(run)


def _without_trace(run):
    def edit(message):
        tools = [t for t in message["tools"] if t.get("child_id") != run["id"]]
        edited = {**message, "tools": tools}
        if "segments" in message:
            ids = {t["id"] for t in tools}
            edited["segments"] = [s for s in message["segments"] if s.get("type") != "tool" or s.get("id") in ids]
        return edited
    return edit


def test_an_edit_deletes_only_the_child_whose_spawn_it_removed(fresh_db):
    uid = coding_user()
    thread, root = parent_and_thread(uid)
    kept = child(uid, thread, root, prompt="kept work")
    grandchild = child(uid, thread, kept, prompt="nested work", allow_nested_spawn=True)
    orphan = child(uid, thread, root, prompt="orphan work")
    owed = child(uid, thread, root, prompt="owed work", background=True)
    for run in (grandchild, kept, orphan, owed):
        _finish(run)
    _finish(root, tools=[_trace(kept), _trace(orphan), _trace(owed)])

    _save(uid, thread["id"], _without_trace(orphan), root)
    _next_turn(uid, thread["id"])
    assert (_exists(kept), _exists(grandchild), _exists(orphan)) == (True, True, False)

    # A background report not yet delivered survives losing its spawn trace.
    _save(uid, thread["id"], _without_trace(owed), root)
    _next_turn(uid, thread["id"])
    assert _exists(owed)


def test_a_spawn_past_the_trace_cap_is_not_an_orphan(fresh_db):
    uid = coding_user()
    thread, root = parent_and_thread(uid)
    late = child(uid, thread, root, prompt="spawned after the cap")
    _finish(late)
    # The reply filled its trace list before this spawn, so its trace was never kept.
    full = [{"id": f"call_{i}", "name": "web_search", "status": "done", "query": "q"} for i in range(TOOL_TRACE_MAX)]
    _finish(root, tools=full)
    assert len(chats.get_thread(uid, thread["id"])["messages"][-1]["tools"]) == TOOL_TRACE_MAX

    _save(uid, thread["id"], lambda message: {**message, "content": "report, revised"}, root)
    _next_turn(uid, thread["id"])
    assert _exists(late)


def test_a_spawn_before_a_compaction_is_not_an_orphan(fresh_db):
    uid = coding_user()
    thread, root = parent_and_thread(uid)
    early = child(uid, thread, root, prompt="spawned before the compaction")
    _finish(early)
    # The compaction cleared the reply's traces; only its marker remains.
    _finish(root, segments=[{"type": "marker", "kind": "compaction", "text": "Context compacted", "summary": "SUM"},
                            {"type": "content", "text": "report"}])

    _next_turn(uid, thread["id"])
    assert _exists(early)


def test_undo_then_redo_keeps_the_subagents_until_a_new_turn_drops_them(fresh_db):
    uid = coding_user()
    thread, root = parent_and_thread(uid)
    worker = child(uid, thread, root, prompt="work")
    _finish(worker)
    _finish(root, tools=[_trace(worker)])
    view = chats.get_thread(uid, thread["id"])

    undone = chats.update_thread(uid, thread["id"], messages=[], expected_revision=view["revision"])
    chats.update_thread(uid, thread["id"], messages=view["messages"], expected_revision=undone["revision"])
    assert _exists(root) and _exists(worker)

    undone = chats.update_thread(uid, thread["id"], messages=[], expected_revision=chats.get_thread(uid, thread["id"])["revision"])
    _next_turn(uid, thread["id"])
    assert not _exists(root) and not _exists(worker)
