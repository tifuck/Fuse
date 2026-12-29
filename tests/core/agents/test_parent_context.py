"""What a parent learns about a child's retained context and current work."""
import json
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from app import agents, chat_checkpoint, chat_runs, chat_store, chat_views, chats, context_meter
from tests.core.agents._support import agent_of, child, coding_user, parent_and_thread, routed_provider, set_running, tool_result
from tests.core.helpers import run_async, run_turn, text_frames, tool_call_frames
from tests.core.threads.test_compaction import _set_window


def test_parent_sees_account_trigger_even_below_it_and_after_routing(fresh_db, monkeypatch):
    uid = coding_user()
    chats.set_user_context(uid, compact_at=70)
    spawn = tool_call_frames([("s", "spawn_subagent", {"description": "Audit parser", "prompt": "inspect"})])
    monkeypatch.setattr(context_meter, "model_window", lambda model, *a, **kw: 128_000 if model == "m" else 1_000_000)
    with routed_provider(go=[spawn, text_frames("done")], inspect=[text_frames("report")]) as provider, \
            patch.object(chat_store, "auto_compact_choice", wraps=chat_store.auto_compact_choice) as choice:
        _, run = run_async(run_turn(uid, "go"))
    result = tool_result(provider.bodies["go"][1], "s")
    assert "ctx " in result and "/128k" in result and "auto 70%" in result
    assert sum(bool(c.kwargs.get("child")) for c in choice.call_args_list) == 1
    worker = run["message"]["tools"][0]["child_id"]
    assert agent_of(uid, worker)["wake_sent"] is True
    assert agent_of(uid, worker)["meter"]["auto_at"] == 89_600


@pytest.mark.parametrize("enabled,expected", [(True, "auto 90%"), (False, "auto off")])
def test_small_child_uses_its_own_window_and_effective_reserve(fresh_db, monkeypatch, enabled, expected):
    uid = coding_user()
    chats.set_user_context(uid, compact_at=95)
    thread = chats.create_thread(uid, model="offline")
    _set_window(uid, thread["id"], 1_000_000)
    monkeypatch.setattr(context_meter.settings, "context_auto_compact", enabled)
    monkeypatch.setattr(context_meter.settings, "context_output_reserve", 16_384)
    monkeypatch.setattr(context_meter, "model_window", lambda *a, **kw: 32_000)
    spawn = tool_call_frames([("s", "spawn_subagent", {"description": "Audit", "prompt": "inspect", "model": "small"})])
    with patch.object(agents, "resolve_spawn_model", new=AsyncMock(return_value=("small", ""))), \
            routed_provider(go=[spawn, text_frames("done")], inspect=[text_frames("report")]) as provider:
        run_async(run_turn(uid, "go", thread=thread))
    result = tool_result(provider.bodies["go"][1], "s")
    assert "/32k" in result and expected in result


def _meter(**overrides):
    return {"model": "offline", "used": 16_000, "limit": 32_000, "estimated": True,
            "auto_at": 28_800, "generation": "", **overrides}


def test_followup_join_resume_and_stranded_receipts_use_the_same_snapshot(fresh_db, monkeypatch):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    ident = child(uid, thread, parent, background=True)["id"]
    set_running(ident)
    chat_store.save_child_meter(ident, _meter())
    chat_store.save_turn_progress(ident, [{"role": "user", "content": "inspect"}])
    args = dict(thread_id=parent["thread_id"], parent_run_id=parent["id"])

    def send():
        return run_async(agents.spawn(user={"id": uid}, request=None, **args,
                                      arguments=json.dumps({"task_id": ident, "prompt": "more", "background": True})))[0]

    def join():
        return run_async(agents.get_output(user_id=uid, **args, arguments=json.dumps({"id": ident, "timeout_ms": 0})))[0]

    label = "ctx ~50% 16k/32k, auto 90%"
    assert label in send() and label in join()
    chat_store.finish_run(ident, {"content": "done"}, "completed")
    monkeypatch.setattr(context_meter.settings, "context_auto_compact", False)
    [report] = chat_store.queue_stranded_reports(uid, parent["thread_id"], parent["id"])
    assert label in report and report in join()
    assert chat_store.queue_stranded_reports(uid, parent["thread_id"], parent["id"], [{"content": report}]) == []
    with patch.object(chat_runs, "start", new=AsyncMock(return_value=None)):
        assert "previous " + label in send()
    chat_store.save_child_meter(ident, _meter(used=123))  # late write from the old leg
    assert "previous " + label in join()
    generation = agent_of(uid, ident)["delivery_generation"]
    with patch.object(chat_checkpoint, "_leg_disowned", return_value=True):
        chat_store.save_child_meter(ident, _meter(used=456, generation=generation))
    assert "previous " + label in join()
    chat_store.save_child_meter(ident, _meter(used=24_000, generation=generation, auto_at=0))
    assert "ctx ~75% 24k/32k, auto off" in join()


def test_advice_is_window_aware_and_legacy_receipts_stay_unchanged():
    request = {"model": "offline", "agent": {"meter": _meter()}}
    label = chat_views.child_context_label
    assert label(request) == "ctx ~50% 16k/32k, auto 90%"
    meter = request["agent"]["meter"]
    meter.update(used=27_000)
    assert "prefer fresh" in label(request)
    meter.update(used=500_000, limit=1_000_000, auto_at=900_000, compacted=True)
    assert "compacted; prefer fresh" in label(request)
    meter.pop("generation")
    assert label(request, receipt=True) == "" and "50%" in label(request)
    request["model"] = "other"
    assert label(request) == ""


def test_user_resumes_with_repeated_counts_have_distinct_notices(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    worker = child(uid, thread, parent)
    ident = worker["id"]
    notices = []
    for i in range(2):
        if i:
            chat_store.finish_run(ident, {"content": "done"}, "completed")
            worker = child(uid, thread, parent, resume_from_id=ident)
        generation = worker["request"]["agent"].get("delivery_generation", "")
        chat_store.save_child_meter(ident, _meter(generation=generation))
        chat_store.save_turn_progress(ident, [{"role": "user", "content": "inspect"}])
        chat_store.finish_run(ident, {"content": "", "stopped": True}, "cancelled")
        chat_store.resume_run(uid, ident)
        [notice] = chat_store.take_child_results(parent["id"])
        assert "resume 1" in notice and "previous ctx ~50%" in notice
        notices.append(notice)
        chat_store.save_turn_progress(parent["id"], [{"role": "user", "content": t} for t in notices])
    assert notices[0] != notices[1]


def test_foreground_timeout_reads_the_live_meter_not_the_admission_row(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)

    async def start(request, user, row):
        chat_store.save_child_meter(row["id"], _meter())
        return object()

    with patch.object(chat_runs, "start", new=start), patch.object(agents.run_inbox, "wait_or_arrival", new=AsyncMock(return_value=(False, ""))):
        text, _ = run_async(agents.spawn(user={"id": uid}, request=None, thread_id=parent["thread_id"], parent_run_id=parent["id"],
                                         arguments=json.dumps({"description": "Audit", "prompt": "inspect"})))
    assert "ctx ~50% 16k/32k" in text


def test_scoped_list_reaches_live_descendants_through_omitted_parents(fresh_db):
    uid = coding_user(nested=True)
    thread, root = parent_and_thread(uid)
    lead = child(uid, thread, root, allow_nested_spawn=True)
    middle = child(uid, thread, lead, allow_nested_spawn=True)
    worker = child(uid, thread, middle, allow_nested_spawn=True)
    chat_store.finish_run(middle["id"], {"content": "done"}, "completed")
    child(uid, thread, root, prompt="sibling")
    rows = chat_store.list_thread_agents(uid, root["thread_id"], progress=True)
    with patch.object(chat_store, "list_thread_agents", return_value=[r for r in rows if r["id"] != middle["id"]]):
        text, _ = run_async(agents.list_agents(user_id=uid, thread_id=root["thread_id"], scope_run_id=lead["id"]))
    assert [item["id"] for item in json.loads(text)["live"]] == [worker["id"]]


def test_list_shows_current_plan_and_distinct_top_level_descriptions_only(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    ident = child(uid, thread, parent)["id"]
    set_running(ident)
    chat_store.save_child_meter(ident, _meter(used=550_000, limit=1_000_000, auto_at=900_000))
    tools = [
        {"name": "todo_write", "status": "done", "todos": [
            {"content": "old", "status": "completed"}, {"content": "later", "status": "pending"},
            {"content": "Check parser", "status": "in_progress"}]},
        {"name": "todo_write", "status": "error", "todos": []},
        {"name": "run_terminal_command", "description": "Check syntax", "command": "private", "status": "done"},
        {"name": "run_code", "description": "Read parser", "code": "private", "status": "done"},
        {"name": "run_code", "description": "Read parser", "status": "running"},
        {"name": "read_file", "parent": "t4", "description": "private", "path": "private", "status": "done"},
    ]

    def listed():
        chat_store.checkpoint(ident, {"content": "", "tools": [{"id": f"t{i}", **t} for i, t in enumerate(tools)]})
        text, _ = run_async(agents.list_agents(user_id=uid, thread_id=parent["thread_id"]))
        assert "private" not in text
        return json.loads(text)["live"][0]

    item = listed()
    assert item["current"] == "run_code" and "55% 550k/1M" in item["ctx"]
    assert "1/3" in item["todo"] and "Check parser" in item["todo"]
    assert item["recent"] == ["Read parser", "Check syntax"]
    tools.append({"name": "todo_write", "parent": "t4", "status": "done", "todos": [
        {"content": "old", "status": "completed"}, {"content": "Check parser", "status": "completed"},
        {"content": "later", "status": "in_progress"}]})
    nested = listed()
    assert "2/3" in nested["todo"] and "later" in nested["todo"]
    assert nested["recent"] == ["Read parser", "Check syntax"]
    tools.append({"name": "todo_write", "parent": "t4", "status": "done", "todos": []})
    assert "todo" not in listed()


def test_large_lists_keep_live_ids_inside_the_budget():
    for count in (32, 127):
        ids = [str(uuid4()) for _ in range(count)]
        payload = {"live": [{"id": ident, "status": "running", "description": "d" * 200, "ctx": "50% 16k/32k, auto 90%",
                             "current": "writing", "todo": "t" * 100, "recent": ["r" * 80] * 2} for ident in ids],
                   "finished": [{"id": "done"}], "failed_ids": [str(uuid4()) for _ in range(32)]}
        text = agents._fit_list_json(payload)
        live = json.loads(text)["live"]
        assert len(text) <= 6000
        assert [item if isinstance(item, str) else item["id"] for item in live] == ids
        if count == 32:
            assert all("ctx" in item and "current" in item for item in live)
