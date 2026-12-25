"""Canonical history: the next turn replays the provider rows that were
really sent, whatever the page re-serializes, while explicit edits and
deletions stay effective and runs never leak across accounts."""
import copy
from unittest.mock import patch

from app import chat_history, chat_runs, chat_store, chats, db
from app.chat_generation import policy
from tests.core.helpers import fake_provider, make_user, run_async, run_turn, text_frames, tool_call_frames, wait_run
from tests.core.runs._support import status_provider

from ._support import fake_tools, image_attachment, pk

RESULT = "RESULT-7f3a: the exact tool output the model saw"
RECOVERED = "Recovered historical tool trace"


def _tool_turn(uid, thread=None):
    """One finished turn with a web_search round; returns the thread view."""
    thread = thread or chats.create_thread(uid, model="offline", tools=["web_search"])
    with fake_tools(lambda name, args: RESULT), fake_provider(
        tool_call_frames([("call_1", "web_search", {"query": "fuse"})]),
        text_frames("first answer"),
    ):
        thread_id, run = run_async(run_turn(uid, "look it up", thread=thread))
    assert run["status"] == "completed"
    return chats.get_thread(uid, thread_id)


def _next_turn(uid, thread):
    with fake_provider(text_frames("second answer")) as provider:
        run_async(run_turn(uid, "and then?", thread=chats.get_thread(uid, thread["id"])))
    return provider.bodies[0]["messages"]


def _tool_rows(sent):
    return [m for m in sent if m.get("role") == "tool"]


def test_a_page_save_keeps_the_exact_tool_round_for_replay(fresh_db):
    uid = make_user()
    thread = _tool_turn(uid)
    # The page sends back its settled, clipped view of every row.
    page = copy.deepcopy(thread["messages"])
    trace = page[-1]["tools"][0]
    trace["output"] = "RESULT-7f3a…"
    for key in ("arguments", "summary", "preview"):
        trace.pop(key, None)
    saved = chats.update_thread(uid, thread["id"], messages=page, expected_revision=thread["revision"])
    assert saved["revision"] > thread["revision"]

    sent = _next_turn(uid, thread)

    assert [m["content"] for m in _tool_rows(sent)] == [RESULT]
    assert not any(RECOVERED in str(m.get("content")) for m in sent)
    assert any(m.get("role") == "assistant" and m.get("content") == "first answer" for m in sent)


def test_deleting_a_trace_or_editing_a_prompt_is_respected(fresh_db):
    uid = make_user()
    thread = _tool_turn(uid)
    page = copy.deepcopy(thread["messages"])
    page[0]["content"] = "look it up, but politely"
    page[-1]["tools"] = []
    page[-1]["segments"] = [s for s in page[-1].get("segments") or [] if s.get("type") != "tool"]
    chats.update_thread(uid, thread["id"], messages=page, expected_revision=thread["revision"])

    sent = _next_turn(uid, thread)

    assert _tool_rows(sent) == []
    assert not any(RESULT in str(m.get("content")) for m in sent)
    users = [m["content"] for m in sent if m.get("role") == "user"]
    assert users[0].startswith("look it up, but politely")
    assert not any(u.startswith("look it up\n") or u == "look it up" for u in users)


def test_copied_message_ids_do_not_recover_another_accounts_runs(fresh_db):
    owner, other = make_user("owner@core.test"), make_user("other@core.test")
    source = _tool_turn(owner)
    # Same message ids, another account: the owner's run transcripts stay private.
    stolen = chats.create_thread(other, model="offline", tools=["web_search"], messages=source["messages"])
    assert [m["id"] for m in stolen["messages"]] == [m["id"] for m in source["messages"]]

    sent = _next_turn(other, stolen)

    assert not any(RESULT == m.get("content") for m in _tool_rows(sent))
    assert not any(RESULT in str(m.get("content")) and RECOVERED not in str(m.get("content")) for m in sent)


async def _turn_with_attachment(uid, thread, text, attachment):
    run = chat_store.start_turn(uid, thread["id"], text, thread["revision"], None,
                                attachments=[attachment])["run"]
    task = await chat_runs.start(chat_runs.internal_request(uid), {"id": uid}, run)
    await wait_run(task)


def test_rebuilding_a_turn_matches_the_decorated_image_prompt_but_not_an_edited_image(fresh_db):
    uid = make_user()
    thread = chats.create_thread(uid, model="offline", tools=["web_search"])
    with fake_tools(lambda name, args: RESULT), fake_provider(
        tool_call_frames([("call_1", "web_search", {"query": "fuse"})]), text_frames("first answer"),
    ):
        run_async(_turn_with_attachment(uid, thread, "look it up", image_attachment(1)))

    tid = pk(uid, thread["id"])
    with db.tx() as conn:
        rows = chats.parse_messages(conn.execute("SELECT messages FROM chat_threads WHERE id=?", (tid,)).fetchone()[0])
        restored, info = chat_history.build(conn, uid, tid, rows, {}, retained={})
        assert info["recovered_turns"] == 1 and [m["content"] for m in _tool_rows(restored)] == [RESULT]
        rows[0]["attachments"] = [image_attachment(2)]
        _, info = chat_history.build(conn, uid, tid, rows, {}, retained={})
        assert info["recovered_turns"] == 0


def test_text_only_search_sends_the_question_without_session_data_or_files(fresh_db):
    uid = make_user()
    thread = chats.create_thread(uid, model="offline", tools=["web_search"])
    attachment = {"kind": "text", "mime": "text/plain", "name": "notes.txt", "data": "private notes"}
    refused = (400, {"error": {"message": "this model does not support tools"}})

    with patch.dict(policy._capability, clear=True), patch("app.search.egress.available", return_value=True), \
            patch("app.search.engine.search_bulk", return_value=[]) as search, \
            status_provider(refused, text_frames("one"), text_frames("two")) as provider:
        run_async(_turn_with_attachment(uid, thread, "python pathlib", attachment))
        run_async(run_turn(uid, "python tempfile", thread=chats.get_thread(uid, thread["id"])))

    assert [call.args[0] for call in search.await_args_list] == [["python pathlib"], ["python tempfile"]]
    sent = str(provider.bodies[1]["messages"][-1]["content"])
    assert "private notes" in sent and "[Fuse session context" in sent


def _grep_call(ident):
    return {"id": ident, "type": "function", "function": {"name": "grep", "arguments": "{}"}}


def test_a_call_id_recycled_in_a_later_round_is_renamed_with_its_result():
    rows = [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "", "tool_calls": [_grep_call("call_1")]},
        {"role": "tool", "tool_call_id": "call_1", "content": "first"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "two"},
        {"role": "assistant", "content": "", "tool_calls": [_grep_call("call_1")]},
        {"role": "tool", "tool_call_id": "call_1", "content": "second"},
    ]

    out = chat_history.for_model(rows, "offline")

    renamed = out[5]["tool_calls"][0]["id"]
    assert out[1]["tool_calls"][0]["id"] == out[2]["tool_call_id"] == "call_1"
    assert renamed.startswith("fuse_") and out[6]["tool_call_id"] == renamed
    assert rows[5]["tool_calls"][0]["id"] == "call_1"


def test_many_recycled_ids_keep_the_cached_prefix_without_quadratic_rehashing():
    rows = []
    for n in range(100):
        rows.extend([{"role": "assistant", "tool_calls": [_grep_call("call_1")]},
                     {"role": "tool", "tool_call_id": "call_1", "content": str(n)}])
    prefix = chat_history.for_model(rows[:100], "offline")
    with patch.object(chat_history.hashlib, "sha256", wraps=chat_history.hashlib.sha256) as digest:
        out = chat_history.for_model(rows, "offline")
    assert digest.call_count <= len(rows)
    assert out[:100] == prefix
    ids = [m["tool_calls"][0]["id"] for m in out[::2]]
    assert len(set(ids)) == 100
    assert ids == [m["tool_call_id"] for m in out[1::2]]


def test_a_duplicate_call_id_with_one_result_answers_the_other_call_before_the_next_row():
    rows = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [_grep_call("dup"), _grep_call("dup")]},
        {"role": "tool", "tool_call_id": "dup", "content": "only one"},
        {"role": "user", "content": "next"},
    ]

    out = chat_history.for_model(rows, "offline")

    first, second = (call["id"] for call in out[1]["tool_calls"])
    assert first == "dup" and second.startswith("fuse_")
    assert [(m["role"], m.get("tool_call_id"), m["content"]) for m in out[2:]] == [
        ("tool", "dup", "only one"), ("tool", second, chat_history.NO_RESULT), ("user", None, "next")]


def test_the_text_only_fallback_alternates_roles_and_writes_listed_tool_output_as_text():
    calls = [{"id": f"c{i}", "type": "function", "function": {"name": "grep", "arguments": "{}"}} for i in (1, 2)]
    rows = chat_history.text_only([
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "look"},
        {"role": "assistant", "content": "checking", "tool_calls": calls},
        {"role": "tool", "tool_call_id": "c1", "content": [{"type": "text", "text": "one"}]},
        {"role": "tool", "tool_call_id": "c2", "content": "two"},
        {"role": "assistant", "content": "done"},
    ])

    assert [r["role"] for r in rows] == ["system", "user", "assistant", "user", "assistant"]
    folded = rows[3]["content"]
    assert folded.startswith("[Historical tool calls") and "]\none\n\n[" in folded and folded.endswith("]\ntwo")
