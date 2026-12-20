"""Only a fresh assistant user row gets a clock. Provider replay keeps the exact prefix."""
import json
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app import assistant, chat_history, chat_runs, chat_store, chats, cron, stats
from app.chat_generation import cache_watch
from tests.core.assistant._brain import quiet_board, user_texts  # noqa: F401
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames, wait_run


@contextmanager
def _local(instant):
    token = stats.display_zone.set(ZoneInfo("America/Los_Angeles"))
    try:
        with patch.object(cron, "utcnow", return_value=datetime.fromisoformat(instant)):
            yield
    finally:
        stats.display_zone.reset(token)


def _assistant():
    uid = quick_user()
    assistant.update_profile(uid, {"model": "offline"})
    return uid, assistant.ensure_thread(uid)


async def _run(uid, run, status="completed"):
    task = await chat_runs.start(chat_runs.internal_request(uid), {"id": uid}, run)
    await wait_run(task)
    assert chat_store.get_run(uid, run["id"])["status"] == status


def _assert_prefix(first, later):
    # cache_watch uses canonical JSON; also compare the actual order of nested schema and call fields.
    assert first["prompt_cache_key"] == later["prompt_cache_key"]
    assert json.dumps(first["tools"]) == json.dumps(later["tools"])
    assert json.dumps(first["messages"]) == json.dumps(later["messages"][:len(first["messages"])])
    before, after = [cache_watch.fingerprint(b["messages"], b["tools"])["parts"] for b in (first, later)]
    assert after.startswith(before)


def test_assistant_clock_is_frozen_at_admission_and_extends_cached_tool_rounds(fresh_db):
    uid, tid = _assistant()
    with _local("2026-12-20T07:59:58Z"):
        run = chat_store.start_turn(uid, tid, "first", None, None)["run"]
    # Worker no longer has the request's display zone, and local midnight has passed.
    call = ("check", "run_code", {"description": "Check workspace", "code": "1"})
    with patch("app.assistant_workspace.run", return_value=("1", {"name": "run_code", "status": "done"})), fake_provider(
        tool_call_frames([call]), text_frames("Done"), text_frames("Again"),
    ) as provider:
        run_async(_run(uid, run))
        with _local("2026-12-20T08:00:01Z"):
            run_async(run_turn(uid, "second", thread=chats.get_thread(uid, tid)))

    first, tool, second = provider.bodies
    assert first["prompt_cache_key"] == f"thread:{tid}"
    assert tool["messages"][-1]["role"] == "tool"
    _assert_prefix(first, tool)
    _assert_prefix(tool, second)
    a, b = (body["messages"][-1]["content"] for body in (first, second))
    assert "Saturday, 2026-12-19 23:59:58 America/Los_Angeles" in a and "2026-12-20T07:59:58Z" in a
    assert "Sunday, 2026-12-20 00:00:01 America/Los_Angeles" in b and "2026-12-20T08:00:01Z" in b
    assert "America/Los_Angeles" not in first["messages"][0]["content"]
    assert user_texts(tid) == ["first", "second"]


def test_assistant_steer_has_its_own_clock_and_missing_zone_is_utc(fresh_db):
    uid, tid = _assistant()

    def steer(_body):
        with _local("2026-12-20T08:00:01Z"):
            chat_store.steer_turn(uid, tid, "also this", "clock-steer")
        return text_frames("First")

    with patch.object(cron, "utcnow", return_value=datetime.fromisoformat("2026-12-20T07:59:58Z")), fake_provider(
        steer, text_frames("Second"),
    ) as provider:
        run_async(run_turn(uid, "hello", thread=chats.get_thread(uid, tid)))
    first, second = provider.bodies
    _assert_prefix(first, second)
    assert "Sunday, 2026-12-20 07:59:58 UTC" in first["messages"][-1]["content"]
    assert "Sunday, 2026-12-20 00:00:01 America/Los_Angeles" in second["messages"][-1]["content"]
    assert user_texts(tid) == ["hello", "also this"]


def test_resume_keeps_the_original_assistant_clock_and_frozen_tools(fresh_db):
    uid, tid = _assistant()

    def stop(_body):
        chat_store.abort_active(run["id"], "cancelled")
        return text_frames("discarded")

    with _local("2026-12-20T07:59:58Z"):
        run = chat_store.start_turn(uid, tid, "hello", None, None)["run"]
    with fake_provider(stop, text_frames("Resumed")) as provider:
        run_async(_run(uid, run, "cancelled"))
        run_async(_run(uid, chat_store.resume_run(uid, run["id"])))
    first, resumed = provider.bodies
    _assert_prefix(first, resumed)
    assert sum(m["content"].count("Current time:") for m in resumed["messages"] if m["role"] == "user") == 1


def test_replay_identity_remains_independent_of_field_order():
    rows = [{"role": "assistant", "content": "", "tools": [{"name": "run_code", "code": "1"}],
             "tool_calls": [{"id": "check", "function": {"name": "run_code", "arguments": "{}"}}]}]
    reordered = json.loads(json.dumps(rows, sort_keys=True))
    assert chat_history.anchors(rows) == chat_history.anchors(reordered)
    assert chat_history.input_hashes(rows) == chat_history.input_hashes(reordered)


def test_fall_back_keeps_the_two_local_times_distinct():
    from app.chat_generation.messages import assistant_clock

    with _local("2026-11-01T08:15:00Z"):
        before = assistant_clock()
    with _local("2026-11-01T09:15:00Z"):
        after = assistant_clock()
    assert all("01:15:00 America/Los_Angeles" in value for value in (before, after))
    assert "08:15:00Z" in before and "09:15:00Z" in after


def test_ordinary_chat_keeps_the_date_only(fresh_db):
    with _local("2026-12-20T07:59:58Z"), fake_provider(text_frames("Hi")) as provider:
        run_async(run_turn(quick_user(), "hello"))
    tail = provider.bodies[0]["messages"][-1]["content"]
    assert "Current date:" in tail and " UTC." in tail and "America/Los_Angeles" not in tail
