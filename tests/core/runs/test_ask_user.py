"""A closing ask_user ends the turn on the spot and leaves the chat's one open
question (app/chat_questions.py); a call that shares its step is refused and
the turn goes on; the next turn removes the question."""
import json

from app import assistant, chat_store, chats, db
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames

from ._support import split_frames

ASK = {"question": "I also found two flaky tests. Fix them too?", "options": ["Fix them too", "Leave them"]}


def _call(cid, args):
    return {"index": 0, "id": cid, "type": "function", "function": {"name": "ask_user", "arguments": json.dumps(args)}}


def _questions(uid):
    return db.fetchall("SELECT thread_id,question,options FROM chat_questions WHERE user_id=?", (uid,))


def test_ask_user_alone_ends_the_turn_and_leaves_the_question(fresh_db):
    uid = quick_user()
    with fake_provider(split_frames({"content": "Fixed the bug you asked about."}, {"tool_calls": [_call("c1", ASK)]},
                                    finish="tool_calls")) as provider:
        thread_id, run = run_async(run_turn(uid, "fix the login bug"))

    assert run["status"] == "completed"
    # Offered with search off too, and no second round after it.
    assert provider.bodies[0]["tools"][-1]["function"]["name"] == "ask_user"
    assert len(provider.bodies) == 1
    reply = chats.get_thread(uid, thread_id)["messages"][-1]
    assert reply["content"] == "Fixed the bug you asked about."
    trace = reply["tools"][-1]
    assert (trace["name"], trace["status"], trace["ends_turn"]) == ("ask_user", "done", True)
    assert trace["question"] == ASK["question"] and trace["options"] == ASK["options"]
    [row] = _questions(uid)
    assert row["question"] == ASK["question"] and json.loads(row["options"]) == ASK["options"]
    [item] = [i for i in assistant.board(uid)["needs"] if i["kind"] == "question"]
    assert item["public_id"] == thread_id and item["options"] == ASK["options"] and item["detail"] == ASK["question"]

    # The next turn supersedes it.
    thread = chats.get_thread(uid, thread_id)
    chat_store.start_turn(uid, thread_id, "Fix them too", thread["revision"], None)
    assert _questions(uid) == []


def test_ask_user_sharing_its_step_is_refused_and_the_turn_goes_on(fresh_db):
    uid = quick_user()
    pair = tool_call_frames([("c1", "ask_user", ASK), ("c2", "ask_user", ASK)])
    with fake_provider(pair, text_frames("Done.")) as provider:
        thread_id, run = run_async(run_turn(uid, "fix it"))

    assert run["status"] == "completed" and len(provider.bodies) == 2
    reply = chats.get_thread(uid, thread_id)["messages"][-1]
    assert all(t["status"] == "error" and t["kind"] == "not_alone" for t in reply["tools"])
    assert _questions(uid) == []
