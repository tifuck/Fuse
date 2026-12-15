"""Per-socket delivery must leave the shared replay and cursor contract intact."""
import pytest

from app import chat_events, chat_store
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import quick_user


@pytest.fixture
def socket(fresh_db, monkeypatch):
    with web_client() as web:
        sign_in(web, quick_user())
        web.portal.call(chat_events.start)
        monkeypatch.setattr(chat_store, "committed_floor", lambda uid: 0)

        def connect(query=""):
            return web.websocket_connect("wss://testserver/chat/events?cursor=0" + query,
                                         headers={"origin": "https://testserver"})

        yield connect


def test_only_opted_in_background_ends_lose_the_transcript(socket, monkeypatch):
    last = "Done" + "\n" * 500 + "with " + "x" * 500
    message = {"content": "Earlier" + last, "reasoning": "private work" * 1000,
               "segments": [{"type": "content", "text": "Earlier"}, {"type": "content", "text": last},
                            {"type": "content", "text": " \t"}]}
    meta = {"run_id": "r", "message_id": "m", "status": "completed", "revision": 7, "settled": False}
    rows = [
        {"id": 1, "type": "run.completed", "thread_id": "other", "payload": {**meta, "message": message}},
        {"id": 2, "type": "run.failed", "thread_id": "other", "payload": {
            "run_id": "failed", "revision": 8, "message": {"content": "partial", "error": "provider failed"}}},
        {"id": 3, "type": "agent.completed", "thread_id": "other", "payload": {"run_id": "child", "message": message}},
        {"id": 4, "type": "run.cancelled", "thread_id": "other", "payload": {"revision": None, "message": message}},
    ]
    monkeypatch.setattr(chat_store, "committed_cursor", lambda uid: 4)
    monkeypatch.setattr(chat_store, "events_after", lambda uid, cursor, limit: [] if cursor else rows)

    def batch(query):
        with socket(query) as ws:
            return ws.receive_json()["events"]

    done, failed, child, unmerged = batch("&thread=shown&compact_ends=1")
    preview = done["payload"].pop("end_preview")
    assert done == {**rows[0], "payload": meta}
    assert preview["content"][:160] == last[:160]  # OS alert
    assert " ".join(preview["content"].split())[:141] == "Done with " + "x" * 131  # card and ellipsis
    assert len(preview["content"]) <= 301
    assert failed["payload"]["end_preview"] == {"content": "partial", "error": "provider failed"}
    assert "message" not in child["payload"] and child["payload"]["run_id"] == "child"
    assert unmerged == rows[3]
    # Another socket can have shared the same read. A view switch that
    # reopens at its old cursor must get the original message too.
    assert rows[0]["payload"]["message"] is message
    assert batch("&thread=other&compact_ends=1") == rows
    assert batch("&thread=shown") == rows
    assert batch("&compact_ends=1") == rows


@pytest.mark.parametrize("high, reads", [(1, [0]), (None, [0, 1]), (2, [0, 1])])
def test_only_a_known_tip_skips_the_empty_tail_read(socket, monkeypatch, high, reads):
    seen = []

    def read(uid, cursor, limit):
        seen.append(cursor)
        return [] if cursor else [{"id": 1, "type": "noop", "thread_id": None, "payload": {}}]

    monkeypatch.setattr(chat_store, "events_after", read)
    monkeypatch.setattr(chat_store, "committed_cursor", lambda uid: high)
    monkeypatch.setattr(chat_events, "replay_valid", lambda uid, cursor: True)
    with socket() as ws:
        assert ws.receive_json()["type"] == "events"
        assert ws.receive_json()["type"] == "ready"
        assert seen == reads


def test_wake_during_a_read_drains_before_ready(socket, monkeypatch):
    tip = [1]

    def read(uid, cursor, limit):
        if not cursor:
            chat_events.notify([uid])
        else:
            tip[0] = 2
        return [] if cursor >= 2 else [{"id": cursor + 1, "type": "noop", "thread_id": None, "payload": {}}]

    monkeypatch.setattr(chat_store, "events_after", read)
    monkeypatch.setattr(chat_store, "committed_cursor", lambda uid: tip[0])
    with socket() as ws:
        assert ws.receive_json()["events"][0]["id"] == 1
        assert ws.receive_json()["events"][0]["id"] == 2
        assert ws.receive_json()["type"] == "ready"


def test_prune_during_a_read_at_the_tip_still_requires_resync(socket, monkeypatch):
    floor = [0]

    def read(uid, cursor, limit):
        floor[0] = 1
        return [{"id": 2, "type": "noop", "thread_id": None, "payload": {}}]

    monkeypatch.setattr(chat_store, "events_after", read)
    monkeypatch.setattr(chat_store, "committed_cursor", lambda uid: 2)
    monkeypatch.setattr(chat_store, "committed_floor", lambda uid: floor[0])
    with socket() as ws:
        assert ws.receive_json() == {"type": "resync_required"}
