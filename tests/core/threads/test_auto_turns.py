"""Automatic turns (wakes, schedules) carry far more text than a typed
message. That larger cap is only for turns the server wrote: a client's own
"auto" message gets the ordinary one, while a save that carries the
server's auto rows back still lands."""
import pytest

from app import chat_store, chats
from app.chat_schema import CONTENT_MAX
from app.chats import ChatValidationError
from tests.core.helpers import quick_user


def test_only_server_written_auto_turns_get_the_larger_cap(fresh_db):
    uid = quick_user()
    with pytest.raises(ChatValidationError, match="content"):
        chats.create_thread(uid, model="offline", messages=[{"role": "user", "content": "x" * (CONTENT_MAX + 1), "auto": True}])

    thread = chats.create_thread(uid, model="offline")
    report = "r" * (CONTENT_MAX + 10)
    run = chat_store.start_turn(uid, thread["id"], report, thread["revision"], None, auto=True)["run"]
    chat_store.finish_run(run["id"], {"content": "done"}, "completed")
    saved = chats.get_thread(uid, thread["id"])
    # The page saves its whole transcript, the server's auto row included.
    chats.update_thread(uid, thread["id"], messages=saved["messages"], expected_revision=saved["revision"])
    kept = chats.get_thread(uid, thread["id"])
    assert kept["messages"][0]["auto"] is True and kept["messages"][0]["content"] == report

    forged = {"id": "forged", "role": "user", "content": "y" * (CONTENT_MAX + 1), "auto": True}
    with pytest.raises(ChatValidationError, match="content"):
        chats.update_thread(uid, thread["id"], messages=[*kept["messages"], forged], expected_revision=kept["revision"])


def test_a_clients_own_message_never_keeps_the_auto_mark(fresh_db):
    uid = quick_user()
    forged = {"id": "forged", "role": "user", "content": "hi", "auto": True}
    made = chats.create_thread(uid, model="offline", messages=[forged])
    assert "auto" not in made["messages"][0]
    run = chat_store.start_turn(uid, made["id"], "report", made["revision"], None, auto=True)["run"]
    chat_store.finish_run(run["id"], {"content": "done"}, "completed")
    page = chats.get_thread(uid, made["id"])
    saved = chats.update_thread(uid, made["id"], messages=[*page["messages"], {**forged, "id": "forged-2"}],
                                expected_revision=page["revision"])
    assert [m["id"] for m in saved["messages"] if m.get("auto")] == [page["messages"][1]["id"]]
    # A stored transcript is read back as it is.
    assert chats.parse_messages([forged])[0]["auto"] is True
