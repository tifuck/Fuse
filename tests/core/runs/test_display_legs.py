"""Frozen display legs: a subagent's mid-run compaction keeps the bubble and
prompt it folds away, in chat_runs.display_legs, whichever write lands it."""
import json

from app import chat_output, chat_store, db
from app import context_compact as ctxmod
from tests.core.agents._support import child, coding_user, parent_and_thread, set_running

FOLD = {"id": "fold1", "message": {"content": "BEFORE", "tools": [], "segments": [{"type": "content", "text": "BEFORE"}]}}
AFTER = {"content": "", "segments": [{"type": "marker", "kind": "compaction", "text": "Context compacted", "summary": "SUM"}]}


def _legs(run_id):
    raw = db.fetchone("SELECT display_legs FROM chat_runs WHERE id=?", (run_id,))["display_legs"]
    return [(row["role"], row["content"]) for row in json.loads(raw or "[]")]


def _running_worker(uid):
    thread, parent = parent_and_thread(uid)
    worker = child(uid, thread, parent, prompt="inspect the lexer")
    set_running(worker["id"])
    chat_store.save_turn_progress(worker["id"], [{"role": "user", "content": "inspect the lexer"},
                                                 {"role": "assistant", "content": "BEFORE"}])
    return worker


def test_a_child_compaction_keeps_the_bubble_it_folds_and_a_root_does_not():
    worker = chat_output.Output({"parent_run_id": "p", "message": {"content": "BEFORE"}})
    root = chat_output.Output({"message": {"content": "BEFORE"}})
    for out in (worker, root):
        out.fold_handoff("SUM", "Context compacted")
        assert out.message["content"] == ""
    assert [fold["message"]["content"] for fold in worker.folded] == ["BEFORE"]
    assert root.folded == []


def test_a_checkpoint_freezes_a_fold_once_ahead_of_the_handoff(fresh_db):
    uid = coding_user()
    worker = _running_worker(uid)

    assert chat_store.checkpoint(worker["id"], AFTER, events=[], folded=[FOLD])
    # A retry of the same fold (its write committed, the worker never heard)
    # adds nothing.
    assert chat_store.checkpoint(worker["id"], AFTER, events=[], folded=[FOLD])
    assert _legs(worker["id"]) == [("user", "inspect the lexer"), ("assistant", "BEFORE")]
    chat_store.save_turn_progress(worker["id"], [{"role": "user", "content": ctxmod.COMPACT_PREAMBLE + "SUM"}])
    run = chat_store.get_run_snapshot(uid, worker["id"])
    assert run["request"]["display_seed"] == [] and "followup_marks" not in run["request"]["agent"]
    assert [(row["role"], row["content"]) for row in run["display_messages"]] == _legs(worker["id"])


def test_a_stop_freezes_a_fold_the_worker_never_saved(fresh_db):
    uid = coding_user()
    worker = _running_worker(uid)

    chat_store.abort_active(worker["id"], "cancelled", message=AFTER, folded=[FOLD])
    assert _legs(worker["id"]) == [("user", "inspect the lexer"), ("assistant", "BEFORE")]


def test_finish_run_freezes_a_fold_no_checkpoint_saved(fresh_db):
    uid = coding_user()
    worker = _running_worker(uid)

    chat_store.finish_run(worker["id"], {**AFTER, "error": "out of credits"}, "failed", [FOLD])
    assert _legs(worker["id"]) == [("user", "inspect the lexer"), ("assistant", "BEFORE")]
