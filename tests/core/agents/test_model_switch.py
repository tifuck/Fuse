"""A picker change takes effect between requests of one subagent."""
import asyncio

from app import chat_runs, chat_store, chats, context_meter
from app.providers import catalogs
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import fake_provider, frame, run_async, text_frames, tool_call_frames, wait_run
from tests.core.providers._support import source
from tests.core.runs._support import fake_tools, status_provider
from tests.core.threads.test_compaction import _set_window

from ._support import child, coding_user, parent_and_thread, tool_result


def test_switch_during_tool_keeps_the_run_and_its_result(fresh_db, monkeypatch):
    uid = coding_user()
    thread = chats.create_thread(uid, model="offline", tools=["code_none"])
    _set_window(uid, thread["id"], 1_000_000)
    parent = chat_store.start_turn(uid, thread["id"], "go", thread["revision"], None, reasoning_effort="high")["run"]
    worker = child(uid, thread, parent, subagent_type="explore")
    sibling = child(uid, thread, parent)
    ident = worker["id"]
    url = f"/chat/runs/{ident}"
    sid = source("llama", {"base_url": "https://llama.test"})
    catalogs.saved(sid, "llama", ["small"], 300)
    monkeypatch.setattr(context_meter, "model_window", lambda *a, **kw: 32_000)

    async def switch():
        tools.hold()
        task = await chat_runs.start(chat_runs.internal_request(uid), {"id": uid}, worker)
        await asyncio.wait_for(tools.started.wait(), 5)
        try:
            res = client.put(url + "/model", json={"model": "small", "expected": "offline", "generation": ""})
            assert res.status_code == 204, res.text
            pending = client.get(url).json()
            assert (pending["model"], pending["next_model"]) == ("offline", "small")
        finally:
            tools.gate.set()
        await wait_run(task)

    calls = tool_call_frames([("read", "read_file", {"path": "sample"})])
    with web_client() as client, fake_tools() as tools, fake_provider(calls, text_frames("report")) as provider:
        sign_in(client, uid)
        run_async(switch())
        done = client.get(url).json()
    first, second = provider.bodies
    assert first["model"] == "offline" and first["reasoning_effort"] == "high"
    assert second["model"] == "small" and "reasoning_effort" not in second
    assert first["tools"] == second["tools"] and first["prompt_cache_key"] == second["prompt_cache_key"]
    assert len(tools.calls) == 1 and tool_result(second, "read") == "result of read_file"
    assert done["status"] == "completed" and not done["next_model"]
    assert done["message"]["model"] == done["model"] == "small"
    assert done["compaction"]["meter"]["limit"] == 32_000
    assert chat_store.get_run(uid, parent["id"])["request"]["model"] == "offline"
    rows = {r["id"]: r["model"] for r in chat_store.list_thread_agents(uid, parent["thread_id"])}
    assert rows == {ident: "small", sibling["id"]: "offline"}
    assert chat_store.message_child(uid, ident, "continue") == "continued"
    assert chat_store.get_run(uid, ident)["request"]["model"] == "small"


def test_picker_checks_catalog_and_live_leg_and_can_replace_or_cancel(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    ident = child(uid, thread, parent)["id"]
    sid = source("llama", {"base_url": "https://llama.test"})
    catalogs.saved(sid, "llama", ["a", "b", "offline"], 300)

    def pick(model, expected="offline", generation="", run=ident):
        return client.put(f"/chat/runs/{run}/model", json={"model": model, "expected": expected, "generation": generation}).status_code

    with web_client() as client:
        sign_in(client, uid)
        assert pick("a", run=parent["id"]) == 404
        assert pick("unlisted") == 422
        assert pick("a", generation="stale") == 409
        assert pick("a") == pick("a") == 204
        assert pick("b") == 409
        assert pick("b", "a") == 204
        assert pick("offline", "b") == 204
        assert not client.get(f"/chat/runs/{ident}").json()["next_model"]
        assert pick("b") == 204
        chat_store.finish_run(ident, {"content": "already done"}, "completed")
        assert pick("a") == 409
        done = client.get(f"/chat/runs/{ident}").json()
        assert done["model"] == "offline" and not done["next_model"]


def test_switch_back_replays_native_reasoning_only_to_its_own_model(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    original = "devin/first"
    worker = child(uid, thread, parent, model=original)

    def step(target, cid):
        def respond(body):
            chat_store.queue_child_model(uid, worker["id"], target, expected=body["model"], generation="", available={target})
            thought = frame({"choices": [{"index": 0, "delta": {"reasoning_content": "private " + cid}}]})
            return [thought, *tool_call_frames([(cid, "list_dir", {"path": cid})])]
        return respond

    async def run():
        await wait_run(await chat_runs.start(chat_runs.internal_request(uid), {"id": uid}, worker))

    with fake_tools(), fake_provider(step("devin/other", "one"), step(original, "two"), text_frames("done")) as provider:
        run_async(run())
    first, other, back = provider.bodies
    assert first["model"] == back["model"] == original and other["model"] == "devin/other"
    assert not any(m.get("claude_thinking") for m in other["messages"])
    assert [b["thinking"] for m in back["messages"] for b in m.get("claude_thinking", [])] == ["private one"]
    assert [m["tool_call_id"] for m in back["messages"] if m["role"] == "tool"] == ["one", "two"]


def test_first_request_after_switch_can_fall_back_to_text(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    worker = child(uid, thread, parent)

    def switch(body):
        chat_store.queue_child_model(uid, worker["id"], "plain", expected="offline", generation="", available={"plain"})
        return tool_call_frames([("list", "list_dir", {"path": "."})])

    async def run():
        await wait_run(await chat_runs.start(chat_runs.internal_request(uid), {"id": uid}, worker))

    with fake_tools(), status_provider(switch, (400, {"error": {"message": "does not support tools"}}), text_frames("ok")) as provider:
        run_async(run())
    first, rejected, fallback = provider.bodies
    assert first["model"] == "offline" and rejected["model"] == fallback["model"] == "plain"
    assert rejected["tools"] and "tools" not in fallback
    assert chat_store.get_run(uid, worker["id"])["status"] == "completed"
