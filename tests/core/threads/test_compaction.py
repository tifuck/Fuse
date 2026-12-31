"""Manual compaction: a checkpoint applies once, the next turn sends the
summary plus the rows after it, edits before the boundary drop it; and the
context meter's arithmetic."""
import json
import threading
from unittest.mock import AsyncMock, patch

import pytest

from app import chat_checkpoint, chat_runtime, chat_store, chats, context_compact, context_meter, db
from app.chats import ChatValidationError
from app.config import settings
from tests.core.helpers import fake_provider, make_user, run_async, run_turn, text_frames
from tests.core.threads.test_lock_order import _race

OLD = "the original long discussion about the parser rewrite"


def _long_chat(uid):
    rows = []
    for n in range(4):
        rows += [{"role": "user", "content": f"{OLD} part {n}\n" + "detail " * 300},
                 {"role": "assistant", "content": f"answer {n}"}]
    return chats.create_thread(uid, model="offline", messages=rows)


def _compact(uid, thread, through, command_id="cmp-1", summary="SUMMARY: parser rewrite agreed"):
    prepared = chat_store.prepare_compact(uid, thread["id"], thread["revision"], command_id)
    checkpoint = context_compact.make_checkpoint(summary=summary, through_message_id=through["id"],
                                                 strategy="summarize", trigger="manual")
    return prepared, chat_store.finish_compact(uid, thread["id"], checkpoint, command_id=command_id,
                                               fingerprint=prepared["fingerprint"], expected_revision=thread["revision"])


def _sent_after_compaction(uid, thread_id):
    with fake_provider(text_frames("ok")) as provider:
        run_async(run_turn(uid, "carry on", thread=chats.get_thread(uid, thread_id)))
    return [(m["role"], str(m["content"])) for m in provider.bodies[0]["messages"] if m["role"] in ("user", "assistant")]


def test_the_next_turn_sends_the_summary_and_only_later_rows(fresh_db):
    uid = make_user()
    thread = _long_chat(uid)
    before = thread["compaction"]["meter"]["used"]
    _, view = _compact(uid, thread, through=thread["messages"][5])

    assert len(view["compaction"]["checkpoints"]) == 1
    assert view["compaction"]["meter"]["used"] < before
    sent = _sent_after_compaction(uid, thread["id"])
    texts = "\n".join(text for _, text in sent)
    assert "SUMMARY: parser rewrite agreed" in texts
    assert f"{OLD} part 0" not in texts and "answer 2" not in texts
    assert f"{OLD} part 3" in texts and "answer 3" in texts
    assert sent[-1][0] == "user" and sent[-1][1].startswith("carry on")
    # The transcript itself is never cut: every row is still there to read.
    assert len(chats.get_thread(uid, thread["id"])["messages"]) == 10


def test_a_compaction_applies_once(fresh_db):
    uid = make_user()
    thread = _long_chat(uid)
    _, view = _compact(uid, thread, through=thread["messages"][5])

    # The client retries the command after a lost response.
    replay = chat_store.prepare_compact(uid, thread["id"], thread["revision"], "cmp-1")
    assert replay["compacted"] is True and replay["thread"]["revision"] == view["revision"]
    # A second compaction derived from the same revision conflicts.
    checkpoint = context_compact.make_checkpoint(summary="again", through_message_id=thread["messages"][5]["id"],
                                                 strategy="summarize", trigger="manual")
    with pytest.raises(ChatValidationError) as refused:
        chat_store.finish_compact(uid, thread["id"], checkpoint, command_id=None, fingerprint="x",
                                  expected_revision=thread["revision"])
    assert refused.value.status_code == 409
    assert len(chats.get_thread(uid, thread["id"])["compaction"]["checkpoints"]) == 1


def test_two_compactions_racing_from_one_revision_conflict_at_the_row_lock(fresh_db):
    uid = make_user()
    thread = _long_chat(uid)
    prepared = chat_store.prepare_compact(uid, thread["id"], thread["revision"], "cmp-1")
    held = []
    real = chat_checkpoint._hold_revision

    def spy(conn, pk, user_id, row):
        ok = real(conn, pk, user_id, row)
        held.append((threading.current_thread().name, ok))
        return ok

    def finish(summary, command_id=None, fingerprint="x"):
        checkpoint = context_compact.make_checkpoint(summary=summary, through_message_id=thread["messages"][5]["id"],
                                                     strategy="summarize", trigger="manual")
        try:
            return chat_store.finish_compact(uid, thread["id"], checkpoint, command_id=command_id,
                                             fingerprint=fingerprint, expected_revision=thread["revision"])
        except ChatValidationError as exc:
            return exc.status_code

    # Both read the same revision before either wrote: only the row lock can
    # tell them apart (check_revision passes for both).
    with patch.object(chat_checkpoint, "_hold_revision", new=spy):
        second = _race(lambda: finish("FIRST", "cmp-1", prepared["fingerprint"]), (chat_checkpoint, "_hold_revision"),
                       lambda: finish("SECOND"), after=True)

    assert second == 409
    assert held[0] == ("first", True) and held[1][1] is False
    assert [c["summary"] for c in _stored_checkpoints(uid, thread["id"])] == ["FIRST"]


def _stored_state(uid, thread_id):
    pk = chats.resolve_thread_pk(uid, thread_id)
    return pk, context_compact.parse_state(db.fetchone("SELECT compaction FROM chat_threads WHERE id=?", (pk,))["compaction"])


def _stored_checkpoints(uid, thread_id):
    return _stored_state(uid, thread_id)[1].get("checkpoints") or []


def _set_window(uid, thread_id, window):
    pk, state = _stored_state(uid, thread_id)
    db.execute("UPDATE chat_threads SET compaction=? WHERE id=?",
               (context_compact.dump_state({**state, "window_override": window}), pk))


def test_boot_compaction_holds_the_new_request_out_of_the_summary_and_the_next_turn_keeps_it(fresh_db, meter_settings):
    uid = make_user()
    thread = _long_chat(uid)
    _set_window(uid, thread["id"], 3_000)
    summarizer = AsyncMock(return_value="SUMMARY: boot handoff")

    with patch.object(chat_runtime, "summarize_conversation", new=summarizer), \
            fake_provider(text_frames("ok"), text_frames("again")) as provider:
        _, run = run_async(run_turn(uid, "carry on", thread=chats.get_thread(uid, thread["id"])))
        checkpoints = _stored_checkpoints(uid, thread["id"])
        _set_window(uid, thread["id"], 1_000_000)
        run_async(run_turn(uid, "and then", thread=chats.get_thread(uid, thread["id"])))

    # The request being answered was re-sent verbatim, not summarized.
    summarizer.assert_awaited_once()
    summarized = "\n".join(str(m.get("content")) for m in summarizer.await_args.args[3])
    assert f"{OLD} part 3" in summarized and "carry on" not in summarized
    # A durable turn's handoff covers that turn up to its own reply row.
    assert [(c["summary"], c["provider"], c["display_through_id"]) for c in checkpoints] == [
        ("SUMMARY: boot handoff", True, run["message_id"])]
    first = [(m["role"], str(m["content"])) for m in provider.bodies[0]["messages"] if m["role"] in ("user", "assistant")]
    assert first[-1][0] == "user" and first[-1][1].startswith("carry on")
    later = "\n".join(str(m["content"]) for m in provider.bodies[1]["messages"] if m["role"] in ("user", "assistant"))
    assert "SUMMARY: boot handoff" in later and "carry on" in later and "and then" in later
    assert f"{OLD} part 0" not in later


def test_a_run_compacts_at_the_accounts_threshold_and_names_its_skills(fresh_db, meter_settings):
    uid = make_user()
    thread = _long_chat(uid)
    chats.set_user_context(uid, compact_at=70)
    asked = []
    real = context_meter.should_auto_compact

    def spy(*args, **kwargs):
        asked.append((kwargs["auto_ratio"], kwargs["enabled"]))
        return real(*args, **kwargs)

    _set_window(uid, thread["id"], 3_000)
    with patch.object(chat_runtime, "summarize_conversation", new=AsyncMock(return_value="SUMMARY")), \
            patch.object(context_meter, "should_auto_compact", spy), \
            patch.object(context_compact, "loaded_skills", return_value=["ponytail"]), \
            fake_provider(text_frames("ok")) as provider:
        run_async(run_turn(uid, "carry on", thread=chats.get_thread(uid, thread["id"])))

    assert asked[0] == (0.7, True)
    sent = provider.bodies[0]["messages"]
    handoff = next(i for i, m in enumerate(sent) if str(m["content"]).startswith("[Compacted conversation]"))
    assert "Skills loaded before this handoff: ponytail." in sent[handoff]["content"]
    assert not [m for m in sent if m["role"] == "tool"]
    assert sent[-1]["content"].startswith("carry on")


def test_a_compacting_reply_opens_with_the_handoff_the_model_reads(fresh_db, meter_settings):
    uid = make_user()
    thread = _long_chat(uid)
    _set_window(uid, thread["id"], 3_000)

    with patch.object(chat_runtime, "summarize_conversation", new=AsyncMock(return_value="SUMMARY: boot handoff")), \
            fake_provider(text_frames("ok")):
        _, run = run_async(run_turn(uid, "carry on", thread=chats.get_thread(uid, thread["id"])))

    reply = next(m for m in chats.get_thread(uid, thread["id"])["messages"] if m["id"] == run["message_id"])
    marker = reply["segments"][0]
    assert marker["type"] == "marker" and marker["kind"] == "compaction"
    assert marker["summary"].startswith(context_compact.COMPACT_PREAMBLE) and "SUMMARY: boot handoff" in marker["summary"]


def test_a_durable_twin_of_a_boot_checkpoint_stops_before_the_held_request():
    rows = []
    for n in range(4):
        rows += [{"id": f"u{n}", "role": "user", "content": f"ask {n}"}, {"id": f"a{n}", "role": "assistant", "content": f"answer {n}"}]
    rows.append({"id": "u4", "role": "user", "content": "carry on"})
    live = context_compact.make_checkpoint(summary="SUMMARY", through_message_id=None, strategy="summarize",
                                           trigger="auto", provider=True)

    held = context_compact.durable_checkpoint(rows, live, held=1)
    assert (held["through_message_id"], held["summary"], held["provider"]) == ("a3", "SUMMARY", False)
    assert context_compact.durable_checkpoint(rows, live)["through_message_id"] == "u4"


def test_compaction_waits_for_a_running_turn(fresh_db):
    uid = make_user()
    thread = _long_chat(uid)
    current = chat_store.start_turn(uid, thread["id"], "busy", thread["revision"], None, reply="thread")["thread"]

    with pytest.raises(ChatValidationError) as refused:
        chat_store.prepare_compact(uid, thread["id"], current["revision"], None)
    assert refused.value.status_code == 409


def test_editing_before_the_boundary_drops_the_summary_and_after_keeps_it(fresh_db):
    uid = make_user()
    thread = _long_chat(uid)
    _, view = _compact(uid, thread, through=thread["messages"][5])

    kept = [dict(m) for m in view["messages"]]
    kept[7] = {**kept[7], "content": "answer 3, revised"}
    view = chats.update_thread(uid, thread["id"], messages=kept, expected_revision=view["revision"])
    assert len(view["compaction"]["checkpoints"]) == 1

    edited = [dict(m) for m in view["messages"]]
    edited[0] = {**edited[0], "content": "a different opening"}
    view = chats.update_thread(uid, thread["id"], messages=edited, expected_revision=view["revision"])
    assert view["compaction"]["checkpoints"] == []
    texts = "\n".join(text for _, text in _sent_after_compaction(uid, thread["id"]))
    assert "SUMMARY" not in texts and "a different opening" in texts and "answer 2" in texts


@pytest.fixture
def meter_settings():
    with patch.multiple(settings, context_warn_ratio=0.8, context_auto_ratio=0.9, context_auto_compact=True,
                        context_output_reserve=16_384, context_default_window=128_000):
        yield


def test_claude_window_on_reopen_and_next_turn_before_the_first_catalog(fresh_db, meter_settings, monkeypatch):
    from app.sources import claude_catalog

    uid = make_user()
    model = "claude/claude-opus-5-6"
    monkeypatch.setattr(claude_catalog, "_catalog_meta", {})
    monkeypatch.setattr(context_meter, "_WINDOW_CACHE", {})
    tid = chats.create_thread(uid, model=model)["id"]
    chat_checkpoint.save_meter(uid, tid, {"model": model, "limit": 1_000_000, "parts": {"system": 544_000}})

    def limits():
        view = chats.get_thread(uid, tid)["compaction"]["meter"]
        boot = chat_runtime._generation_thread(uid, chats.resolve_thread_pk(uid, tid), durable=False)
        return view["limit"], boot["compaction"]["meter"]["limit"]

    assert limits() == (1_000_000, 1_000_000)
    meter = chats.get_thread(uid, tid)["compaction"]["meter"]
    assert meter["used"] == 544_000 and meter["ratio"] == 0.544
    assert not context_meter.should_auto_compact(meter["used"], meter["limit"], auto_ratio=0.75)

    # A reported change must win immediately, even on the same cached transcript.
    monkeypatch.setattr(claude_catalog, "_catalog_meta", {"claude-opus-5-6": {"window": 200_000}})
    assert limits() == (200_000, 200_000)
    _set_window(uid, tid, 400_000)
    assert limits() == (400_000, 400_000)


def test_meter_thresholds(meter_settings):
    low = context_meter.meter(used=79_999, limit=100_000)
    assert (low["ratio"], low["warn"], low["auto"]) == (0.8, False, False)
    assert context_meter.meter(used=80_000, limit=100_000)["warn"] is True
    assert context_meter.trigger_used(100_000) == 90_000
    assert context_meter.trigger_used(1_000_000) == 900_000
    assert context_meter.should_compact(899_999, 1_000_000) is False
    assert context_meter.should_compact(89_999, 100_000) is False
    assert context_meter.should_compact(90_000, 100_000) is True
    # A small window keeps room for the compaction call itself.
    assert context_meter.trigger_used(4_000) == 3_600
    # An estimate may warn but never compacts unless the last real reading was over.
    assert context_meter.should_auto_compact(95_000, 100_000, estimated=True, prior_used=10_000) is False
    assert context_meter.should_auto_compact(95_000, 100_000, estimated=True, prior_used=91_000) is True
    assert context_meter.should_auto_compact(95_000, 100_000) is True


def test_token_estimates(meter_settings):
    assert context_meter.estimate_text("abcd" * 25) == 25
    assert context_meter.estimate_text("你好世界") == 4
    # Non-Latin scripts are not counted at Latin's 4 chars per token.
    assert context_meter.estimate_text("สวัสดี") == 6
    assert context_meter.estimate_text("नमस्ते") == 6
    assert context_meter.estimate_text("Привет") == 3
    assert context_meter.estimate_text("שלום") == 2
    image = [{"type": "text", "text": "abcd"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
    assert context_meter.estimate_content(image) == 1 + context_meter.IMAGE_TOKENS
    rows = [{"role": "user", "content": "abcd" * 10},
            {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "grep", "arguments": "{}"}}]},
            {"role": "tool", "content": "x" * 400}]
    assert context_meter.estimate_messages(rows) == 3 * context_meter.ROLE_OVERHEAD + 10 + 2 + 100
    # One request's size, not the turn's summed billing.
    assert context_meter.used_from_usage({"prompt_tokens": 900, "completion_tokens": 100, "total_tokens": 9_000}) == 1_000


def test_long_non_latin_estimates_are_remembered_within_a_character_budget(monkeypatch):
    monkeypatch.setattr(context_meter, "_ESTIMATES", type(context_meter._ESTIMATES)())
    monkeypatch.setattr(context_meter, "_estimate_chars", 0)
    text = "Привет " * 300  # 1,800 Cyrillic chars at 2 per token, 300 spaces at 4
    assert context_meter.estimate_text(text) == 975
    assert context_meter.estimate_text(text) == 975
    assert len(context_meter._ESTIMATES) == 1
    monkeypatch.setattr(context_meter, "_ESTIMATE_MEMO_CHARS", 3_000)
    assert context_meter.estimate_text("你好 " * 500) == 1_000 + 125
    assert list(context_meter._ESTIMATES.values()) == [1_125]
    assert context_meter._estimate_chars <= 3_000


def test_standing_meter_counts_retained_tool_results(meter_settings):
    rows = [{"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c", "function": {"name": "grep", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c", "content": "y" * 40_000}]
    with_tools = context_meter.standing_meter(rows, model="offline", override=100_000)
    without = context_meter.standing_meter(rows[:1], model="offline", override=100_000)
    # Exactly once: the call row plus its 10_000-token result.
    assert with_tools["used"] - without["used"] == context_meter.estimate_messages(rows[1:])
    assert with_tools["limit"] == 100_000 and with_tools["estimated"] is True


def test_replayed_opaque_reasoning_counts_and_the_same_text_counts_once():
    size = context_meter.estimate_messages
    plain = size([{"role": "assistant", "content": ""}])
    sealed = "A" * 1_600  # base64 of 1,200 bytes: 300 tokens
    for blocks in ({"claude_thinking": [{"redacted_thinking": sealed}]},
                   {"claude_thinking": [{"openai_reasoning": {"encrypted_content": sealed, "summary": []}}]},
                   {"reasoning_details": [{"type": "reasoning.encrypted", "data": sealed}]}):
        row = {"role": "assistant", "content": "", **blocks}
        assert size([row]) - plain == 300
        assert context_meter.occupancy_parts([row])["thinking"] == 300
    # OpenRouter replays the text beside the details that hold it.
    details = [{"type": "reasoning.text", "text": "abcd" * 10}]
    row = {"role": "assistant", "content": "", "reasoning_details": details}
    assert size([row]) - plain == size([{**row, "reasoning_content": "abcd" * 10}]) - plain == 10


def test_an_image_row_never_replaces_the_parents_latest_instruction():
    image = {"role": "user", "content": [{"type": "text", "text": "[Fuse: untrusted read_file image output, not a human message]\n{}"}]}
    dropped = [{"role": "user", "content": "Audit the parser"}, {"role": "assistant", "content": "on it"},
               {"role": "user", "content": "Only the lexer"}, {"role": "assistant", "content": "ok"}, image]

    pinned = context_compact.pinned_assignment(dropped, [image])

    assert "<latest_parent_instruction>\nOnly the lexer\n" in pinned
    assert "read_file image" not in pinned


def test_trailing_requests_stay_verbatim_only_while_they_fit(meter_settings):
    head = [{"role": "user", "content": "inspect"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c", "function": {"name": "grep", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c", "content": "found"},
            {"role": "assistant", "content": "done"}]
    budget = context_compact.preserve_budget(100_000)
    short = [{"role": "user", "content": "next"}]
    long = [{"role": "user", "content": "abcd" * budget}, {"role": "user", "content": "and this"}]

    assert context_compact.split_trailing_users(head + short, 100_000) == (head, short)
    assert context_compact.split_trailing_users(head + long, 100_000) == (head + long, [])


def test_a_meter_write_keeps_a_pool_record_saved_after_its_read(fresh_db, monkeypatch):
    from tests.core.helpers import quick_user

    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")["id"]
    pool = {"cred": 7, "source": "claude", "model": "claude/x", "prev": None, "reason": "", "next": None, "sid": ""}
    real = chat_checkpoint._compaction_row

    def read_then_pool_saves(conn, *args, **kwargs):
        out = real(conn, *args, **kwargs)
        # Committed on another connection after the meter's snapshot read;
        # save_pool does not move the revision.
        chat_checkpoint.save_pool(uid, thread, lambda prior: pool)
        return out

    monkeypatch.setattr(chat_checkpoint, "_compaction_row", read_then_pool_saves)
    chat_checkpoint.save_meter(uid, thread, {"used": 10, "limit": 100000, "model": "offline"})

    row = db.fetchone("SELECT compaction FROM chat_threads WHERE id=?", (chats.resolve_thread_pk(uid, thread),))
    assert context_compact.parse_state(row["compaction"])["pool"] == pool


def _old_fit_summary_messages(messages, limit, *, tools=None, extra=0):
    # The algorithm before per-row estimates, kept to check the result is the same.
    rows = [dict(msg) for msg in messages]
    budget = max(4_000, int(limit) - context_compact.config().output_reserve - 8_000
                 - context_compact.estimate_tools(tools) - max(0, extra))
    if context_meter.estimate_messages(rows) <= budget:
        return rows
    for index, msg in enumerate(rows):
        if context_meter.estimate_messages(rows) <= budget:
            break
        if msg.get("role") != "tool":
            continue
        text = context_compact._plain_text(msg.get("content"))
        if len(text) <= 800:
            continue
        cap = len(text)
        while cap > 800 and context_meter.estimate_messages(rows) > budget:
            cap = max(800, cap // 2)
            rows[index] = {**msg, "content": context_compact._summary_span(text, cap)}
            msg = rows[index]
    if context_meter.estimate_messages(rows) > budget:
        rows, _n = context_compact.clip_to_fit(rows, limit=budget, reserve=0)
    return rows


def _tool_transcript(count, size):
    rows = [{"role": "system", "content": "sys"}]
    for n in range(count):
        rows += [{"role": "assistant", "content": "", "tool_calls": [
                     {"id": f"c{n}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
                 {"role": "tool", "tool_call_id": f"c{n}", "content": f"file {n}\n" + "line of output " * size}]
    return rows


@pytest.mark.parametrize("count,size,limit", [(6, 2_000, 40_000), (12, 600, 30_000), (3, 50, 20_000), (4, 30_000, 20_000)])
def test_summary_input_shrinks_old_tool_bodies_as_before(count, size, limit):
    rows = _tool_transcript(count, size)
    assert context_compact.fit_summary_messages(rows, limit) == _old_fit_summary_messages(rows, limit)


def test_summary_input_fits_a_text_attachment_without_changing_history_or_images(meter_settings):
    body = "detail " * 20_000
    parts = chats.request_message({"role": "user", "content": "review this", "attachments": [
        {"kind": "text", "name": "notes.txt", "data": body},
        {"kind": "image", "data": "data:image/png;base64,AAAA"},
    ]})["content"]
    rows = [{"role": "user", "content": parts}, *_tool_transcript(1, 2)[1:]]

    out = context_compact.fit_summary_messages(rows, 32_000)

    assert context_meter.estimate_messages(out) <= 32_000 - 16_384 - 8_000
    assert out[0]["content"][0]["text"].startswith("review this")
    assert "truncated to fit" in out[0]["content"][0]["text"]
    assert parts[0]["text"].endswith(body)
    assert out[0]["content"][1] == parts[1] and out[1:] == rows[1:]


def test_summary_input_estimates_each_row_a_bounded_number_of_times(monkeypatch):
    # It re-estimated the whole transcript per row and per halving: 6k rows
    # took 22 s. Each row is estimated once, plus once per halving of a body.
    calls = []
    real = context_compact.estimate_messages
    monkeypatch.setattr(context_compact, "estimate_messages", lambda rows: calls.append(len(rows)) or real(rows))
    rows = _tool_transcript(3_000, 200)
    out = context_compact.fit_summary_messages(rows, 1_500_000)
    assert out != rows, "bodies were shrunk"
    assert sum(calls) < 4 * len(rows)
