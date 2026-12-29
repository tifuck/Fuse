"""A model that refuses tools: the turn falls back to a text-only request
(no wrap-up notice, it never had a tool budget), and later turns go straight
to text-only instead of paying the failing request again."""
from unittest.mock import AsyncMock, patch

from app import chat_checkpoint, chat_recovery, chat_runs, chat_runtime, chat_store, chats, context_meter, db
from app.chat_generation import policy
from tests.core.helpers import frame, quick_user, run_async, run_turn, text_frames, tool_call_frames

from ._support import fake_tools, provider_messages, run_row, settle, status_provider, tool_thread

REFUSED = (400, {"error": {"message": "this model does not support tools"}})


def _nudges(messages):
    return sum(1 for m in messages if m.get("content") == chat_runtime._NUDGE)


def test_a_model_that_refuses_tools_answers_without_the_budget_notice(fresh_db):
    uid = quick_user()
    with patch.dict(policy._capability, clear=True), \
            status_provider(REFUSED, text_frames("Paris.")) as provider:
        thread_id, run = run_async(run_turn(uid, "capital of France?"))

    assert run["status"] == "completed"
    assert provider.bodies[0].get("tools")
    retry = provider.bodies[1]
    assert "tools" not in retry and "tool_choice" not in retry
    assert _nudges(retry["messages"]) == 0
    assert _nudges(provider_messages(run["id"])) == 0
    assert chats.get_thread(uid, thread_id)["messages"][-1]["content"] == "Paris."


def test_code_only_does_not_search_outside_run_code_when_tools_are_refused(fresh_db, monkeypatch):
    from app import code_mode
    from tests.core.agents._support import coding_user

    uid = coding_user()
    monkeypatch.setattr(code_mode, "available", lambda: True)
    monkeypatch.setattr(code_mode.settings, "code_only_models", ".*")
    thread = chats.create_thread(uid, model="offline", tools=["web_search", "code_only"])
    with patch.dict(policy._capability, clear=True), patch("app.search.egress.available", return_value=True), \
            patch("app.search.engine.search_bulk", return_value=[]) as search, \
            status_provider(REFUSED, text_frames("offline")) as provider:
        _, run = run_async(run_turn(uid, "python pathlib", thread=thread))
    assert run["status"] == "completed" and "tools" not in provider.bodies[1]
    assert "Tool mode: Code only" in provider.bodies[0]["messages"][0]["content"]
    search.assert_not_awaited()


def test_the_next_turn_skips_the_request_a_model_refused_tools_on(fresh_db):
    uid = quick_user()
    with patch.dict(policy._capability, clear=True), \
            status_provider(REFUSED, text_frames("one"), text_frames("two")) as provider:
        thread_id, _ = run_async(run_turn(uid, "first"))
        _, run = run_async(run_turn(uid, "second", thread=chats.get_thread(uid, thread_id)))

    assert run["status"] == "completed"
    assert len(provider.bodies) == 3
    assert "tools" not in provider.bodies[2]
    assert _nudges(provider.bodies[2]["messages"]) == 0


def _assert_plain(body, evidence):
    assert "tools" not in body
    assert not any(m["role"] == "tool" or m.get("tool_calls") for m in body["messages"])
    assert any(evidence in str(m.get("content")) for m in body["messages"])


def test_a_chat_that_used_tools_goes_on_as_text_with_a_model_that_refuses_them(fresh_db):
    uid = quick_user()
    thread = tool_thread(uid)
    with patch.dict(policy._capability, clear=True), fake_tools(lambda name, args: "RESULT-7f3a"), status_provider(
        tool_call_frames([("c1", "web_search", {"query": "x"})]), text_frames("one"),
        REFUSED, text_frames("two"), text_frames("three"),
    ) as provider:
        run_async(run_turn(uid, "read it", thread=thread))
        chats.update_thread(uid, thread["id"], tools=[])  # no web search of the fallback's own
        _, run = run_async(run_turn(uid, "and now?", thread=chats.get_thread(uid, thread["id"])))
        run_async(run_turn(uid, "again", thread=chats.get_thread(uid, thread["id"])))

    assert run["status"] == "completed"
    assert len(provider.bodies) == 5
    for body in provider.bodies[3:]:
        _assert_plain(body, "RESULT-7f3a")
    # The stored transcript keeps the real exchange for a model that takes tools.
    assert [m["content"] for m in provider_messages(run["id"]) if m["role"] == "tool"] == ["RESULT-7f3a"]


def test_plain_replay_keeps_preloaded_skill_once_at_its_original_turn():
    rows = [
        {"role": "user", "content": "first task"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "skill_1", "type": "function", "function": {"name": "load_skill", "arguments": '{"name":"example"}'}}]},
        {"role": "tool", "tool_call_id": "skill_1", "content": "skill body"},
        {"role": "assistant", "content": "finished"},
        {"role": "user", "content": "unrelated task"},
    ]
    plain = chat_runtime._plain_rows(rows)
    assert str(plain).count("skill body") == 1
    assert "skill body" in plain[0]["content"] and plain[-1] == rows[-1]


def test_a_restarted_text_only_turn_stays_text_only(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline", tools=[])
    run = chat_store.start_turn(uid, thread["id"], "go on", thread["revision"], None)["run"]
    call = {"id": "c1", "type": "function", "function": {"name": "fetch_url", "arguments": "{}"}}
    chat_checkpoint.save_turn_progress(run["id"], [
        {"role": "user", "content": "read it"}, {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "content": "RESULT-7f3a"}, {"role": "assistant", "content": "one"},
        {"role": "user", "content": "go on"},
    ], extra={"prompt_snapshot": {"system": "sys", "tools": [], "context": {}}})
    db.execute("UPDATE chat_runs SET status='running' WHERE id=?", (run["id"],))

    async def boot():
        chat_recovery.recover_runs()
        await chat_runs.resume_queued(uid)
        await settle()

    with patch.dict(policy._capability, clear=True), status_provider(text_frames("two")) as provider:
        run_async(boot())

    assert run_row(run["id"])["status"] == "completed"
    _assert_plain(provider.bodies[0], "RESULT-7f3a")


def test_a_compaction_does_not_give_refused_tools_back(fresh_db):
    uid = quick_user()
    rows = [{"role": role, "content": f"{role} {n}"} for n in range(6) for role in ("user", "assistant")]
    thread = chats.create_thread(uid, model="offline", messages=rows, tools=[])
    cut_off = [
        frame({"choices": [{"index": 0, "delta": {"content": "part one"}}]}),
        frame({"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}),
        b"data: [DONE]\n\n",
    ]
    summarizer = AsyncMock(return_value="SUMMARY: so far")
    with patch.dict(policy._capability, clear=True), \
            patch.object(context_meter, "should_auto_compact", lambda *a, **k: len(provider.bodies) == 2), \
            patch.object(context_meter, "should_compact", return_value=True), \
            patch.object(chat_runtime, "summarize_conversation", new=summarizer), \
            status_provider(REFUSED, cut_off, text_frames("part two")) as provider:
        _, run = run_async(run_turn(uid, "write it", thread=thread))

    summarizer.assert_awaited_once()
    assert run["status"] == "completed"
    _assert_plain(provider.bodies[2], "SUMMARY: so far")
