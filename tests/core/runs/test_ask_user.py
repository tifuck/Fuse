"""A closing ask_user ends the turn on the spot and leaves the chat's one open
question (app/chat_questions.py); a call that shares its step is refused and
the turn goes on; the next turn removes the question."""
import json

from app import assistant, chat_store, chats, db
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames

from ._support import split_frames

ASK = {"question": "I also found two flaky tests. Fix them too?", "options": ["Fix them too", "Leave them"]}


def test_ask_user_says_which_argument_is_wrong():
    from app import chat_questions

    def check(*options, question="Fix them?"):
        return chat_questions.validate({"question": question, "options": list(options)})

    assert check("Different alias — I'll type it", "No") == ("Fix them?", ["Different alias — I'll type it", "No"])
    assert check("a" * 60, "No")[1] == ["a" * 60, "No"]
    assert check("a" * 61, "No", " ") == "option 1 is 61 characters; the limit is 60, option 3 is empty"
    assert "plain string, not an object" in check({"label": "Yes"}, {"label": "No"})
    assert check("Yes") == "options needs 2 to 4 answers, not 1"
    assert check("Yes", "No", question="q" * 201) == "question is 201 characters; the limit is 200"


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


def test_ask_user_without_text_takes_a_text_only_wrap_round(fresh_db):
    uid = quick_user()
    call_only = tool_call_frames([("c1", "ask_user", ASK)])
    with fake_provider(call_only, text_frames("Fixed the login bug; tests pass.")) as provider:
        thread_id, run = run_async(run_turn(uid, "fix the login bug"))

    assert run["status"] == "completed" and len(provider.bodies) == 2
    assert provider.bodies[1].get("tool_choice") == "none"
    tool_msg = next(m for m in provider.bodies[1]["messages"] if m.get("role") == "tool")
    assert "not replied" in tool_msg["content"]
    reply = chats.get_thread(uid, thread_id)["messages"][-1]
    assert reply["content"] == "Fixed the login bug; tests pass."
    trace = reply["tools"][-1]
    assert (trace["name"], trace["status"], trace["ends_turn"]) == ("ask_user", "done", True)
    [row] = _questions(uid)
    assert row["question"] == ASK["question"]


def test_ask_user_after_earlier_tool_with_no_final_text_still_requires_reply(fresh_db):
    uid = quick_user()
    first = split_frames({"content": "Checking."}, {"tool_calls": [
        {"index": 0, "id": "c0", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"identifier": "none"})}}
    ]}, finish="tool_calls")
    second = tool_call_frames([("c1", "ask_user", ASK)])
    with fake_provider(first, second, text_frames("Yes, they can be removed.")) as provider:
        thread_id, run = run_async(run_turn(uid, "can they be removed?"))

    assert run["status"] == "completed" and len(provider.bodies) == 3
    assert provider.bodies[2].get("tool_choice") == "none"
    reply = chats.get_thread(uid, thread_id)["messages"][-1]
    assert "Yes, they can be removed." in reply["content"]
    trace = reply["tools"][-1]
    assert (trace["name"], trace["status"], trace["ends_turn"]) == ("ask_user", "done", True)


def test_ask_user_retried_after_a_refusal_keeps_the_reply_already_written(fresh_db):
    uid = quick_user()
    bad = {"question": ASK["question"], "options": [{"label": "Yes"}, {"label": "No"}]}
    first = split_frames({"content": "Fixed the login bug."}, {"tool_calls": [_call("c0", bad)]}, finish="tool_calls")
    again = tool_call_frames([("c1", "ask_user", bad)])
    with fake_provider(first, again, tool_call_frames([("c2", "ask_user", ASK)])) as provider:
        thread_id, run = run_async(run_turn(uid, "fix the login bug"))

    assert run["status"] == "completed" and len(provider.bodies) == 3
    reply = chats.get_thread(uid, thread_id)["messages"][-1]
    assert reply["content"].strip() == "Fixed the login bug."
    assert [t["status"] for t in reply["tools"]] == ["error", "error", "done"] and reply["tools"][-1]["ends_turn"]
    [row] = _questions(uid)
    assert row["question"] == ASK["question"]


def test_ask_user_superseded_by_steer_does_not_end_turn(fresh_db, monkeypatch):
    uid = quick_user()
    calls = {"n": 0}
    real_close = chat_store.close_steer_window

    def close_once(run_id):
        calls["n"] += 1
        return False if calls["n"] == 1 else real_close(run_id)

    monkeypatch.setattr(chat_store, "close_steer_window", close_once)
    ask_with_text = split_frames({"content": "Fixed it."}, {"tool_calls": [_call("c1", ASK)]}, finish="tool_calls")
    with fake_provider(ask_with_text, text_frames("Continuing with your new note.")) as provider:
        thread_id, run = run_async(run_turn(uid, "fix it"))

    assert run["status"] == "completed" and len(provider.bodies) == 2
    tool_msg = next(m for m in provider.bodies[1]["messages"] if m.get("role") == "tool")
    assert "new message" in tool_msg["content"]
    reply = chats.get_thread(uid, thread_id)["messages"][-1]
    assert not reply["tools"][-1].get("ends_turn")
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


def test_ask_user_held_for_its_reply_and_overtaken_by_a_message_tells_the_model(fresh_db, monkeypatch):
    uid = quick_user()
    calls = {"n": 0}
    real_close = chat_store.close_steer_window

    def close_once(run_id):
        calls["n"] += 1
        return False if calls["n"] == 1 else real_close(run_id)

    monkeypatch.setattr(chat_store, "close_steer_window", close_once)
    call_only = tool_call_frames([("c1", "ask_user", ASK)])
    with fake_provider(call_only, text_frames("Fixed it."), text_frames("Continuing with your note.")) as provider:
        thread_id, run = run_async(run_turn(uid, "fix it"))

    assert run["status"] == "completed" and len(provider.bodies) == 3
    tool_msg = next(m for m in provider.bodies[2]["messages"] if m.get("role") == "tool")
    assert "new message" in tool_msg["content"]
    assert not chats.get_thread(uid, thread_id)["messages"][-1]["tools"][-1].get("ends_turn")
    assert _questions(uid) == []
