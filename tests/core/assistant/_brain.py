"""Shared setup for the brain tests."""
from unittest.mock import AsyncMock

import pytest

from app import assistant, assistant_brain, chat_runs, chats, db
from tests.core.features._support import make_host, make_project


@pytest.fixture(autouse=True)
def quiet_board(monkeypatch):
    """No board event timers outlive a test (the throttle test drives its own)."""
    monkeypatch.setattr(assistant_brain, "_schedule", lambda delay, fn: None)


def set_settings(uid, **settings):
    return assistant.update_profile(uid, {"settings": settings})["settings"]


def chat(uid, title="target", **kw):
    view = chats.create_thread(uid, model="offline", title=title, **kw)
    return chats.resolve_thread_pk(uid, view["id"]), view["id"]


def project_chat(uid, title="in project"):
    host = make_host(uid)
    project = make_project(uid, host)
    pk, public = chat(uid, title, kind="project", host_id=host, project_id=project)
    return project, pk, public


def no_runs(monkeypatch):
    """Turns the assistant starts in other chats are accepted but never run."""
    start = AsyncMock(return_value=None)
    monkeypatch.setattr(chat_runs, "start", start)
    return start


def user_texts(pk):
    row = db.fetchone("SELECT messages FROM chat_threads WHERE id=?", (pk,))
    return [m["content"] for m in chats.parse_messages(row["messages"]) if m.get("role") == "user"]
