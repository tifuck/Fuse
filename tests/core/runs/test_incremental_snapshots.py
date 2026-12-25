"""Live snapshots are reconstructed from durable data, never from a worker cache."""
import json

from app import chat_checkpoint, chat_recovery, chat_snapshots, chat_store, chat_tx, chats, db
from tests.core.helpers import quick_user

from ._support import run_row
from .test_checkpoints import Statements


def test_display_writes_bind_only_the_changed_tail_and_preserve_earlier_edits(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline", tools=[])
    rows = [{"id": "a", "role": "user", "content": "α\n" * 12000}]
    with chat_tx.transaction() as conn:
        tid = chats.resolve_thread_pk(uid, thread["id"], conn)
        conn.execute("UPDATE chat_threads SET messages=? WHERE id=?", (chat_tx.dumps(rows), tid))
        for step in ("append", "finish", "edit"):
            locked = chat_tx.lock_thread(conn, tid, uid)
            if step == "append":
                rows.append({"id": "b", "role": "assistant", "content": ""})
            elif step == "finish":
                rows[-1]["content"] = "done"
            else:
                rows[0]["content"] = "edited" + rows[0]["content"]
            change, args = chat_snapshots.thread_change(conn, locked, rows)
            if step != "edit":
                assert len(args[-1]) < 5000
            conn.execute(f"UPDATE chat_threads SET {change} WHERE id=?", (*args, tid))
            assert chat_tx.lock_thread(conn, tid, uid)["messages"] == chat_tx.dumps(rows)


def _live(uid):
    thread = chats.create_thread(uid, model="offline", tools=[])
    run = chat_store.start_turn(uid, thread["id"], "inspect", thread["revision"], None)["run"]
    tools = [{"id": f"t{i}", "name": "read_file", "status": "done", "output": str(i) * 8000} for i in range(15)]
    msg = {"tools": tools, "content": "hello"}
    chat_checkpoint.checkpoint(run["id"], msg, [])
    return run, msg


def test_large_reply_extends_and_rebases_without_losing_tool_updates(fresh_db):
    uid = quick_user()
    run, msg = _live(uid)
    rid = run["id"]
    first = run_row(rid, "message")["message"]
    with Statements() as change:
        chat_checkpoint.checkpoint(rid, {**msg, "content": "hello there"}, [])
    row = run_row(rid, "message,message_delta")
    assert row["message"] == first and len(row["message_delta"]) < 4096
    assert "message" not in change.run_columns()[0]
    assert chat_store.get_run(uid, rid)["message"]["content"] == "hello there"
    msg["tools"][0]["output"] = "changed"
    chat_checkpoint.checkpoint(rid, msg, [])
    assert run_row(rid, "message_delta")[0] is None
    assert chat_store.get_run_snapshot(uid, rid)["message"]["tools"][0]["output"] == "changed"


def test_long_text_and_its_last_segment_both_store_only_the_suffix(fresh_db):
    uid = quick_user()
    run, _ = _live(uid)
    rid = run["id"]
    for ending in ("", " new text", " revised"):
        text = "abcα" * 10000 + ending
        msg = {"content": text, "segments": [{"type": "content", "text": text}]}
        chat_checkpoint.checkpoint(rid, msg, [])
        if ending:
            assert len(run_row(rid, "message_delta")[0]) < 1024
            current = chat_store.get_run(uid, rid)["message"]
            assert current["content"] == current["segments"][-1]["text"] == text


def test_work_cache_tracks_job_added_in_a_delta(fresh_db):
    uid = quick_user()
    run, msg = _live(uid)
    tid = run["thread_id"]
    assert chat_store.historical_command_jobs(uid, tid) == []
    db.execute("INSERT INTO command_jobs (id,user_id,host_id,thread_id,command,timeout_ms,status,created_at) "
               "VALUES ('new-job',?,1,?,'example',1000,'completed',?)", (uid, tid, db.now()))
    msg["tools"].append({"name": "run_terminal_command", "status": "running", "id": "new", "job_id": "new-job"})
    chat_checkpoint.checkpoint(run["id"], msg, [])
    assert run_row(run["id"], "message_delta")[0]
    assert [job["id"] for job in chat_store.historical_command_jobs(uid, tid)] == ["new-job"]


def test_restart_restores_prompt_and_message_suffix_before_requeue(fresh_db):
    uid = quick_user()
    run, msg = _live(uid)
    rid = run["id"]
    prompt = {"system": "policy" * 12000, "tools": []}
    seed = run["request"]["messages"]
    chat_checkpoint.save_turn_progress(rid, seed, extra={"prompt_snapshot": prompt})
    with Statements() as change:
        chat_checkpoint.save_turn_progress(rid, seed, extra={"prompt_snapshot": prompt, "trace_round": 9})
    assert "frozen_prompt" not in change.run_columns()[0]
    assert "prompt_snapshot" not in json.loads(run_row(rid, "request")[0])
    chat_checkpoint.checkpoint(rid, {**msg, "content": "after checkpoint"}, [])
    assert run_row(rid, "message_delta")[0]
    chat_checkpoint.clear_run_state(rid)
    chat_recovery.recover_runs()
    restored = chat_store.get_run(uid, rid)
    assert restored["status"] == "queued"
    assert restored["message"]["content"] == "after checkpoint"
    assert restored["request"]["prompt_snapshot"] == prompt
    assert restored["request"]["agent"]["trace_round"] == 9
    assert not any(run_row(rid, "message_delta,message_version,frozen_prompt").values())


def test_finish_consolidates_changed_prompt_and_latest_reply(fresh_db):
    uid = quick_user()
    run, msg = _live(uid)
    rid = run["id"]
    for text in ("first", "changed"):
        chat_checkpoint.save_turn_progress(rid, run["request"]["messages"], extra={"prompt_snapshot": {"system": text}})
    chat_checkpoint.checkpoint(rid, {**msg, "content": "hello again"}, [])
    chat_checkpoint.clear_run_state(rid)
    live = chat_store.get_run(uid, rid, transcript=False)
    assert live["request"]["prompt_snapshot"] == {"system": "changed"}
    assert live["message"]["content"] == "hello again"
    chat_store.finish_run(rid, live["message"], "completed")
    row = run_row(rid, "request,message,message_delta,message_version,frozen_prompt")
    assert not row["message_delta"] and not row["message_version"] and not row["frozen_prompt"]
    assert json.loads(row["request"])["prompt_snapshot"] == {"system": "changed"}
    assert json.loads(row["message"])["content"] == "hello again"


def test_graceful_shutdown_leaves_a_self_contained_restart_row(fresh_db):
    uid = quick_user()
    run, msg = _live(uid)
    rid = run["id"]
    prompt = {"system": "frozen"}
    chat_checkpoint.save_turn_progress(rid, run["request"]["messages"], extra={"prompt_snapshot": prompt})
    chat_checkpoint.checkpoint(rid, {**msg, "content": "pending"}, [])
    chat_snapshots.consolidate(rid)
    row = run_row(rid, "request,message,message_delta,message_version,frozen_prompt")
    assert not row["message_delta"] and not row["message_version"] and not row["frozen_prompt"]
    assert json.loads(row["request"])["prompt_snapshot"] == prompt
    assert json.loads(row["message"])["content"] == "pending"
