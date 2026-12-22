"""A task_id resume or a follow-up continuation freezes the finished leg's
view into display_legs; the new leg's view starts at its own prompt."""
import json

from app import chat_store, db
from tests.core.agents._support import child, coding_user, parent_and_thread, set_running


def _contents(rows):
    return [row["content"] for row in rows]


def _set_agent(uid, run_id, **values):
    req = chat_store.get_run(uid, run_id)["request"]
    req["agent"].update(values)
    db.execute("UPDATE chat_runs SET request=? WHERE id=?", (chat_store.dumps(req), run_id))


def _finished(uid, status):
    thread, parent = parent_and_thread(uid)
    worker = child(uid, thread, parent, prompt="first task")
    set_running(worker["id"])
    chat_store.save_turn_progress(worker["id"], [{"role": "user", "content": "first task"},
                                                 {"role": "assistant", "content": "R1"}])
    chat_store.queue_followup(worker["id"], "ALSO Y")
    chat_store.queue_child_result(worker["id"], "<task>grandchild report</task>", child_id="gc", notify=False)
    chat_store.finish_run(worker["id"], {"content": "R1"}, status)
    _set_agent(uid, worker["id"], carried_report="OLD REPORT")
    return thread, parent, worker


def test_a_task_id_resume_freezes_the_old_view_and_keeps_its_queues(fresh_db):
    uid = coding_user()
    thread, parent, worker = _finished(uid, "failed")

    resumed = child(uid, thread, parent, prompt="second task", resume_from_id=worker["id"])
    req, agent = resumed["request"], resumed["request"]["agent"]
    assert _contents(req["display_seed"]) == ["second task"] and req["display_seed_users"] == 2
    assert [item["text"] for item in agent["pending_child_results"]] == ["<task>grandchild report</task>"]
    assert ["ALSO Y" in json.dumps(item) for item in agent["pending_followups"]] == [True]
    assert agent["carried_report"] == "OLD REPORT"
    view = chat_store.get_run_snapshot(uid, worker["id"])["display_messages"]
    assert _contents(view)[:3] == ["first task", "R1", "second task"]
    assert all(row["id"].startswith(worker["id"] + ":leg-") for row in view[:2])


def test_resuming_a_completed_child_drops_its_delivered_report(fresh_db):
    uid = coding_user()
    thread, parent, worker = _finished(uid, "completed")

    resumed = child(uid, thread, parent, prompt="second task", resume_from_id=worker["id"])
    assert "carried_report" not in resumed["request"]["agent"]


def test_a_follow_up_continuation_freezes_the_finished_leg(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    worker = child(uid, thread, parent)
    set_running(worker["id"])
    chat_store.save_turn_progress(worker["id"], [{"role": "user", "content": "inspect"},
                                                 {"role": "assistant", "content": "looked around"}])
    chat_store.queue_followup(worker["id"], "also add a test")
    chat_store.finish_run(worker["id"], {"content": "REPORT ONE", "tools": []}, "completed")

    assert chat_store.continue_child_with_followups(worker["id"], chat_store.take_followups(worker["id"]))
    view = chat_store.get_run_snapshot(uid, worker["id"])["display_messages"]
    assert _contents(view)[:2] == ["inspect", "REPORT ONE"]
    assert len(view) == 3 and "also add a test" in view[2]["content"]


def test_a_follow_up_after_a_resumed_childs_first_compaction_is_shown(fresh_db):
    from app import context_compact
    from app.chat_generation import inbox

    uid = coding_user()
    thread, parent, worker = _finished(uid, "completed")
    child(uid, thread, parent, prompt="second task", resume_from_id=worker["id"])
    chat_store.finish_run(worker["id"], {"content": "R2"}, "completed")
    child(uid, thread, parent, prompt="third task", resume_from_id=worker["id"])
    # The resumed transcript is over the window: it compacts before any output.
    chat_store.checkpoint(worker["id"], {"content": "", "segments": [
        {"type": "marker", "kind": "compaction", "text": "Context compacted", "summary": "SUM"}]}, events=[])
    chat_store.save_turn_progress(worker["id"], [
        *context_compact.continuation("SUM"), {"role": "user", "content": "third task"},
        inbox.followup_message(["(followup:abc123) check the lexer too"])])

    view = chat_store.get_run_snapshot(uid, worker["id"])["display_messages"]
    assert "check the lexer too" in _contents(view)
