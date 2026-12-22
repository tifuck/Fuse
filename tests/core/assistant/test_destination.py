"""A handoff stays bound to the reviewed chat, workspace, objective and turn."""
import json

import pytest

from app import assistant, assistant_actions as actions, chat_queue, chat_run_state as runs, chat_runs, chat_threads, chats, db
from tests.core.assistant._brain import chat, no_runs, quiet_board, set_settings, user_texts  # noqa: F401
from tests.core.features._support import make_host, make_project
from tests.core.helpers import quick_user, run_async


@pytest.fixture
def uid(adb, monkeypatch):
    owner = quick_user()
    assistant.update_profile(owner, {"model": "offline", "settings": {"level": "suggest"}})
    no_runs(monkeypatch)
    return owner


def _card(uid, action="send_to_chat", **args):
    checked = actions.check(uid, assistant.profile(uid)["settings"], action, args)
    return actions.propose(uid, action, checked, origin=assistant.ensure_thread(uid))


def _confirm(uid, card):
    return run_async(actions.confirm(uid, card))[1]


def test_duplicate_titles_cannot_cross_projects(uid):
    host = make_host(uid)
    roblox, minecraft = (make_project(uid, host, name) for name in ("Roblox", "Minecraft"))
    left, right = (chat(uid, "Build", kind="project", host_id=host, project_id=pid) for pid in (roblox, minecraft))
    for project in (str(roblox), "", None):
        with pytest.raises(actions.ActionError, match="project"):
            _card(uid, chat=right[1], project=project, text="Check")
    card = _card(uid, chat=left[1], project=str(roblox), text="Check")
    destination = {"project": "Roblox", "host": "box", "path": "/srv/Roblox", "chat": "Build"}
    assert card["args"]["destination"] == destination and "Roblox" in card["summary"]
    assert _card(uid, "start_chat", project=roblox, text="Check")["args"]["destination"] == {**destination, "chat": ""}
    assert "host.invalid" not in json.dumps(card)
    forged = {**card["args"], "destination": {**destination, "project": "Minecraft"}}
    assert not _confirm(uid, {**card, "args": forged})["ok"]
    assert _confirm(uid, card)["ok"]
    assert user_texts(left[0])[0].endswith("\nCheck") and not user_texts(right[0])


def test_standalone_destination_and_unavailable_chat(uid):
    tid, public = chat(uid, "Build")
    plain = {"project": "", "host": "", "path": "", "chat": ""}
    assert _card(uid, "start_chat", text="Check")["args"]["destination"] == plain
    assert _card(uid, project="", chat=public, text="Check")["args"]["destination"] == {**plain, "chat": "Build"}
    host = make_host(uid)
    pid = make_project(uid, host)
    with pytest.raises(actions.ActionError, match="project"):
        _card(uid, project=pid, chat=public, text="Check")
    chat_threads.move_thread_to_project(uid, tid, host, pid)
    db.execute("UPDATE user_hosts SET disabled=1 WHERE id=?", (host,))
    with pytest.raises(actions.ActionError, match="unavailable"):
        _card(uid, chat=public, text="Check")
    db.execute("UPDATE chat_threads SET archived=1 WHERE id=?", (tid,))
    with pytest.raises(actions.ActionError, match="archived"):
        _card(uid, chat=public, text="Check")


@pytest.mark.parametrize("new", [False, True])
def test_project_change_after_preflight_cannot_admit_work(uid, monkeypatch, new):
    host = make_host(uid)
    pid = make_project(uid, host)
    if new:
        card = _card(uid, "start_chat", project=pid, text="Check")
        module, method = runs, "start_turn"
    else:
        _, public = chat(uid, kind="project", host_id=host, project_id=pid)
        card = _card(uid, chat=public, text="Check")
        module, method = chat_queue, "put"
    admit = getattr(module, method)

    def change_path(*args, **kwargs):
        db.execute("UPDATE user_projects SET remote_path='/srv/other' WHERE id=?", (pid,))
        return admit(*args, **kwargs)

    monkeypatch.setattr(module, method, change_path)
    assert "changed" in _confirm(uid, card)["error"]
    assert not db.fetchone("SELECT 1 FROM chat_runs WHERE user_id=?", (uid,))
    assert not db.fetchone("SELECT 1 FROM chat_queue WHERE user_id=?", (uid,))


def _tamper(tid, item, **edits):
    body = {key: value for key, value in {**item, **edits}.items() if key != "id"}
    db.execute("UPDATE chat_queue SET body=? WHERE thread_id=? AND id=?", (json.dumps(body), tid, item["id"]))


@pytest.mark.parametrize("change", ["project", "path", "reach", "objective", "origin", "options", "after_selection"])
def test_delayed_and_held_handoff_recheck_the_original_request(uid, monkeypatch, change):
    host = make_host(uid)
    pid = make_project(uid, host, "Roblox")
    tid, public = chat(uid, kind="project", host_id=host, project_id=pid)
    root = runs.start_turn(uid, tid, "first", None, None)["run"]
    card = _card(uid, chat=public, text="Check")
    assert _confirm(uid, card)["ok"]
    runs.finish_run(root["id"], {"content": "done"}, "completed")
    item = chat_queue.next_item(uid, tid)
    if change == "project":
        chat_threads.move_thread_to_project(uid, tid, host, make_project(uid, host, "Minecraft"))
    elif change == "path":
        db.execute("UPDATE user_projects SET remote_path='/srv/other' WHERE id=?", (pid,))
    elif change == "reach":
        set_settings(uid, projects={str(pid): "read"})
    elif change == "after_selection":
        select = chat_queue.next_item

        def replace(*args):
            selected = select(*args)
            _tamper(tid, item, text="changed")
            return selected

        monkeypatch.setattr(chat_queue, "next_item", replace)
    else:
        edits = {"objective": {"text": item["text"] + " again"}, "origin": {"text": "Other:\nCheck"}, "options": {"tools": []}}
        _tamper(tid, item, **edits[change])
    with pytest.raises(chats.ChatValidationError):
        run_async(chat_runs.start_queued(uid, tid))
    with pytest.raises(actions.ActionError):
        actions.release_held(uid, card["id"])
    assert db.fetchone("SELECT held FROM chat_queue WHERE thread_id=? AND id=?", (tid, item["id"]))["held"]
    assert user_texts(tid) == ["first"]


def test_unconfirmed_queue_still_requires_act_when_it_drains(uid):
    tid, public = chat(uid)
    root = runs.start_turn(uid, tid, "first", None, None)["run"]
    checked = actions.check(uid, set_settings(uid, level="act"), "send_to_chat", {"chat": public, "text": "Check"})
    run_async(actions.execute(uid, "send_to_chat", checked["args"]))
    set_settings(uid, level="suggest")
    runs.finish_run(root["id"], {"content": "done"}, "completed")
    with pytest.raises(chats.ChatValidationError, match="access changed"):
        run_async(chat_runs.start_queued(uid, tid))
    assert user_texts(tid) == ["first"]


@pytest.mark.parametrize("successor", [False, True])
def test_steer_cannot_turn_into_a_queue_or_land_in_a_successor(uid, monkeypatch, successor):
    tid, public = chat(uid)
    root = runs.start_turn(uid, tid, "first", None, None)["run"]
    card = _card(uid, chat=public, mode="steer", text="Correct it")
    assert card["args"]["run_id"] == root["id"]
    steer = runs.steer_turn

    def finish_before_admission(*args, **kwargs):
        runs.finish_run(root["id"], {"content": "done"}, "completed")
        if successor:
            runs.start_turn(uid, tid, "next", None, None)
        return steer(*args, **kwargs)

    monkeypatch.setattr(runs, "steer_turn", finish_before_admission)
    assert not _confirm(uid, card)["ok"]
    assert not chat_queue.next_item(uid, tid)
    assert user_texts(tid) == (["first", "next"] if successor else ["first"])


@pytest.mark.parametrize("action,extra,expected", [
    ("start_chat", {}, True), ("follow_chat", {}, True), ("create_project", {"text": "Check"}, True),
    ("create_project", {}, False), ("send_to_chat", {}, True), ("send_to_chat", {"mode": "steer"}, False),
    ("send_to_chat", {"mode": "steer", "delivery": "await"}, True), ("start_chat", {"delivery": "background"}, False),
])
def test_explicit_summary_is_recorded_in_the_claim_before_dispatch(uid, monkeypatch, action, extra, expected):
    tid, public = chat(uid)
    runs.start_turn(uid, tid, "first", None, None)
    args = {"start_chat": {"text": "Check"}, "send_to_chat": {"chat": public, "text": "Check"},
            "follow_chat": {"chat": public}, "create_project": {"machine": make_host(uid), "name": "Demo", "path": "/srv/demo"}}
    card = _card(uid, action, **{**args[action], **extra})
    observed = []

    async def dispatch(*args, **kwargs):
        row = db.fetchone("SELECT result FROM chat_commands WHERE user_id=? AND command_id=?", (uid, "assistant-action:" + card["id"]))
        observed.append(json.loads(row["result"]).get("delegation", {}).get("summarize"))
        return "accepted"

    monkeypatch.setattr(actions, "_execute", dispatch)
    assert _confirm(uid, {"proposal": card, "summarize": True})["ok"]
    assert observed == [True if expected else None]


def test_legacy_confirmation_does_not_request_a_summary(uid):
    _, public = chat(uid)
    card = _card(uid, chat=public, text="Check")
    assert _confirm(uid, {**card, "summarize": True})["ok"]
    row = db.fetchone("SELECT result FROM chat_commands WHERE user_id=? AND command_id=?", (uid, "assistant-action:" + card["id"]))
    assert "summarize" not in json.loads(row["result"])["delegation"]
