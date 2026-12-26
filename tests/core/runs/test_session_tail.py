"""Interactive chat prefixes survive tool calls, steering and restart."""
import json
from zoneinfo import ZoneInfo

import pytest

from app import chat_history, chat_runs, chat_runtime, chat_store, chat_tools, chats, db, stats
from app.chat_generation import cache_watch
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames, wait_run

from ._support import fake_tools, thread_pk


def _thread():
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline", tools=[])
    return uid, thread_pk(uid, thread["id"])


def _user_texts(uid, tid):
    return [m["content"] for m in chats.get_thread(uid, tid)["messages"] if m["role"] == "user"]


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


def test_interactive_history_tools_extend_the_cached_prefix(fresh_db):
    uid, tid = _thread()
    run = chat_store.start_turn(uid, tid, "first", None, None)["run"]
    call = ("check", "search_chats", {"query": "earlier"})
    with fake_tools() as tools, fake_provider(
        tool_call_frames([call]), text_frames("Done"), text_frames("Again"),
    ) as provider:
        run_async(_run(uid, run))
        run_async(run_turn(uid, "second", thread=chats.get_thread(uid, tid)))

    first, tool, second = provider.bodies
    assert first["prompt_cache_key"] == f"thread:{tid}"
    assert set(chat_tools.HISTORY_TOOL_IDS) <= {t["function"]["name"] for t in first["tools"]}
    assert tools.calls == [("search_chats", {"query": "earlier"})]
    assert tool["messages"][-1]["role"] == "tool"
    _assert_prefix(first, tool)
    _assert_prefix(tool, second)
    assert _user_texts(uid, tid) == ["first", "second"]


@pytest.mark.parametrize("agent", [{"depth": 1}, {"scheduled": True}, {"auto": True}, {"wake": True}])
def test_delegated_and_automatic_turns_do_not_offer_chat_history(fresh_db, agent):
    uid = quick_user()
    raw = {"model": "offline", "messages": [{"role": "user", "content": "hello"}], "agent": agent}

    async def stream():
        response = await chat_runtime.stream_dashboard_chat(chat_runs.internal_request(uid), {"id": uid}, raw)
        return [chunk async for chunk in response.body_iterator]

    with fake_provider(text_frames("ok")) as provider:
        run_async(stream())
    [body] = provider.bodies
    assert set(chat_tools.HISTORY_TOOL_IDS).isdisjoint(t["function"]["name"] for t in body.get("tools", []))


def test_steer_keeps_the_cached_prefix_and_does_not_repeat_the_session_tail(fresh_db):
    uid, tid = _thread()

    def steer(_body):
        chat_store.steer_turn(uid, tid, "also this", "clock-steer")
        return text_frames("First")

    with fake_provider(steer, text_frames("Second")) as provider:
        run_async(run_turn(uid, "hello", thread=chats.get_thread(uid, tid)))
    first, second = provider.bodies
    _assert_prefix(first, second)
    assert "Current date:" in first["messages"][-1]["content"]
    assert "also this" in second["messages"][-1]["content"] and "Current date:" not in second["messages"][-1]["content"]
    assert _user_texts(uid, tid) == ["hello", "also this"]


def test_resume_keeps_the_original_session_tail_and_frozen_tools(fresh_db):
    uid, tid = _thread()

    def stop(_body):
        chat_store.abort_active(run["id"], "cancelled")
        return text_frames("discarded")

    run = chat_store.start_turn(uid, tid, "hello", None, None)["run"]
    with fake_provider(stop, text_frames("Resumed")) as provider:
        run_async(_run(uid, run, "cancelled"))
        run_async(_run(uid, chat_store.resume_run(uid, run["id"])))
    first, resumed = provider.bodies
    _assert_prefix(first, resumed)
    assert sum(m["content"].count("Current date:") for m in resumed["messages"] if m["role"] == "user") == 1


def test_replay_identity_remains_independent_of_field_order():
    rows = [{"role": "assistant", "content": "", "tools": [{"name": "run_code", "code": "1"}],
             "tool_calls": [{"id": "check", "function": {"name": "run_code", "arguments": "{}"}}]}]
    reordered = json.loads(json.dumps(rows, sort_keys=True))
    assert chat_history.anchors(rows) == chat_history.anchors(reordered)
    assert chat_history.input_hashes(rows) == chat_history.input_hashes(reordered)


def test_a_former_dedicated_thread_rebuilds_its_prefix_from_the_conversation(fresh_db):
    uid, tid = _thread()
    with fake_provider(text_frames("hello")):
        run_async(run_turn(uid, "first", thread=chats.get_thread(uid, tid)))
    rows = chats.get_thread(uid, tid)["messages"]
    old = {"system": "retired prompt", "tools": [], "context": {"assistant": "old"}}
    retained = chat_history.envelope(rows, [{"role": "user", "content": "stale board"}], {}, prompt_snapshot=old)
    db.execute("UPDATE chat_threads SET kind='assistant',retained_history=? WHERE id=?", (retained, tid))
    with fake_provider(text_frames("hi")) as provider:
        run_async(run_turn(uid, "second", thread=chats.get_thread(uid, tid)))
    [body] = provider.bodies
    assert "retired prompt" not in str(body) and "stale board" not in str(body)
    assert [m["content"] for m in body["messages"][1:3]] == ["first", "hello"]
    assert set(chat_tools.HISTORY_TOOL_IDS) <= {t["function"]["name"] for t in body["tools"]}


def test_ordinary_chat_keeps_the_date_only(fresh_db):
    token = stats.display_zone.set(ZoneInfo("America/Los_Angeles"))
    try:
        with fake_provider(text_frames("Hi")) as provider:
            run_async(run_turn(quick_user(), "hello"))
    finally:
        stats.display_zone.reset(token)
    tail = provider.bodies[0]["messages"][-1]["content"]
    assert "Current date:" in tail and " UTC." in tail and "America/Los_Angeles" not in tail
