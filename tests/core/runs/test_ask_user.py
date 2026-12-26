"""Retired question calls cannot end a turn, but old replies keep their history."""
import json

import pytest

from app import assistant, chat_store, chats, db
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames

from ._support import split_frames

ASK = {"question": "I also found two flaky tests. Fix them too?", "options": ["Fix them too", "Leave them"]}


def _call(cid, args):
    return {"index": 0, "id": cid, "type": "function", "function": {"name": "ask_user", "arguments": json.dumps(args)}}


def _questions(uid):
    return db.fetchall("SELECT thread_id,question,options FROM chat_questions WHERE user_id=?", (uid,))


@pytest.mark.parametrize("calls", [
    split_frames({"content": "Fixed it."}, {"tool_calls": [_call("c1", ASK)]}, finish="tool_calls"),
    tool_call_frames([("c1", "ask_user", ASK)]),
    tool_call_frames([("c1", "ask_user", ASK), ("c2", "ask_user", ASK)]),
])
def test_ask_user_is_not_offered_and_stale_calls_do_not_end_the_turn(fresh_db, calls):
    uid = quick_user()
    with fake_provider(calls, text_frames("The tests pass.")) as provider:
        thread_id, run = run_async(run_turn(uid, "fix the login bug"))

    assert run["status"] == "completed" and len(provider.bodies) == 2
    for body in provider.bodies:
        assert body["tools"] and all(t["function"]["name"] != "ask_user" for t in body["tools"])
    assert provider.bodies[1].get("tool_choice") != "none"
    reply = chats.get_thread(uid, thread_id)["messages"][-1]
    assert reply["content"].endswith("The tests pass.")
    assert reply["tools"] and all(t["status"] == "error" and t["kind"] == "unknown_tool" and not t.get("ends_turn")
                                  for t in reply["tools"])
    assert _questions(uid) == []
    assert not any(i["kind"] == "question" for i in assistant.board(uid)["needs"])


def test_next_turn_clears_a_legacy_question(fresh_db):
    from app import chat_questions

    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    tid = chats.resolve_thread_pk(uid, thread["id"])
    message = {"id": "m1", "tools": [{"name": "ask_user", "status": "done", "ends_turn": True, **ASK}]}
    with db.tx() as conn:
        chat_questions.settle(conn, uid, tid, message)
    [row] = _questions(uid)
    assert row["question"] == ASK["question"] and json.loads(row["options"]) == ASK["options"]
    [item] = [i for i in assistant.board(uid)["needs"] if i["kind"] == "question"]
    assert item["public_id"] == thread["id"] and item["options"] == ASK["options"] and item["detail"] == ASK["question"]
    chat_store.start_turn(uid, thread["id"], "Fix them too", thread["revision"], None)
    assert _questions(uid) == []


def test_ask_user_trace_recovery_and_handoff_keep_question_and_options(fresh_db):
    from app import chat_history, context_compact

    msg = {
        "id": "m1",
        "role": "assistant",
        "content": "Done.",
        "tools": [{"name": "ask_user", "status": "done", "ends_turn": True, "preview": ASK["question"],
                   "question": ASK["question"], "options": ASK["options"]}],
    }
    rows = chat_history._trace_rows(msg)
    args = json.loads(rows[0]["tool_calls"][0]["function"]["arguments"])["recorded_details"]
    assert args["question"] == ASK["question"] and args["options"] == ASK["options"]
    handoff = context_compact.handoff_message_text(msg)
    assert ASK["question"] in handoff and "Fix them too" in handoff and "Leave them" in handoff
