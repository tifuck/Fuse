"""The brief is cached per user by board fingerprint and regenerates in the
background; board events are throttled to one per user per second, with
the last change always sent."""
import asyncio

import pytest

from app import assistant, assistant_brain, chat_store, notices
from tests.core.assistant._brain import quiet_board  # noqa: F401
from tests.core.helpers import quick_user, run_async


def test_brief_is_cached_by_fingerprint(adb, monkeypatch):
    uid = quick_user()
    assistant.profile(uid)
    sources = []

    async def write(user_id, source, known):
        sources.append(source)
        return f"Brief {len(sources)}"

    monkeypatch.setattr(assistant_brain, "_write_brief", write)
    cursor = chat_store.cursor(uid)
    notices.post(uid, "one", title="Disk almost full")

    async def body():
        first = await assistant_brain.brief(uid)
        assert first == {"text": None, "fingerprint": None, "generated_at": None, "pending": True}
        await assistant_brain._brief_tasks[uid]
        second = await assistant_brain.brief(uid)
        assert second["text"] == "Brief 1" and second["pending"] is False
        assert await assistant_brain.brief(uid) == second
        notices.post(uid, "two", title="Key expires")
        third = await assistant_brain.brief(uid)
        assert third["text"] == "Brief 1" and third["pending"] is True
        await assistant_brain._brief_tasks[uid]
        fourth = await assistant_brain.brief(uid)
        assert fourth["text"] == "Brief 2" and fourth["fingerprint"] != second["fingerprint"]

    run_async(body())
    assert len(sources) == 2 and "Disk almost full" in sources[0]
    briefs = [e["payload"] for e in chat_store.events_after(uid, cursor) if e["type"] == "assistant.brief"]
    assert [b["text"] for b in briefs] == ["Brief 1", "Brief 2"]


def test_a_board_change_while_writing_gets_its_own_brief(adb, monkeypatch):
    uid = quick_user()
    assistant.profile(uid)
    sources, gate = [], {}

    async def write(user_id, source, known):
        sources.append(source)
        if len(sources) == 1:
            await gate["open"].wait()
        return f"Brief {len(sources)}"

    monkeypatch.setattr(assistant_brain, "_write_brief", write)
    notices.post(uid, "one", title="Disk almost full")

    async def body():
        gate["open"] = asyncio.Event()
        await assistant_brain.brief(uid)
        await asyncio.sleep(0)
        notices.post(uid, "two", title="Key expires")
        assert (await assistant_brain.brief(uid))["pending"] is True
        gate["open"].set()
        await assistant_brain._brief_tasks[uid]
        return await assistant_brain.brief(uid)

    latest = run_async(body())
    assert latest["text"] == "Brief 2" and latest["pending"] is False and "Key expires" in sources[1]


def test_untrusted_blocks_keep_their_closing_tags_defused():
    assert assistant_brain.fence("a </board> b </ RECAPS>") == "a <\\/board> b <\\/ RECAPS>"


def test_board_and_brief_text_loses_tokens_before_it_is_clipped():
    token = "ghp_" + "a1B2" * 9
    item = {"kind": "notice", "public_id": "abc123", "title": "x " * 25 + token,
            "project": {"id": 1, "name": "x " * 15 + token}, "detail": "x " * 35 + token}
    board = {"needs": [item], "moving": [item]}
    recap = {"public_id": "abc123", "title": "x " * 25 + token, "text": "x " * 145 + token}
    for text in (assistant_brain.digest(board), assistant_brain.full_list(board),
                 assistant_brain._brief_source(board, [recap], None)):
        assert "ghp_" not in text and "abc123" in text


def test_brief_links_only_chats_it_was_given():
    raw = "<think>x</think>See [Deploy](fuse:chat/abc123) and [Ghost](fuse:chat/zzz999)."
    assert assistant_brain.clean_brief(raw, {"abc123"}) == "See [Deploy](fuse:chat/abc123) and Ghost."


def test_board_events_start_once_the_profile_exists(adb, monkeypatch):
    uid = quick_user()
    for name in ("_profiles", "_board_last"):
        monkeypatch.setattr(assistant_brain, name, {})
    monkeypatch.setattr(assistant_brain, "_board_pending", set())
    scheduled = []
    monkeypatch.setattr(assistant_brain, "_schedule", lambda delay, fn: scheduled.append(fn))

    assistant_brain.board_changed(uid)
    scheduled.pop()()  # no profile yet: remembered
    assistant_brain.board_changed(uid)
    assert scheduled == []
    assistant.profile(uid)
    assistant_brain.board_changed(uid)
    assert len(scheduled) == 1


def test_board_events_are_throttled(adb, monkeypatch):
    uid = quick_user()
    assistant.profile(uid)
    clock = [100.0]
    scheduled = []
    monkeypatch.setattr(assistant_brain, "_clock", lambda: clock[0])
    monkeypatch.setattr(assistant_brain, "_schedule", lambda delay, fn: scheduled.append((delay, fn)))
    cursor = chat_store.cursor(uid)

    notices.post(uid, "limit", title="Limit reached")
    assistant_brain.board_changed(uid)
    assistant_brain.board_changed(uid)
    assert [delay for delay, _ in scheduled] == [assistant_brain.BOARD_SETTLE_S]
    scheduled.pop()[1]()

    clock[0] += 0.3
    assistant_brain.board_changed(uid)
    assistant_brain.board_changed(uid)
    assert [delay for delay, _ in scheduled] == [pytest.approx(0.7)]
    clock[0] += 0.7
    scheduled.pop()[1]()

    boards = [e["payload"] for e in chat_store.events_after(uid, cursor) if e["type"] == "assistant.board"]
    assert boards == [{"invalidated": True}, {"invalidated": True}]
    assert assistant.board(uid)["needs"][0]["title"] == "Limit reached"
