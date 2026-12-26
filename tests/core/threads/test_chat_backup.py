"""Round-trip the actual Settings download and upload through the app middleware."""
import io
import json
import zipfile

import pytest

from app import chat_backup, chats, db
from tests.core.auth._support import main_client, sign_in
from tests.core.features._support import make_host, make_project
from tests.core.helpers import quick_user

from ._support import image_attachment

URL = "/settings/chat-backup"
ZIP = {"content-type": "application/zip"}


@pytest.fixture
def account(fresh_db_fk):
    uid = quick_user()
    web = main_client()
    sign_in(web, uid)
    yield uid, web
    web.close()


def test_download_restore_personal_and_project_history(account):
    uid, web = account
    host = make_host(uid)
    project = make_project(uid, host)
    messages = [{"role": "user", "content": "Hello", "attachments": [image_attachment()]},
                {"role": "assistant", "content": "世界"}]
    personal = chats.create_thread(uid, title="Notes", messages=messages, model="offline")
    chats.update_thread(uid, personal["id"], archived=True)
    session = chats.create_thread(uid, kind="project", host_id=host, project_id=project, title="Work",
                                  messages=messages, context="Project notes", bypass_permissions=True)
    chats.create_thread(quick_user("other@core.test"), title="Private")
    download = web.get(URL)
    assert download.status_code == 200 and download.headers["cache-control"] == "no-store"
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        assert json.loads(archive.read("manifest.json"))["chats"] == 2
        assert [json.loads(archive.read(f"chats/{i}.json"))["title"] for i in range(2)] == ["Notes", "Work"]
    for chat in (personal, session):
        assert chats.delete_thread(uid, chat["id"])
    result = web.post(URL, headers=ZIP, content=download.content)
    assert result.json() == {"personal": 1, "project": 1, "detached": 0, "skipped": 0}
    [notes] = chats.list_threads(uid, archived=True)
    assert notes["kind"] == "chat" and notes["title"] == "Notes" and notes["created_at"] == personal["created_at"]
    [work] = chats.list_threads(uid)
    assert work["project_id"] == project and work["host_id"] == host and not work["bypass_permissions"]
    restored = chats.get_thread(uid, work["id"])
    assert restored["messages"] == session["messages"] and restored["context"] == "Project notes"
    assert web.post(URL, headers=ZIP, content=download.content).json()["skipped"] == 2
    assert len(chats.list_threads(uid, archived=None)) == 2


def test_a_legacy_personal_conversation_backs_up_as_a_normal_chat(account):
    uid, web = account
    thread = chats.create_thread(uid, messages=[{"role": "user", "content": "My old conversation"}])
    db.execute("UPDATE chat_threads SET kind='assistant' WHERE user_id=? AND public_id=?", (uid, thread["id"]))
    saved = web.get(URL).content
    with zipfile.ZipFile(io.BytesIO(saved)) as archive:
        assert json.loads(archive.read("chats/0.json"))["kind"] == "chat"
    assert chats.delete_thread(uid, thread["id"])
    assert web.post(URL, headers=ZIP, content=saved).json()["personal"] == 1
    [restored] = chats.list_threads(uid)
    assert chats.get_thread(uid, restored["id"])["messages"] == thread["messages"]


def test_changed_or_corrupt_original_is_not_overwritten(account):
    uid, web = account
    chat = chats.create_thread(uid, messages=[{"role": "user", "content": "Recover this"}])
    saved = web.get(URL).content
    assert web.post(URL, headers=ZIP, content=saved).json()["skipped"] == 1
    db.execute("UPDATE chat_threads SET messages='broken' WHERE public_id=?", (chat["id"],))
    assert web.post(URL, headers=ZIP, content=saved).json()["personal"] == 1
    [copy] = [t for t in chats.list_threads(uid) if t["id"] != chat["id"]]
    assert chats.get_thread(uid, copy["id"])["messages"] == chat["messages"]
    assert db.fetchone("SELECT messages FROM chat_threads WHERE public_id=?", (chat["id"],))["messages"] == "broken"


def test_damaged_row_does_not_prevent_backing_up_the_rest(account):
    uid, web = account
    damaged = chats.create_thread(uid, title="Damaged")
    db.execute("UPDATE chat_threads SET messages='broken' WHERE public_id=?", (damaged["id"],))
    valid = chats.create_thread(uid, title="Still readable")
    saved = web.get(URL).content
    with zipfile.ZipFile(io.BytesIO(saved)) as archive:
        assert json.loads(archive.read("unreadable/0.json"))["raw_messages"] == "broken"
    chats.delete_thread(uid, valid["id"])
    counts = web.post(URL, headers=ZIP, content=saved).json()
    assert counts["personal"] == counts["unreadable"] == 1
    assert sorted(t["title"] for t in chats.list_threads(uid)) == ["Damaged", "Still readable"]


def test_missing_project_falls_back_to_personal_chat(account):
    uid, web = account
    host = make_host(uid)
    project = make_project(uid, host)
    chat = chats.create_thread(uid, kind="project", host_id=host, project_id=project, title="Work")
    saved = web.get(URL).content
    chats.delete_thread(uid, chat["id"])
    db.execute("DELETE FROM user_projects WHERE id=?", (project,))
    assert web.post(URL, headers=ZIP, content=saved).json()["detached"] == 1
    [restored] = chats.list_threads(uid)
    assert restored["kind"] == "chat" and restored["host_id"] is None and restored["title"] == "[api] Work"


def test_modified_or_foreign_backups_are_rejected_before_restore(account):
    uid, web = account
    chat = chats.create_thread(uid, title="Mine")
    saved = web.get(URL).content
    chats.delete_thread(uid, chat["id"])
    for bad in (b"", saved[:-1], b"x" + saved[1:]):
        assert web.post(URL, headers=ZIP, content=bad).status_code == 422
    assert not chats.list_threads(uid)
    other = quick_user("other@core.test")
    sign_in(web, other)
    assert web.post(URL, headers=ZIP, content=saved).status_code == 422
    assert not chats.list_threads(other)


def test_upload_limit_covers_chunked_bodies_and_requires_csrf(account, monkeypatch):
    _, web = account
    assert web.post(URL, headers={**ZIP, "x-csrf-token": ""}, content=b"x").status_code == 403
    monkeypatch.setattr(chat_backup, "MAX_BYTES", 8)
    assert web.post(URL, headers=ZIP, content=b"x" * 9).status_code == 413
    assert web.post(URL, headers=ZIP, content=iter([b"x" * 5, b"x" * 5])).status_code == 413
