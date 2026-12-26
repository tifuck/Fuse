"""Revision-bound history pages and edits through the real HTTP routes."""
from unittest.mock import AsyncMock, patch

import pytest

from app import chat_runs, chat_scrollback, chat_store, chats, db
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import make_user


@pytest.fixture
def history(fresh_db):
    uid = make_user()
    rows = [{"role": role, "content": f"{role} {n}"} for n in range(19) for role in ("user", "assistant")]
    rows[0]["attachments"] = [{"kind": "text", "data": "report", "name": "notes.txt"}]
    rows[1]["segments"] = [{"type": "content", "text": rows[1]["content"]}]
    thread = chats.create_thread(uid, model="offline", messages=rows)
    with web_client() as web:
        sign_in(web, uid)
        yield web, uid, f"/chat/threads/{thread['id']}", thread


def test_scrollback_pages_join_at_the_first_loaded_id_without_rebuilding_the_meter(history):
    web, uid, url, thread = history
    whole = web.get(url + "?pack=1").json()
    head = web.get(url + "?history=1&pack=1&stream=split&early=1").json()
    assert head["compaction"] == whole["compaction"]
    rows = head["messages"]
    assert len(rows) == chat_scrollback.PAGE_SIZE
    before = head["history_start"]
    with patch("app.chat_history.build", side_effect=AssertionError("page rebuilt the meter")):
        while before:
            cursor = dict(revision=head["revision"], before=before, anchor=rows[0]["id"])
            page = web.get(url + "/history", params=cursor).json()
            assert page["segments_packed"] and len(page["messages"]) <= chat_scrollback.PAGE_SIZE
            assert page["history_start"] == before - len(page["messages"]) < before
            rows = page["messages"] + rows
            before = page["history_start"]
            chat_scrollback.forget(uid, {chats.resolve_thread_pk(uid, thread["id"])})
    assert rows == whole["messages"]
    assert web.get(url + "/history", params={**cursor, "anchor": "wrong"}).status_code == 409
    chats.update_thread(uid, thread["id"], title="renamed")
    assert web.get(url + "/history", params=cursor).status_code == 409
    sign_in(web, make_user(email="other@core.test"))
    assert web.get(url + "/history", params=cursor).status_code == 404


def test_scrollback_cut_replay_and_inverse_do_not_copy_the_transcript_to_the_ledger(history):
    web, uid, url, thread = history
    before = thread["messages"]
    action = dict(cut=before[-2]["id"], end=before[-1]["id"])
    body = dict(history=action, expected_revision=thread["revision"], command_id="cut")
    assert web.patch(url, json={**body, "command_id": None}).status_code == 422
    cut = web.patch(url, json=body).json()
    assert cut["messages"] == before[:-2][-chat_scrollback.PAGE_SIZE:]
    assert cut["history_start"] + len(cut["messages"]) == len(before) - 2
    again = web.patch(url, json=body).json()
    assert again["revision"] == cut["revision"] and again["inverse"] == cut["inverse"]
    assert web.patch(url, json={**body, "command_id": "stale"}).status_code == 409
    redo = dict(history=cut["inverse"], expected_revision=cut["revision"], command_id="redo")
    assert web.patch(url, json={**redo, "command_id": "cut"}).status_code == 409
    restored = web.patch(url, json=redo).json()
    assert restored["revision"] == cut["revision"] + 1
    assert chats.get_thread(uid, thread["id"])["messages"] == before
    assert all("assistant 18" not in row[0] and len(row[0]) < 300 for row in db.fetchall(
        "SELECT result FROM chat_commands WHERE user_id=?", (uid,)))
    assert web.patch(url, json=body).json()["inverse"] is None


def test_scrollback_attachment_restore_is_thread_scoped_and_branch_bound(history):
    web, uid, url, thread = history
    rows = thread["messages"]
    action = dict(detach=rows[0]["id"], index=0, end=rows[-1]["id"])
    saved = web.patch(url, json=dict(history=action, expected_revision=thread["revision"], command_id="detach")).json()
    current = chats.get_thread(uid, thread["id"])["messages"]
    assert "attachments" not in current[0]
    other = chats.create_thread(uid, model="offline", messages=current)
    body = dict(history=saved["inverse"], expected_revision=other["revision"], command_id="restore")
    assert web.patch(f"/chat/threads/{other['id']}", json=body).status_code == 410
    body["expected_revision"] = saved["revision"]
    restored = web.patch(url, json=body).json()
    assert chats.get_thread(uid, thread["id"])["messages"] == rows
    rows[0]["content"] = "changed elsewhere"
    changed = chats.update_thread(uid, thread["id"], messages=rows)
    assert web.patch(url, json=dict(history=restored["inverse"], expected_revision=changed["revision"],
                                    command_id="undo-stale")).status_code == 409
    assert chats.get_thread(uid, thread["id"])["messages"] == rows


def test_scrollback_retry_keeps_original_suffix_through_lost_ack(history):
    web, uid, url, thread = history
    body = dict(text="retry", command_id="retry-it", replace_from=len(thread["messages"]) - 2,
                expected_revision=thread["revision"])
    with patch.object(chat_runs, "start", new=AsyncMock(return_value=None)):
        sent = web.post(url + "/turns?tail=1&history=1", json=body).json()
        assert web.patch(url, json=dict(history=sent["inverse"], command_id="busy",
                                        expected_revision=sent["thread"]["revision"])).status_code == 409
        chat_store.finish_run(sent["run"]["id"], {"content": "replacement"}, "completed")
        replay = web.post(url + "/turns?tail=1&history=1", json=body).json()
    assert replay["inverse"] == sent["inverse"]
    undo = dict(history=replay["inverse"], command_id="undo", expected_revision=replay["thread"]["revision"])
    assert web.patch(url, json=undo).status_code == 200
    assert chats.get_thread(uid, thread["id"])["messages"] == thread["messages"]
