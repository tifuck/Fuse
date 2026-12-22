"""Real assistant turns through the isolated JS worker. No live providers or machines."""
import json
from unittest.mock import AsyncMock

import pytest

from app import assistant, assistant_actions, assistant_workspace, chats, code_mode, db
from tests.core.assistant._brain import chat, quiet_board, set_settings, user_texts  # noqa: F401
from tests.core.tools.conftest import _unprivileged_run_code  # noqa: F401
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames


def turn(uid, code, *, calls=None):
    pk = assistant.ensure_thread(uid)
    db.execute("UPDATE chat_threads SET model='offline' WHERE id=?", (pk,))
    calls = calls or [("call-1", "run_code", {"description": "Check workspace status", "code": code})]
    with fake_provider(tool_call_frames(calls), text_frames("Checked.")) as provider:
        _, run = run_async(run_turn(uid, "check status", thread=chats.get_thread(uid, pk)))
    assert run["status"] == "completed"
    messages = provider.bodies[-1]["messages"]
    return [m["content"] for m in messages if m["role"] == "tool"], run["message"]["tools"]


def test_workspace_bridge_is_closed_even_to_raw_worker_calls():
    called = []

    async def unexpected(name, args):
        called.append(name)
        raise AssertionError(name)

    code = '''return [typeof read_file, typeof sh, typeof workspace,
              JSON.parse(await __h.__call('read_file', '{}')).ok,
              JSON.parse(await __h.__call('read_result', '{}')).ok]'''
    text, trace = run_async(code_mode.run(json.dumps({"description": "Inspect exposed helpers", "code": code}),
                                          call=unexpected, assistant=True))
    assert trace["status"] == "done", text
    assert json.loads(text.split("\n[Fuse:")[0]) == ["undefined", "undefined", "function", False, False]
    assert not called


def test_oversize_assistant_result_needs_no_worker_local_handle(monkeypatch):
    def unexpected(*args):
        raise AssertionError("cannot depend on worker-local paging")

    monkeypatch.setattr(code_mode, "keep", unexpected)
    request = {"description": "Return a long result", "code": "'a'.repeat(180000)"}
    text, trace = run_async(code_mode.run(json.dumps(request), call=unexpected, owner=(1, 2), assistant=True))
    assert trace["status"] == "done" and "result clipped" in text and "read_result" not in text


def test_turn_batches_reads_and_returns_public_id(adb):
    uid = quick_user()
    _, target = chat(uid, "Release notes")
    [text], traces = turn(uid, '''const [work, hits] = await Promise.all([
        workspace('list_work'), workspace('find_chat', {query:'Release'})]); return {work, hits}''')
    assert target in text and "Release notes" in text
    assert traces[0]["status"] == "done"
    assert target not in traces[0]["output"]


def test_recent_search_returns_unfinished_work_through_js_and_requires_review(adb):
    uid = quick_user()
    set_settings(uid, level="act")
    pk, target = chat(uid, "Checkout", messages=[{"role": "user", "content": "Fix duplicate orders"},
                                            {"role": "assistant", "content": "Next step: Verify staging."}])
    [text], traces = turn(uid, '''const page = await workspace('search_chats', {hours:24});
      const [item] = page.matches;
      await workspace('send_to_chat', {chat:item.chat, text:'Verify staging.'});
      return {summary:item.unfinished, chat:item.chat, scanned:page.scanned}''')
    assert target in text and "Verify staging" in text and "awaiting_confirmation" in text
    assert json.loads(traces[0]["output"])["proposals"][0]["args"]["chat"] == target
    assert user_texts(pk) == ["Fix duplicate orders"]


def test_direct_actions_and_parallel_top_level_calls_never_execute(adb, monkeypatch):
    uid = quick_user()
    set_settings(uid, level="act")
    pk, target = chat(uid)
    execute = AsyncMock()
    monkeypatch.setattr(assistant_actions, "execute", execute)
    args = {"chat": target, "text": "go"}
    calls = [("a", "send_to_chat", args), ("b", "run_code", {"description": "Send a message",
              "code": f"await workspace('send_to_chat', {json.dumps(args)})"})]
    results, _ = turn(uid, "", calls=calls)
    assert len(results) == 2 and all("not_in_mode" in text for text in results)
    execute.assert_not_awaited()
    assert not user_texts(pk)


def test_concurrent_transcript_and_action_propose_only(adb, monkeypatch):
    uid = quick_user()
    set_settings(uid, level="act")
    pk, target = chat(uid)
    execute = AsyncMock()
    monkeypatch.setattr(assistant_actions, "execute", execute)
    [text], traces = turn(uid, f'''await Promise.all([
        workspace('send_to_chat', {{chat:'{target}',text:'Continue testing'}}),
        workspace('read_chat', {{chat:'{target}'}})])''')
    assert "awaiting_confirmation" in text
    proposal, = json.loads(traces[0]["output"])["proposals"]
    assert proposal["args"]["text"] == "Continue testing" and proposal["sig"]
    execute.assert_not_awaited()
    assert not user_texts(pk)


def test_invalid_arguments_abort_staged_action_with_recovery_hint(adb, monkeypatch):
    uid = quick_user()
    set_settings(uid, level="act")
    pk, target = chat(uid)
    execute = AsyncMock()
    monkeypatch.setattr(assistant_actions, "execute", execute)
    [text], _ = turn(uid, f'''await workspace('send_to_chat', {{chat:'{target}',text:'go'}});
                            await workspace('read_chat', {{chat:'{target}',count:2}})''')
    assert "invalid_arguments" in text and "unexpected field: count" in text and "last_n" in text
    execute.assert_not_awaited()
    assert not user_texts(pk)


def test_the_same_change_written_differently_runs_once_in_a_run(adb, monkeypatch):
    uid = quick_user()
    set_settings(uid, level="act")
    _, public = chat(uid)
    execute = AsyncMock(return_value="Sent.")
    monkeypatch.setattr(assistant_actions, "_execute", execute)
    batch = assistant_workspace.Batch(uid, assistant.ensure_thread(uid), {"run_id": "run-1"})

    def send(**args):
        batch.pending = ("send_to_chat", {"chat": public, **args})
        return run_async(batch.commit())["state"]

    assert send(text="Run the tests") == "dispatched"
    for same in ({}, {"mode": "queue"}, {"delivery": "await"}, {"project": "standalone"}):
        with pytest.raises(assistant_actions.ActionError, match="already requested"):
            send(text=" Run the tests\n", **same)
    assert send(text="Run the linter") == send(text="Run the tests", delivery="background") == "dispatched"
    assert execute.await_count == 3


def test_mid_turn_compaction_preserves_signed_pending_outcome_and_workspace(adb, monkeypatch):
    from app import assistant_memory, context_meter

    uid = quick_user()
    set_settings(uid, level="suggest")
    pk, public = chat(uid)
    tid = assistant.ensure_thread(uid)
    db.execute("UPDATE chat_threads SET model='offline' WHERE id=?", (tid,))
    clock = iter((False, False, True))
    monkeypatch.setattr(context_meter, "should_auto_compact", lambda *a, **k: next(clock, False))
    monkeypatch.setattr(context_meter, "should_compact", lambda *a, **k: True)
    writer = AsyncMock(return_value="- 2026-12-19: The user asked to continue testing.")
    monkeypatch.setattr(assistant_memory, "write_notes", writer)
    action = {"description": "Propose follow up", "code": f"await workspace('send_to_chat', {{chat:'{public}',text:'Test'}})"}
    with fake_provider(tool_call_frames([("a", "run_code", action)]), text_frames("Ready to review.")) as provider:
        _, run = run_async(run_turn(uid, "continue testing", thread=chats.get_thread(uid, tid)))
    writer.assert_awaited()
    initial, compacted = provider.bodies
    assert initial["tools"] == compacted["tools"]
    assert initial["messages"][0] == compacted["messages"][0]
    assert "Coordinate only" in compacted["messages"][0]["content"]
    card, = json.loads(run["message"]["tools"][0]["output"])["proposals"]
    replay = json.dumps(compacted["messages"])
    assert "awaiting_confirmation" in replay and card["id"] in replay and card["sig"] not in replay
    assert not user_texts(pk)


def test_vision_turn_inspects_five_and_presents_only_two(adb):
    from app import assistant_media
    from tests.core.threads._support import image_attachment

    uid = quick_user()
    settings = set_settings(uid, level="read")
    _, public = chat(uid, messages=[{"role": "user", "content": "", "attachments": [image_attachment(i)]}
                                    for i in range(5)])
    tid = assistant.ensure_thread(uid)
    db.execute("UPDATE chat_threads SET model='offline' WHERE id=?", (tid,))
    images = assistant_media.recent(uid, settings, public)
    selection = [images[3]["id"], images[1]["id"]]
    inspect = {"description": "Inspect recent screenshots", "code": f"await workspace('recent_images', {{chat:'{public}'}})"}
    show = {"description": "Show selected screenshots",
            "code": f"await workspace('present_images', {{chat:'{public}',ids:{json.dumps(selection)}}})"}
    with fake_provider(tool_call_frames([("a", "run_code", inspect)]), tool_call_frames([("b", "run_code", show)]),
                       text_frames("Here are the two changes.")) as provider:
        _, run = run_async(run_turn(uid, "show recent progress", thread=chats.get_thread(uid, tid)))
    parts = provider.bodies[1]["messages"][-1]["content"]
    assert len([part for part in parts if part["type"] == "image_url"]) == 5
    inspected, shown = run["message"]["tools"]
    assert json.loads(inspected["output"])["images"] == []
    urls = [img["url"] for img in json.loads(shown["output"])["images"]]
    assert urls == [images[3]["url"], images[1]["url"]]
    assert "base64" not in json.dumps(run["message"])


def test_workspace_scope_survives_new_schema_build():
    settings = {**assistant.default_settings(), "level": "off"}
    schema, question = assistant_workspace.schemas(settings, "off")
    assert schema["function"]["description"].splitlines()[1:] == [
        "recall_conversation {query?:string, before?:string, after?:string, limit?:1..20}"]
    assert question["function"]["name"] == "ask_user"
