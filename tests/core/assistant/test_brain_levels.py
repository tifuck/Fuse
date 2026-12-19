"""The assistant's reach: tools above the level are not offered, every call
checks the level again for its own target, a project override decides for
chats in that project, and its thread's prompt carries the behaviour rules
and the level."""
import json

from app import assistant, assistant_brain, assistant_tools, chats, db
from tests.core.assistant._brain import quiet_board  # noqa: F401
from tests.core.assistant._brain import chat, no_runs, project_chat, set_settings, user_texts
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames

SEE = ["list_work", "find_chat"]
ACT = ["send_to_chat", "start_chat", "stop_run", "resume_run"]
ANY = ["ask_user", "recall_conversation"]


def test_tools_offered_follow_the_level():
    base = assistant.default_settings()
    offered = {level: assistant_tools.offered({**base, "level": level}) for level in assistant.LEVELS}
    assert offered["off"] == ANY
    assert offered["see"] == [*SEE, *ANY]
    assert offered["read"] == [*SEE, "read_chat", *ANY]
    assert offered["suggest"] == offered["act"] == [*SEE, "read_chat", *ACT, *ANY]
    switched = {**base, "level": "act", "features": {**base["features"], "answer_asks": True}}
    assert "answer_ask" in assistant_tools.offered(switched)


def test_a_call_rechecks_the_level_it_was_offered_at(adb):
    uid = quick_user()
    _, public = chat(uid)
    set_settings(uid, level="read")
    text, trace = run_async(assistant_tools.run_tool(
        "send_to_chat", {"chat": public, "text": "go"}, user_id=uid, session={"assistant": True}))
    assert trace["status"] == "error" and trace["kind"] == "disabled" and "read" in text


def test_a_project_override_decides_for_its_chats(adb, monkeypatch):
    uid = quick_user()
    project, in_pk, in_public = project_chat(uid)
    out_pk, out_public = chat(uid, "outside")
    settings = set_settings(uid, level="see", projects={str(project): "act"})
    assert "send_to_chat" in assistant_tools.offered(settings)
    no_runs(monkeypatch)
    session = {"assistant": True}

    text, trace = run_async(assistant_tools.run_tool(
        "send_to_chat", {"chat": out_public, "text": "go"}, user_id=uid, session=session))
    assert trace["kind"] == "refused" and "is see" in text
    text, trace = run_async(assistant_tools.run_tool(
        "send_to_chat", {"chat": in_public, "text": "go"}, user_id=uid, session=session))
    assert trace["status"] == "done" and "proposal" not in text
    assert user_texts(in_pk)[-1].endswith("\ngo") and user_texts(out_pk) == []

    set_settings(uid, projects={str(project): "off"})
    board_text, _ = run_async(assistant_tools.run_tool("list_work", {}, user_id=uid, session=session))
    assert in_public not in board_text


def test_ask_user_names_only_chats_within_reach(adb):
    uid = quick_user()
    _, public = chat(uid)
    args = {"question": "Ship it?", "options": ["Yes", "No"], "chat": public}
    set_settings(uid, level="off")
    text, trace = run_async(assistant_tools.run_tool("ask_user", args, user_id=uid, session={"assistant": True}))
    assert trace["status"] == "error" and "no chat" in text
    set_settings(uid, level="see")
    text, trace = run_async(assistant_tools.run_tool("ask_user", args, user_id=uid, session={"assistant": True}))
    assert json.loads(trace["output"])["chat"] == public


def test_prompt_section_states_the_rules_involvement_and_level():
    profile = {"name": "Pip", "settings": {**assistant.default_settings(), "level": "suggest", "involvement": "urgent"}}
    prompt = assistant_brain.prompt_section(profile)
    assert prompt.startswith("You are Pip, the user's personal assistant")
    for rule in ("relay and a steward", "Surface only what matters", "Batch:", "one-tap answers",
                 "Never invent the user's intent", "Never widen access", "Never approve your own proposals",
                 "Involvement: urgent", "Your reach", "suggest: you can also draft"):
        assert rule in prompt


def test_a_turn_gets_the_assistant_prompt_tools_and_board(adb):
    uid = quick_user()
    set_settings(uid, level="see")
    _, target = chat(uid, "Deploy fix")
    db.execute("UPDATE chat_threads SET unread=1 WHERE public_id=?", (target,))
    tid = assistant.ensure_thread(uid)
    db.execute("UPDATE chat_threads SET model='offline' WHERE id=?", (tid,))

    with fake_provider(text_frames("Nothing urgent.")) as provider:
        run_async(run_turn(uid, "anything for me?", thread=chats.get_thread(uid, tid)))

    body = provider.bodies[0]
    system = body["messages"][0]["content"]
    assert "the user's personal assistant" in system and "see: you can list chats" in system
    names = {tool["function"]["name"] for tool in body.get("tools") or []}
    assert names == {"run_code", "ask_user"}
    bridge = next(t["function"] for t in body["tools"] if t["function"]["name"] == "run_code")
    assert {s.split()[0] for s in bridge["description"].splitlines()[1:]} == {
        "list_work", "find_chat", "machines", "recall_conversation"}
    assert body["parallel_tool_calls"] is False
    tail = body["messages"][-1]["content"]
    assert "Board: 1 waiting on the user" in tail and target in tail
    assert "Board:" not in system
