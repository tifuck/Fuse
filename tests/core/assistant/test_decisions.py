"""Dismissal is an acknowledgement, never a synthetic answer or worker turn."""
import json
from types import SimpleNamespace

import pytest

from app import (assistant, assistant_actions, assistant_agents, assistant_attention, assistant_brain,
                 assistant_decisions, chat_questions, chat_runs, chat_store, chats, db, notices)
from tests.core.assistant._brain import chat, project_chat, quiet_board, set_settings  # noqa: F401
from tests.core.assistant.test_attention import _reply
from tests.core.assistant.test_board import _asked, _run, _schedule
from tests.core.auth._support import sign_in
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames
from tests.core.tools.conftest import _unprivileged_run_code  # noqa: F401


def _turn(uid, request, code):
    tid = assistant.ensure_thread(uid)
    db.execute("UPDATE chat_threads SET model='offline' WHERE id=?", (tid,))
    call = {"description": "Check the pending decision", "code": code}
    with fake_provider(tool_call_frames([("c1", "run_code", call)]), text_frames("Checked.")) as provider:
        _, run = run_async(run_turn(uid, request, thread=chats.get_thread(uid, tid)))
    assert run["status"] == "completed"
    result = next(m["content"] for m in reversed(provider.bodies[-1]["messages"]) if m["role"] == "tool")
    trace = run["message"]["tools"][0]
    return result, json.loads(trace["output"]), provider.bodies[0]


def test_dismiss_question_in_code_mode_is_not_a_reply(adb):
    uid = quick_user()
    settings = set_settings(uid, level="act")
    tid, public = chat(uid, "Which model?", messages=[{"role": "assistant", "content": "Choose a model"}])
    _asked(uid, tid)
    db.execute("UPDATE chat_threads SET unread=1 WHERE id=?", (tid,))
    [item] = assistant.board(uid)["needs"]
    result, cards, body = _turn(uid, "Not interested. Can you dismiss it?",
                                f"await workspace('dismiss_item', {{ack:'{item['ack']}'}})")
    assert f"dismiss={item['ack']}" in body["messages"][-1]["content"]
    assert "executed" in result and not cards["proposals"] and "No message" in cards["receipts"][0]
    assert cards["debug"][0]["operation"] == "dismiss_item" and cards["debug"][0]["status"] == "executed"
    assert not assistant.board(uid)["needs"] and not assistant.entry(uid)["board"]["needs"]
    assert not assistant_attention.search_chats(uid, settings, {})["matches"]
    assert not db.fetchone("SELECT 1 FROM chat_runs WHERE thread_id=?", (tid,))
    assert not db.fetchone("SELECT 1 FROM chat_queue WHERE thread_id=?", (tid,))
    [original] = chats.get_thread(uid, public)["messages"]
    assert original["content"] == "Choose a model"


def test_source_question_disappears_on_all_devices_but_original_turn_remains(web):
    uid = quick_user()
    sign_in(web, uid)
    tid, public = chat(uid)
    args = {"question": "Try a different model?", "options": ["Yes", "No"]}
    trace = {"name": "ask_user", "status": "done", "ends_turn": True, **args}
    root = chat_store.start_turn(uid, public, "Compare models", 0, None)["run"]
    chat_store.finish_run(root["id"], {"content": "Benchmarks complete.", "tools": [trace]}, "completed")
    before = chats.get_thread(uid, tid)
    message = before["messages"][-1]
    with db.tx() as conn:
        chat_questions.settle(conn, uid, tid, message)
    [item] = assistant.board(uid)["needs"]
    assert item["kind"] == "question"
    cursor = chat_store.cursor(uid)
    assert web.post("/assistant/acks", json={"ack": item["ack"]}).status_code == 200
    after = chats.get_thread(uid, tid)
    assert after["dismissed_question"] == message["id"]
    assert after["messages"] == before["messages"]
    assert any(e["type"] == "assistant.dismissed" and e["thread_id"] == public and
               e["payload"]["message_id"] == message["id"] for e in chat_store.events_after(uid, cursor))
    assert not assistant.board(uid)["needs"]


def test_dismissal_cannot_be_substituted_with_sending_a_message(adb):
    uid = quick_user()
    set_settings(uid, level="act")
    tid, public = chat(uid)
    _asked(uid, tid)
    result, cards, _ = _turn(uid, "I don't care about that decision. Can you dismiss it?",
                              f"await workspace('send_to_chat', {{chat:'{public}', text:'Stop here.'}})")
    assert "dismiss_item" in result and not cards["proposals"]
    assert not chats.get_thread(uid, public)["messages"] and assistant.board(uid)["needs"]


def test_question_confirmation_rechecks_identity_and_reach(web):
    uid = quick_user()
    sign_in(web, uid)
    pid, tid, _ = project_chat(uid)
    _asked(uid, tid)
    settings = set_settings(uid, level="off", projects={str(pid): "suggest"})
    [item] = assistant.board(uid)["needs"]
    checked = assistant_actions.check(uid, settings, "dismiss_item", {"ack": item["ack"]})
    proposal = assistant_actions.propose(uid, "dismiss_item", checked)
    set_settings(uid, projects={str(pid): "read"})
    assert not run_async(assistant_actions.confirm(uid, proposal))[1]["ok"]
    set_settings(uid, projects={str(pid): "suggest"})
    db.execute("UPDATE chat_questions SET message_id='replacement' WHERE thread_id=?", (tid,))
    assert not run_async(assistant_actions.confirm(uid, proposal))[1]["ok"]
    assert web.post("/assistant/acks", json={"ack": item["ack"]}).status_code == 409
    [replacement] = assistant.board(uid)["needs"]
    assert replacement["ack"] != item["ack"]
    assert web.post("/assistant/acks", json={"ack": replacement["ack"]}).status_code == 200
    assert not assistant.board(uid)["needs"]


@pytest.mark.parametrize("surface", ["notice", "board", "before_notice"])
def test_provider_limit_is_one_dismissible_failure(adb, surface):
    uid = quick_user()
    tid, _ = chat(uid, "Build")
    rid = _run(uid, tid, "failed", "2026-12-12T10:00:00Z")
    output = SimpleNamespace(error_kind="usage_exhausted", message={"error": "Weekly limit reached"})
    db.execute("UPDATE chat_runs SET message=? WHERE id=?", (json.dumps(output.message), rid))
    db.execute("UPDATE chat_threads SET unread=1 WHERE id=?", (tid,))
    if surface != "before_notice":
        chat_runs._limit_notice(uid, tid, rid, "failed", output)
    [failure] = assistant.board(uid)["needs"]
    assert failure["kind"] == "failed"
    if surface == "notice":
        assert notices.dismiss(uid, notices.list_open(uid)[0]["id"])
    else:
        assistant.acknowledge(uid, failure["ack"])
    chat_runs._limit_notice(uid, tid, rid, "failed", output)
    assert not notices.list_open(uid) and not assistant.board(uid)["needs"]
    assert not assistant_attention.search_chats(uid, assistant.default_settings(), {})["matches"]
    assert json.loads(db.fetchone("SELECT message FROM chat_runs WHERE id=?", (rid,))["message"]) == output.message
    new = _run(uid, tid, "failed", "2026-12-12T10:02:00Z")
    chat_runs._limit_notice(uid, tid, new, "failed", output)
    assert assistant.board(uid)["needs"][0]["ref"] == new and notices.list_open(uid)


def test_dismiss_followup_and_failed_schedule_without_starting_work(adb):
    uid = quick_user()
    settings = set_settings(uid, level="act")
    tid, _ = chat(uid)
    _reply(uid, tid, content="Next step: verify staging")
    _schedule(uid, "Nightly", "failed", "2026-12-12T10:00:00Z")
    needs = assistant.board(uid)["needs"]
    assert {i["kind"] for i in needs} == {"followup", "schedule"}
    for item in needs:
        checked = assistant_actions.check(uid, settings, "dismiss_item", {"ack": item["ack"]})
        run_async(assistant_actions.execute(uid, "dismiss_item", checked["args"]))
    assert not assistant.board(uid)["needs"]
    assert db.fetchone("SELECT enabled FROM chat_schedules WHERE user_id=?", (uid,))["enabled"]


def test_decline_reaches_next_prompt_without_waking_a_model(web):
    uid = quick_user()
    sign_in(web, uid)
    set_settings(uid, level="suggest")
    _, target = chat(uid)
    _, cards, _ = _turn(uid, "Propose a check", f"await workspace('send_to_chat', {{chat:'{target}',text:'Verify'}})")
    [proposal] = cards["proposals"]
    assert web.post("/assistant/receipts", json={"proposal": proposal}).json()["ok"]
    assert web.get("/assistant/receipts").json()["receipts"][proposal["id"]]["state"] == "dismissed"
    assert db.fetchone("SELECT COUNT(*) AS n FROM chat_runs WHERE user_id=?", (uid,))["n"] == 1
    context = assistant_brain.turn_context(uid, [])
    assert "Declined proposal: send_to_chat" in context["digest"] and proposal["id"] in context["digest"]
    assert proposal["sig"] not in context["digest"] and "Verify" not in context["digest"]
    assert not run_async(assistant_actions.confirm(uid, proposal))[1]["ok"]


def test_assistant_question_and_error_acknowledgements_have_no_reply(web):
    uid = quick_user()
    sign_in(web, uid)
    tid = assistant.ensure_thread(uid)
    args = {"question": "Keep checking?", "options": ["Yes", "No"]}
    rid = _reply(uid, tid, content="Your choice.", tools=[{"name": "ask_user", "output": json.dumps(args)}])
    question = "assistant-question:" + db.fetchone("SELECT message_id FROM chat_runs WHERE id=?", (rid,))["message_id"]
    assert assistant_decisions.previous_item(uid)["ack"] == question
    assert web.post("/assistant/acks", json={"ack": question}).status_code == 200
    assert not assistant_decisions.previous_item(uid)
    assert "dismissed, not answered" in assistant_brain.turn_context(uid, [])["digest"]
    rid = _run(uid, tid, "failed", "2999-01-01T00:00:00Z")
    error = "assistant-error:" + db.fetchone("SELECT message_id FROM chat_runs WHERE id=?", (rid,))["message_id"]
    assert web.post("/assistant/acks", json={"ack": error}).status_code == 200
    receipts = web.get("/assistant/receipts").json()["receipts"]
    assert all(receipts[k]["state"] == "dismissed" for k in (question, error))
    assert db.fetchone("SELECT COUNT(*) AS n FROM chat_runs WHERE user_id=?", (uid,))["n"] == 2
    sign_in(web, quick_user("other@core.test"))
    assert web.post("/assistant/acks", json={"ack": question}).status_code == 409
    assert web.get("/assistant/receipts").json()["receipts"] == {}


def test_assistant_saves_preferences_only_if_enabled_and_never_leaks_body_in_trace(adb, monkeypatch):
    from app import memory
    from app.config import settings

    uid = quick_user()
    chats.set_user_context(uid, memory=True)
    monkeypatch.setattr(settings, "memory_enabled", True)
    code = "await workspace('remember',{name:'reply-format',type:'user',description:'Formatting',body:'Short paragraphs.'})"
    _, _, first = _turn(uid, "Remember my format", code)
    assert "When to save" in first["messages"][0]["content"]
    assert memory.read(uid, ["reply-format"])[0][0]["body"] == "Short paragraphs."
    result, cards, _ = _turn(uid, "What is my preferred format?", "await workspace('recall',{names:['reply-format']})")
    assert "Short paragraphs." in result and "Short paragraphs." not in json.dumps(cards)
    set_settings(uid, features={"memory": False})
    result, _, body = _turn(uid, "Read personal notes", "await workspace('recall',{})")
    assert "unavailable" in result and "Memory index" not in body["messages"][0]["content"]


def test_nested_agent_directory_read_and_live_followup_in_database(adb):
    uid = quick_user()
    settings = set_settings(uid, level="act")
    tid, public = chat(uid)
    root = chat_store.start_turn(uid, public, "go", 0, None)["run"]
    child = chat_store.start_child_run(user_id=uid, thread_id=tid, parent_run_id=root["id"], prompt="Check",
                                       description="Review", allow_nested_spawn=True)
    leaf = chat_store.start_child_run(user_id=uid, thread_id=tid, parent_run_id=child["id"], prompt="Inspect coverage",
                                      description="Tests", allow_nested_spawn=True)
    directory = assistant_agents.list_agents(uid, settings, {"chat": public})
    assert {item["agent"] for item in directory["agents"]} == {child["id"], leaf["id"]}
    from app import chat_children

    assert not chat_children.queue_followup(leaf["id"], "Check", expected=(uid, tid, child["id"], root["id"], "stale"))
    args = {"chat": public, "agent": leaf["id"]}
    history = assistant_agents.read_agent(uid, settings, args)
    assert history["depth"] == 2 and history["parent"] == child["id"]
    assert history["history"][0]["text"] == "Inspect coverage"
    _, cards, _ = _turn(uid, "Ask the tests agent to check", f'''const target = {json.dumps(args)};
        await workspace('read_agent', target);
        await workspace('send_to_agent', {{...target, text:'Verify the result.'}})''')
    [proposal] = cards["proposals"]
    assert cards["debug"][0]["operation"] == "read_agent" and leaf["id"] in cards["debug"][0]["source"]
    assert "Inspect coverage" not in json.dumps(cards["debug"])
    assert run_async(assistant_actions.confirm(uid, proposal))[1]["ok"]
    assert not run_async(assistant_actions.confirm(uid, proposal))[1]["ok"]
    req = json.loads(db.fetchone("SELECT request FROM chat_runs WHERE id=?", (leaf["id"],))["request"])
    [message] = req["agent"]["pending_followups"]
    assert message["text"].endswith("your assistant:\nVerify the result.") and not message.get("user")
