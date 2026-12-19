"""Machine and project changes always go through a signed, single-use card."""
from unittest.mock import AsyncMock, Mock

import pytest

from app import assistant, assistant_actions as actions, assistant_management as management
from app import chat_run_state, chat_threads, db, hosts
from tests.core.assistant._brain import quiet_board  # noqa: F401
from tests.core.assistant._brain import chat, no_runs, project_chat, set_settings, user_texts
from tests.core.features._support import make_host, make_project
from tests.core.helpers import quick_user, run_async


def _card(uid, action, **args):
    checked = actions.check(uid, assistant.profile(uid)["settings"], action, args)
    if action in management.ACTIONS:
        assert checked["level"] == "suggest"
    return actions.propose(uid, action, checked)


def _confirm(uid, card):
    return run_async(actions.confirm(uid, card))[1]


def test_machine_inventory_is_scoped_and_minimal(adb):
    uid, other = quick_user(), quick_user("other@core.test")
    hid, foreign = make_host(uid), make_host(other)
    assert management.machines(uid, set_settings(uid, level="off")) == []
    settings = set_settings(uid, level="act")
    assert management.machines(uid, settings) == [{"id": hid, "alias": "box", "kind": "agent", "enabled": True}]
    with pytest.raises(actions.ActionError):
        _card(uid, "create_project", machine=foreign, name="app", path="/srv/app")
    with pytest.raises(actions.ActionError):
        _card(uid, "set_machine_enabled", machine=foreign, enabled=False)


def test_project_creation_is_signed_and_does_not_start_an_unrequested_chat(adb):
    uid = quick_user()
    hid = make_host(uid)
    set_settings(uid, level="act")
    card = _card(uid, "create_project", machine="box", name="app", path="/srv/app")
    assert card["args"]["machine"] == hid and "/srv/app" in card["summary"]
    with pytest.raises(actions.ActionError, match="confirmation"):
        run_async(actions.execute(uid, card["action"], card["args"]))
    tampered = {**card, "args": {**card["args"], "path": "/srv/other"}}
    assert not _confirm(uid, tampered)["ok"]
    assert not db.fetchone("SELECT 1 FROM user_projects WHERE user_id=?", (uid,))
    result = _confirm(uid, card)
    assert result["ok"]
    assert actions.receipts(uid) == {card["id"]: {"state": "done", "text": result["result_text"]}}
    assert not actions.dismiss(uid, card)["ok"] and not _confirm(uid, card)["ok"]
    [project] = db.fetchall("SELECT host_id, remote_path FROM user_projects WHERE user_id=?", (uid,))
    assert project["host_id"] == hid and project["remote_path"] == "/srv/app"
    assert not db.fetchone("SELECT 1 FROM chat_threads WHERE project_id IS NOT NULL AND user_id=?", (uid,))


def test_project_objective_retries_in_the_same_chat_without_inheriting_bypass(adb, monkeypatch):
    uid = quick_user()
    hid = make_host(uid)
    assistant.update_profile(uid, {"model": "offline", "name": "Juniper", "settings": {"level": "act"}})
    hosts.set_settings(uid, default_project_permissions="bypass")
    no_runs(monkeypatch)
    text = "Inspect the project.\nReport dependencies and propose a migration plan before editing."
    card = _card(uid, "create_project", machine=hid, name="app", path="/srv/app", text=text)
    assert text in card["summary"]
    with monkeypatch.context() as patch:
        patch.setattr(chat_run_state, "start_turn", Mock(side_effect=RuntimeError("busy")))
        assert not _confirm(uid, card)["ok"]
    assert actions.receipts(uid) == {}
    assert _confirm(uid, card)["ok"]
    [project] = db.fetchall("SELECT id FROM user_projects WHERE user_id=?", (uid,))
    [row] = db.fetchall("""SELECT id, host_id, project_id, bypass_permissions, auto_permissions FROM chat_threads
                          WHERE user_id=? AND kind='project'""", (uid,))
    assert row["host_id"] == hid and row["project_id"] == project["id"]
    assert not row["bypass_permissions"] and not row["auto_permissions"]
    assert user_texts(row["id"]) == [f"From Juniper, your assistant:\n{text}"]


def test_unsafe_paths_and_restricted_projects_are_refused(adb):
    uid = quick_user()
    hid = make_host(uid)
    pid = make_project(uid, hid, "hidden")
    set_settings(uid, level="act", projects={str(pid): "off"})
    for path in ("/", "../app", "/srv/../app", "C:\\", "/srv", "/srv/hidden/sub"):
        with pytest.raises(actions.ActionError):
            _card(uid, "create_project", machine=hid, name="app", path=path)
    with pytest.raises(actions.ActionError):
        _card(uid, "set_machine_enabled", machine=hid, enabled=False)
    with pytest.raises(actions.ActionError):
        _card(uid, "archive_project", project=pid)


def test_machine_toggle_rechecks_endpoint_disconnects_and_refuses_unpaired_enable(adb, monkeypatch):
    uid = quick_user()
    hid = make_host(uid)
    set_settings(uid, level="act")
    disconnect = AsyncMock()
    monkeypatch.setattr(management, "disconnect", disconnect)
    card = _card(uid, "set_machine_enabled", machine=hid, enabled=False)
    db.execute("UPDATE user_hosts SET alias='new' WHERE id=?", (hid,))
    assert not _confirm(uid, card)["ok"]
    disconnect.assert_not_awaited()
    assert _confirm(uid, _card(uid, "set_machine_enabled", machine=hid, enabled=False))["ok"]
    disconnect.assert_awaited_once_with(uid, hid, "agent")
    with pytest.raises(actions.ActionError, match="not configured"):
        _card(uid, "set_machine_enabled", machine=hid, enabled=True)
    with pytest.raises(actions.ActionError, match="disabled"):
        _card(uid, "create_project", machine=hid, name="app", path="/srv/app")


def test_dismiss_is_signed_durable_and_exclusive_with_confirm(adb):
    uid, other = quick_user(), quick_user("other@core.test")
    pk, public = chat(uid)
    set_settings(uid, level="act")
    card = _card(uid, "archive_chat", chat=public)
    assert not actions.dismiss(other, card)["ok"]
    assert not actions.dismiss(uid, {**card, "sig": "invalid"})["ok"]
    assert actions.dismiss(uid, {"proposal": card})["ok"]
    assert not _confirm(uid, card)["ok"]
    assert actions.receipts(uid) == {card["id"]: {"state": "dismissed", "text": "Dismissed."}}
    assert actions.receipts(other) == {}
    assert actions.status(uid, card["id"]) == {"state": "dismissed"}
    assert actions.status(other, card["id"]) == {"state": "no_receipt"}
    assert not db.fetchone("SELECT archived FROM chat_threads WHERE id=?", (pk,))["archived"]


def test_chat_management_obeys_current_revision_and_project_override(adb):
    uid = quick_user()
    pid, pk, public = project_chat(uid)
    set_settings(uid, level="off", projects={str(pid): "act"})
    archive = _card(uid, "archive_chat", chat=public)
    assert _confirm(uid, _card(uid, "rename_chat", chat=public, title="New title"))["ok"]
    assert not _confirm(uid, archive)["ok"]
    assert chat_threads.get_thread(uid, pk)["title"] == "New title"
    card = _card(uid, "archive_chat", chat=public)
    set_settings(uid, projects={str(pid): "read"})
    assert not _confirm(uid, card)["ok"]
    set_settings(uid, projects={str(pid): "suggest"})
    assert _confirm(uid, card)["ok"]
    assert chat_threads.get_thread(uid, pk)["archived"]


def test_project_management_rechecks_binding_and_archive_membership(adb, monkeypatch):
    no_runs(monkeypatch)
    uid = quick_user()
    pid, pk, _ = project_chat(uid)
    set_settings(uid, level="act")
    start = _card(uid, "start_chat", project=pid, text="Review the project.")
    assert _confirm(uid, _card(uid, "rename_project", project=pid, name="Renamed"))["ok"]
    assert not _confirm(uid, start)["ok"]
    archive = _card(uid, "archive_project", project=pid)
    hid = db.fetchone("SELECT host_id FROM user_projects WHERE id=?", (pid,))["host_id"]
    chat(uid, kind="project", project_id=pid, host_id=hid)
    assert not _confirm(uid, archive)["ok"]
    assert _confirm(uid, _card(uid, "archive_project", project=pid))["ok"]
    assert chat_threads.get_thread(uid, pk)["archived"]
    assert db.fetchone("SELECT archived FROM user_projects WHERE id=?", (pid,))["archived"]


def test_protected_or_changed_approval_is_never_answered(adb):
    from tests.core.assistant.test_brain_actions import _ask, _status

    uid = quick_user()
    pk, _ = chat(uid)
    set_settings(uid, level="act", features={"answer_asks": True})
    ident = _ask(uid, pk)
    card = _card(uid, "answer_ask", ask_id=ident, decision="allow")
    db.execute("UPDATE chat_permission_asks SET user_only=1 WHERE id=?", (ident,))
    assert not _confirm(uid, card)["ok"] and _status(ident)["status"] == "pending"
    for kind in ("artifact", "skill", "env"):
        with pytest.raises(actions.ActionError, match="only the user"):
            _card(uid, "answer_ask", ask_id=_ask(uid, pk, kind=kind), decision="allow")


def test_archive_never_hides_work_that_started_after_the_proposal(adb):
    uid = quick_user()
    pid, pk, public = project_chat(uid)
    set_settings(uid, level="act")
    card = _card(uid, "archive_project", project=pid)
    chat_run_state.start_turn(uid, pk, "working", None, None)
    assert not _confirm(uid, card)["ok"]
    with pytest.raises(actions.ActionError):
        _card(uid, "archive_chat", chat=public)
