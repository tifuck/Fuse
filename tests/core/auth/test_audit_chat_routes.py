"""Chat routes: conflicts keep their status, odd input is ignored, big answers are built off the event loop."""
import asyncio
import json

import pytest

from app import chat_store, chat_titles, chats, db
from app.web import chat as chat_routes
from tests.core.auth._support import sign_in
from tests.core.helpers import quick_user


@pytest.fixture
def uid(web):
    uid = quick_user()
    sign_in(web, uid)
    return uid


def test_a_reused_pin_order_command_is_a_conflict(web, uid):
    first, second = (chats.create_thread(uid, model="offline")["id"] for _ in range(2))
    assert web.post("/chat/threads/pin-order", json={"ids": [first, second], "command_id": "p1"}).status_code == 200
    assert web.post("/chat/threads/pin-order", json={"ids": [second, first], "command_id": "p1"}).status_code == 409


def test_a_compact_applied_twice_at_once_is_a_conflict(web, uid, monkeypatch):
    thread = chats.create_thread(uid, model="offline")

    def taken(*args, **kwargs):
        raise chats.ChatValidationError("this command is already being applied; retry to get its result", 409)

    monkeypatch.setattr(chat_store, "remember_compact", taken)
    res = web.post(f"/chat/threads/{thread['id']}/compact",
                   json={"expected_revision": thread["revision"], "command_id": "c1"})
    assert res.status_code == 409 and "already being applied" in res.text


def test_malformed_held_output_counts_are_ignored(web, uid, monkeypatch):
    from app import command_jobs

    seen = []
    monkeypatch.setattr(command_jobs, "list_thread_jobs", lambda uid, pk, known: seen.append(known) or [])
    thread = chats.create_thread(uid, model="offline")
    res = web.get(f"/chat/threads/{thread['id']}/work", params={"known": "a:²,b:" + "9" * 5000 + ",c:-1,d:,e:12"})
    assert res.status_code == 200 and seen == [{"e": 12}]


@pytest.mark.parametrize("count", [2, chat_routes.THREAD_TAIL + 2])
def test_a_streamed_chat_is_serialized_off_the_event_loop(web, uid, monkeypatch, count):
    messages = [{"role": "assistant" if i % 2 else "user", "content": f"m{i}"} for i in range(count)]
    thread = chats.create_thread(uid, model="offline", messages=messages)
    real, on_loop = chat_routes._json_line, []

    def recorded(value):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return real(value)

    monkeypatch.setattr(chat_routes, "_json_line", recorded)
    res = web.get(f"/chat/threads/{thread['id']}?stream=1")

    lines = [json.loads(line) for line in res.text.splitlines()]
    assert [m["content"] for m in lines[-1]["messages"]] == [m["content"] for m in messages]
    assert on_loop == [False] * len(lines) and len(lines) == (1 if count == 2 else 2)


def test_a_former_assistant_chat_can_be_retitled(web, uid, monkeypatch):
    spawned = []
    monkeypatch.setattr(chat_titles, "spawn_regen", lambda *args: spawned.append(args))
    public = chats.create_thread(uid, model="offline", messages=[{"role": "user", "content": "name me"}])["id"]
    pk = chats.resolve_thread_pk(uid, public)
    db.execute("UPDATE chat_threads SET kind='assistant' WHERE id=?", (pk,))
    assert web.post(f"/chat/threads/{public}/title").json() == {"started": True}
    assert spawned == [(uid, pk)]
