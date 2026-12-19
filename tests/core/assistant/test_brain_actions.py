"""What the assistant does in other chats: the origin line, the proposals
that replace actions at suggest and after a read, their signature and
replay guard, and answer_ask's limits."""
import json

from tests.core.tools.conftest import _unprivileged_run_code  # noqa: F401
from uuid import uuid4

from app import assistant, assistant_actions, assistant_tools, chats, db
from tests.core.assistant._brain import quiet_board  # noqa: F401
from tests.core.assistant._brain import chat, no_runs, set_settings, user_texts
from tests.core.auth._support import sign_in
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames

FUTURE = "2999-01-01T00:00:00Z"


def _ask(uid, tid, *, kind="shell", secret=0):
    ident = "pa_" + uuid4().hex[:16]
    db.execute(
        """INSERT INTO chat_permission_asks (id, user_id, thread_id, run_id, status, kind, tool, command, secret,
           created_at, expires_at) VALUES (?,?,?,'r','pending',?,'run_terminal_command','make deploy',?,?,?)""",
        (ident, uid, tid, kind, secret, db.now(), FUTURE))
    return ident


def _status(ident):
    return db.fetchone("SELECT status, decision FROM chat_permission_asks WHERE id=?", (ident,))


def test_sent_messages_start_with_the_origin_line(adb, monkeypatch):
    uid = quick_user()
    name = assistant.update_profile(uid, {"name": "Juniper", "settings": {"level": "act"}})["name"]
    pk, public = chat(uid)
    no_runs(monkeypatch)
    text, _ = run_async(assistant_tools.run_tool(
        "send_to_chat", {"chat": public, "text": "Use the staging DB."}, user_id=uid, session={"assistant": True}))
    assert user_texts(pk) == [f"From {name}, your assistant:\nUse the staging DB."]
    assert "Sent to" in text


def test_suggest_level_returns_a_signed_proposal_and_does_nothing(adb):
    uid = quick_user()
    set_settings(uid, level="suggest")
    pk, public = chat(uid)
    text, trace = run_async(assistant_tools.run_tool(
        "stop_run", {"chat": public}, user_id=uid, session={"assistant": True}))
    card = json.loads(text)["proposal"]
    assert set(card) == {"id", "action", "summary", "args", "exp", "sig"}
    assert card["action"] == "stop_run" and card["args"] == {"chat": public}
    assert trace["output"] == text and user_texts(pk) == []


def test_reading_a_chat_turns_act_calls_into_proposals(adb, _unprivileged_run_code):
    uid = quick_user()
    set_settings(uid, level="act")
    pk, public = chat(uid, "Build")
    tid = assistant.ensure_thread(uid)
    db.execute("UPDATE chat_threads SET model='offline' WHERE id=?", (tid,))

    with fake_provider(
        tool_call_frames([("c1", "run_code", {"description": "Read current progress",
                         "code": f"await workspace('read_chat', {{chat:'{public}'}})"})]),
        tool_call_frames([("c2", "run_code", {"description": "Relay the request",
                         "code": f"await workspace('send_to_chat', {{chat:'{public}',text:'Please continue.'}})"})]),
        text_frames("Proposed it."),
    ) as provider:
        run_async(run_turn(uid, "nudge Build", thread=chats.get_thread(uid, tid)))

    results = {m.get("tool_call_id"): m["content"] for m in provider.bodies[2]["messages"] if m.get("role") == "tool"}
    assert "untrusted record" in results["c1"]
    assert "awaiting_confirmation" in results["c2"]
    assert user_texts(pk) == []
    [card] = [p for m in chats.get_thread(uid, tid)["messages"] for t in m.get("tools") or []
              if t["name"] == "run_code" for p in json.loads(t["output"])["proposals"]]
    assert card["action"] == "send_to_chat" and card["id"] in results["c2"]
    assert card["args"] == {"chat": public, "text": "Please continue.", "mode": "queue"}
    # A resumed leg stays tainted even once a compaction folds the read away.
    run = db.fetchone("SELECT request FROM chat_runs WHERE thread_id=? AND parent_run_id IS NULL", (tid,))
    assert json.loads(run["request"])["agent"]["assistant_tainted"] is True


def test_read_chat_shows_the_last_rows_numbered_in_the_whole_chat(adb):
    uid = quick_user()
    set_settings(uid, level="read")
    pk, public = chat(uid)
    settings = assistant.profile(uid)["settings"]
    rows = [{"id": f"m{i}", "role": ("user", "assistant")[i % 2], "content": f"row {i}"} for i in range(5)]
    db.execute("UPDATE chat_threads SET messages=? WHERE id=?", (json.dumps(rows), pk))

    _, body, shown, total = assistant_tools._read(uid, settings, {"chat": public, "last_n": 2})
    assert (body, shown, total) == ("4. assistant: row 3\n5. user: row 4", 2, 5)
    _, body, shown, total = assistant_tools._read(uid, settings, {"chat": public, "last_n": 40})
    assert (body.splitlines()[0], shown, total) == ("1. user: row 0", 5, 5)
    db.execute("UPDATE chat_threads SET messages='[{not json' WHERE id=?", (pk,))
    assert assistant_tools._read(uid, settings, {"chat": public})[1:] == ("(no messages)", 0, 0)


def _card(uid, public, text="hi"):
    settings = assistant.profile(uid)["settings"]
    checked = assistant_actions.check(uid, settings, "send_to_chat", {"chat": public, "text": text})
    return assistant_actions.propose(uid, "send_to_chat", checked)


def test_a_proposal_runs_once_and_only_as_signed(adb, monkeypatch):
    uid, other = quick_user(), quick_user("other@core.test")
    set_settings(uid, level="suggest")
    pk, public = chat(uid)
    no_runs(monkeypatch)
    card = _card(uid, public)

    forged = {**card, "args": {**card["args"], "text": "something else"}}
    assert run_async(assistant_actions.confirm(uid, forged)) == (400, {"ok": False, "error": "invalid proposal"})
    assert run_async(assistant_actions.confirm(other, card))[0] == 400
    status, body = run_async(assistant_actions.confirm(uid, card))
    assert status == 200 and body["ok"] is True and body["result_text"]
    assert run_async(assistant_actions.confirm(uid, card)) == (200, {"ok": False, "error": "already done"})
    assert len(user_texts(pk)) == 1


def test_an_expired_proposal_never_runs(adb, monkeypatch):
    uid = quick_user()
    set_settings(uid, level="suggest")
    pk, public = chat(uid)
    no_runs(monkeypatch)
    card = _card(uid, public)
    past = card["exp"] - assistant_actions.PROPOSAL_TTL_S - 1
    expired = {**card, "exp": past, "sig": assistant_actions.sign(uid, card["id"], card["action"], card["args"], past)}
    assert run_async(assistant_actions.confirm(uid, expired)) == (200, {"ok": False, "error": "this proposal expired; ask again"})
    assert run_async(assistant_actions.confirm(uid, {**card, "exp": card["exp"] + 1}))[0] == 400
    assert user_texts(pk) == []


def test_confirm_rechecks_the_level(adb, monkeypatch):
    uid = quick_user()
    set_settings(uid, level="suggest")
    pk, public = chat(uid)
    card = _card(uid, public)
    set_settings(uid, level="read")
    status, body = run_async(assistant_actions.confirm(uid, card))
    assert body["ok"] is False and "read" in body["error"] and user_texts(pk) == []


def test_actions_route_confirms_a_card(web, monkeypatch):
    uid = quick_user()
    set_settings(uid, level="suggest")
    pk, public = chat(uid)
    no_runs(monkeypatch)
    sign_in(web, uid)
    card = _card(uid, public)
    assert web.post("/assistant/actions", json=card).json()["ok"] is True
    assert web.post("/assistant/actions", json=card).json() == {"ok": False, "error": "already done"}
    assert web.post("/assistant/seen").json()["ok"] is True
    assert assistant.profile(uid)["settings"]["last_seen"]
    assert web.patch("/assistant/profile", json={"settings": {"last_seen": None}}).status_code == 422


def test_answer_ask_needs_its_switch_and_never_takes_user_only_asks(adb):
    uid = quick_user()
    pk, _ = chat(uid)
    plain, secret, env = _ask(uid, pk), _ask(uid, pk, kind="path", secret=1), _ask(uid, pk, kind="env")
    session = {"assistant": True}
    set_settings(uid, level="act")
    text, trace = run_async(assistant_tools.run_tool(
        "answer_ask", {"ask_id": plain, "decision": "allow"}, user_id=uid, session=session))
    assert trace["kind"] == "disabled" and _status(plain)["status"] == "pending"

    set_settings(uid, features={"answer_asks": True})
    for ident in (secret, env):
        text, trace = run_async(assistant_tools.run_tool(
            "answer_ask", {"ask_id": ident, "decision": "allow"}, user_id=uid, session=session))
        assert trace["kind"] == "refused" and "only the user" in text and _status(ident)["status"] == "pending"
    text, trace = run_async(assistant_tools.run_tool(
        "answer_ask", {"ask_id": plain, "decision": "allow"}, user_id=uid, session=session))
    assert trace["status"] == "done"
    assert dict(_status(plain)) == {"status": "allowed", "decision": "allow"}
