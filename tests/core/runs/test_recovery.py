"""Restart recovery: runs with a saved transcript resume (once-only resume
note, bounded attempts, never re-running a tool); runs without one are
finalized interrupted; a user Continue resumes only the latest stopped turn."""
import asyncio
import json
from unittest.mock import patch

import pytest

from app import chat_checkpoint, chat_queue, chat_recovery, chat_runs, chat_store, chats, db
from app.chat_run_state import INTERRUPT_NOTICE, MAX_RESUME_ATTEMPTS
from app.chats import ChatValidationError
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames

from ._support import fake_tools, provider_messages, run_row, settle, start_run, tool_thread

RESUME_HEAD = chat_recovery.RESUME_NOTE_HEAD


def _crashed_run(uid, transcript=None, status="running", text="do the work"):
    """A root run left ACTIVE by a dead process, with ``transcript`` saved."""
    thread = chats.create_thread(uid, model="offline", tools=[])
    run = chat_store.start_turn(uid, thread["id"], text, thread["revision"], None)["run"]
    if transcript is not None:
        chat_checkpoint.save_turn_progress(run["id"], transcript)
    db.execute("UPDATE chat_runs SET status=? WHERE id=?", (status, run["id"]))
    return thread, run


def _transcript(*extra):
    return [{"role": "system", "content": "sys"}, {"role": "user", "content": "do the work"}, *extra]


def _notes(messages, head=RESUME_HEAD):
    return [m for m in messages if m.get("role") == "user" and str(m.get("content")).startswith(head)]


def test_shutdown_mid_tool_resumes_after_restart_without_rerunning_the_tool(fresh_db):
    uid = quick_user()

    async def before_restart():
        tools.hold()
        thread, run, task = await start_run(uid, "search", thread=tool_thread(uid))
        await asyncio.wait_for(tools.started.wait(), 5)
        await chat_runs.stop()  # graceful shutdown with a durable transcript
        await asyncio.wait({task}, timeout=5)
        return thread, run

    async def after_restart():
        await asyncio.to_thread(chat_recovery.recover_runs)
        await chat_runs.resume_queued(uid)
        await settle()

    with fake_tools() as tools, fake_provider(
        tool_call_frames([("c1", "web_search", {"query": "x"})]), text_frames("finished after restart"),
    ) as provider:
        thread, run = run_async(before_restart())
        assert run_row(run["id"])["status"] in chat_store.ACTIVE, "left active for the next boot"
        run_async(after_restart())

    assert run_row(run["id"])["status"] == "completed"
    assert len(tools.calls) == 1, "a tool with an unknown outcome is never re-run"
    resumed = provider.bodies[-1]["messages"]
    results = [m for m in resumed if m.get("role") == "tool"]
    assert [r["tool_call_id"] for r in results] == ["c1"]
    assert results[0]["content"].startswith("Tool interrupted")
    assert len(_notes(resumed)) == 1
    reply = chats.get_thread(uid, thread["id"])["messages"][-1]
    assert reply["content"] == "finished after restart"
    assert not reply.get("error")
    assert [(tool["name"], tool["status"]) for tool in reply["tools"]] == [("web_search", "interrupted")]


def test_an_empty_reply_after_a_restart_still_counts_the_tools_that_ran(fresh_db):
    uid = quick_user()

    async def before_restart():
        tools.hold()
        _, run, task = await start_run(uid, "search", thread=tool_thread(uid))
        await asyncio.wait_for(tools.started.wait(), 5)
        await chat_runs.stop()
        await asyncio.wait({task}, timeout=5)
        return run

    async def after_restart():
        await asyncio.to_thread(chat_recovery.recover_runs)
        await chat_runs.resume_queued(uid)
        await settle()

    with fake_tools() as tools, fake_provider(
        tool_call_frames([("c1", "web_search", {"query": "x"})]), text_frames(""), text_frames("answered"),
    ) as provider:
        run_async(before_restart())
        run_async(after_restart())

    assert len(provider.bodies) == 3
    assert provider.bodies[-1]["messages"][-1]["content"].startswith("[Fuse] The tools already ran.")


def test_a_crash_before_any_saved_progress_is_finalized_interrupted(fresh_db):
    uid = quick_user()
    thread, run = _crashed_run(uid)

    chat_recovery.recover_runs()

    assert run_row(run["id"])["status"] == "interrupted"
    reply = chats.get_thread(uid, thread["id"])["messages"][-1]
    assert reply["stopped"] is True and INTERRUPT_NOTICE in reply["notice"]


def test_a_never_started_turn_stays_queued_and_then_runs(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline", tools=[])
    run = chat_store.start_turn(uid, thread["id"], "hello", thread["revision"], None)["run"]

    chat_recovery.recover_runs()
    assert dict(run_row(run["id"])) == {"status": "queued", "cancel_requested": 0, "resume_count": 0}

    async def boot():
        await chat_runs.resume_queued(uid)
        await settle()

    with fake_provider(text_frames("hi there")):
        run_async(boot())
    assert run_row(run["id"])["status"] == "completed"


def test_retired_handoffs_do_not_start_on_restart(fresh_db):
    uid = quick_user()
    target, summary = [chats.create_thread(uid, model="offline") for _ in range(2)]
    work = chat_store.start_turn(uid, target["id"], "old task", None, "as-old:turn")["run"]
    report = chat_store.start_turn(uid, summary["id"], "old report", None, "report", auto=True,
                                   wake=([], {"assistant_summary": "old"}))["run"]

    async def boot():
        await chat_runs.resume_queued()
        await settle()

    with fake_provider() as provider:
        run_async(boot())
    assert not provider.bodies
    assert [run_row(r["id"])["status"] for r in (work, report)] == ["cancelled", "cancelled"]


def test_retired_queue_rows_neither_wake_nor_block_an_ordinary_message(fresh_db):
    uid = quick_user()
    tid = chats.resolve_thread_pk(uid, chats.create_thread(uid, model="offline")["id"])
    db.execute("INSERT INTO chat_queue(thread_id,id,user_id,body,priority,updated_at) VALUES(?,?,?,?,?,?)",
               (tid, "as-old", uid, json.dumps({"text": "retired"}), 10, db.now()))
    assert chat_queue.pending_threads() == [] and chat_queue.next_item(uid, tid) is None
    chat_queue.put(uid, tid, {"id": "new", "text": "hello"})
    assert chat_queue.next_item(uid, tid)["id"] == "new"


def test_restart_replaces_a_retired_frozen_prompt(fresh_db):
    uid = quick_user()
    _, run = _crashed_run(uid)
    old = {"system": "retired prompt", "context": {"assistant": "old"}, "tools": []}
    chat_checkpoint.save_turn_progress(run["id"], _transcript(), extra={"prompt_snapshot": old})
    chat_recovery.recover_runs()

    async def boot():
        await chat_runs.resume_queued(uid)
        await settle()

    with fake_provider(text_frames("done")) as provider:
        run_async(boot())
    assert run_row(run["id"])["status"] == "completed"
    [body] = provider.bodies
    assert "retired prompt" not in str(body)
    assert "search_chats" in {tool["function"]["name"] for tool in body["tools"]}


def test_an_unreadable_queued_run_fails_and_frees_its_thread_while_the_rest_start(fresh_db):
    uid = quick_user()
    bad_thread, bad = _crashed_run(uid, status="queued")
    db.execute("UPDATE chat_runs SET request=? WHERE id=?", ("{not json", bad["id"]))
    _, good = _crashed_run(uid, status="queued", text="next")

    async def boot():
        await chat_runs.resume_queued(uid)
        await settle()

    with fake_provider(text_frames("hi there")):
        run_async(boot())
    assert run_row(bad["id"])["status"] == "failed"
    assert run_row(good["id"])["status"] == "completed"
    reply = chats.get_thread(uid, bad_thread["id"])["messages"][-1]
    assert reply["error"] == chat_runs.UNREADABLE_RUN_NOTICE
    # The thread is free again: a new turn is accepted.
    rev = chats.get_thread(uid, bad_thread["id"])["revision"]
    assert chat_store.start_turn(uid, bad_thread["id"], "again", rev, None)["run"]["status"] == "queued"


def test_one_queued_run_failing_to_start_does_not_hold_back_the_others(fresh_db):
    uid = quick_user()
    _, first = _crashed_run(uid, status="queued")
    _, second = _crashed_run(uid, status="queued", text="next")
    real = chat_runs.start

    async def flaky(request, user, run, **kwargs):
        if run["id"] == first["id"]:
            raise RuntimeError("worker boom")
        return await real(request, user, run, **kwargs)

    async def boot():
        await chat_runs.resume_queued(uid)
        await settle()

    with fake_provider(text_frames("hi there")), patch.object(chat_runs, "start", new=flaky):
        run_async(boot())
    assert run_row(first["id"])["status"] == "queued", "retried on the next tick"
    assert run_row(second["id"])["status"] == "completed"


def test_missing_tool_results_are_sealed_and_the_resume_note_is_added_once(fresh_db):
    uid = quick_user()
    call = {"id": "c9", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}
    _, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "", "tool_calls": [call]}))

    chat_recovery.recover_runs()
    first = provider_messages(run["id"])
    # The resumed leg starts, then the process dies again before it made
    # progress. (Still queued, the run was only waiting for its worker.)
    db.execute("UPDATE chat_runs SET status='running' WHERE id=?", (run["id"],))
    chat_recovery.recover_runs()
    second = provider_messages(run["id"])

    assert run_row(run["id"])["status"] == "queued"
    sealed = [m for m in second if m.get("role") == "tool"]
    assert [(m["tool_call_id"], m["content"].startswith("Tool interrupted")) for m in sealed] == [("c9", True)]
    assert len(_notes(first)) == 1 and len(_notes(second)) == 1
    assert run_row(run["id"])["resume_count"] == 2


def test_resume_attempts_are_capped_then_the_run_is_interrupted(fresh_db):
    uid = quick_user()
    _, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "partial"}))
    db.execute("UPDATE chat_runs SET resume_count=? WHERE id=?", (MAX_RESUME_ATTEMPTS, run["id"]))

    chat_recovery.recover_runs()

    assert run_row(run["id"])["status"] == "interrupted"


def test_a_stop_pending_at_boot_finishes_cancelled(fresh_db):
    uid = quick_user()
    _, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "partial"}))
    db.execute("UPDATE chat_runs SET cancel_requested=1 WHERE id=?", (run["id"],))

    chat_recovery.recover_runs()

    assert run_row(run["id"])["status"] == "cancelled"


def test_a_send_now_pending_at_boot_keeps_the_runs_background_commands(fresh_db):
    from app import command_jobs

    uid = quick_user()
    jobs = {}
    for flag in (chat_store.KEEP_JOBS, 1):
        _, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "partial"}))
        db.execute("UPDATE chat_runs SET cancel_requested=? WHERE id=?", (flag, run["id"]))
        jobs[flag] = {"id": f"job-{run['id']}", "run_id": run["id"], "user_id": uid, "kind": "command", "status": "running"}

    with patch.dict(command_jobs._live, {job["id"]: job for job in jobs.values()}), \
            patch.object(command_jobs, "_kill_from_anywhere") as kill:
        chat_recovery.recover_runs()

    assert [call.args[0]["id"] for call in kill.call_args_list] == [jobs[1]["id"]], "only a Stop ends its commands"
    assert {run_row(job["run_id"])["status"] for job in jobs.values()} == {"cancelled"}


def test_boot_requeues_a_bounded_batch_and_the_reaper_drains_the_rest_as_generation_has_room(fresh_db, monkeypatch):
    from app import chat_children

    uid = quick_user()
    batch = chat_recovery.BOOT_RESUME_BATCH
    runs = [_crashed_run(uid, _transcript({"role": "assistant", "content": f"p{i}"}), text=f"t{i}")[1]
            for i in range(batch + 3)]

    chat_recovery.recover_runs()
    statuses = [run_row(r["id"])["status"] for r in runs]
    assert statuses.count("queued") == batch and statuses.count("running") == 3

    # Runs waiting to start count against the generation cap; the rows the
    # restart left running do not, and are not even read without room.
    monkeypatch.setattr(chat_children, "LIVE_PROCESS_RUNS", batch)
    real_fetchone = db.fetchone
    reads = []

    def fetchone(sql, *args, **kwargs):
        reads.append(sql)
        return real_fetchone(sql, *args, **kwargs)

    with patch.object(db, "fetchone", side_effect=fetchone):
        chat_runs.reap_orphans()
    assert [run_row(r["id"])["status"] for r in runs].count("queued") == batch
    assert not [sql for sql in reads if sql.startswith("SELECT * ")]

    # Room for two: one pass requeues both, then the last once a run is done.
    monkeypatch.setattr(chat_children, "LIVE_PROCESS_RUNS", batch + 2)
    chat_runs.reap_orphans()
    assert [run_row(r["id"])["status"] for r in runs].count("queued") == batch + 2
    db.execute("UPDATE chat_runs SET status='completed' WHERE id=?", (runs[0]["id"],))
    chat_runs.reap_orphans()
    assert [run_row(r["id"])["status"] for r in runs[1:]].count("queued") == batch + 2


@pytest.mark.parametrize("resume_count", [0, MAX_RESUME_ATTEMPTS])
def test_boot_leaves_a_queued_run_with_a_transcript_for_its_worker(fresh_db, resume_count):
    # A Continue, a Send-now continuation or a subagent follow-up queued the
    # run with its transcript before the restart: it was never interrupted.
    uid = quick_user()
    _, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "p"}), status="queued")
    db.execute("UPDATE chat_runs SET resume_count=? WHERE id=?", (resume_count, run["id"]))
    before = provider_messages(run["id"])

    chat_recovery.recover_runs()

    assert dict(run_row(run["id"])) == {"status": "queued", "cancel_requested": 0, "resume_count": resume_count}
    assert provider_messages(run["id"]) == before


def test_reaper_leaves_a_requeued_run_for_its_worker(fresh_db):
    uid = quick_user()
    _, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "p"}))
    chat_recovery.recover_runs()
    before = provider_messages(run["id"])

    chat_runs.reap_orphans()

    assert dict(run_row(run["id"])) == {"status": "queued", "cancel_requested": 0, "resume_count": 1}
    assert provider_messages(run["id"]) == before


def test_stale_recovery_never_overwrites_a_newer_write(fresh_db):
    uid = quick_user()
    _, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "p"}))
    stale = db.fetchone("SELECT * FROM chat_runs WHERE id=?", (run["id"],))
    # A Stop lands between the recovery's read and its requeue.
    db.execute("UPDATE chat_runs SET cancel_requested=1, cancel_requested_at=? WHERE id=?", (db.now(), run["id"]))

    chat_recovery.recover_one(stale)

    row = run_row(run["id"])
    assert row["status"] == "running" and row["resume_count"] == 0 and row["cancel_requested"] == 1



def test_stale_recovery_never_overwrites_a_steer_or_checkpoint_landing_after_its_read(fresh_db):
    uid = quick_user()
    for landing in ("steer", "checkpoint"):
        thread, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "p"}))
        stale = db.fetchone("SELECT * FROM chat_runs WHERE id=?", (run["id"],))
        if landing == "steer":
            chat_store.steer_turn(uid, thread["id"], "also this", "steer-late")
        else:
            chat_checkpoint.checkpoint(run["id"], {"content": "newer progress"}, [])
        newer = dict(run_row(run["id"], "status,request,message,provider_messages,resume_count"))

        chat_recovery.recover_one(stale)

        assert dict(run_row(run["id"], "status,request,message,provider_messages,resume_count")) == newer, landing
        assert newer["status"] == "running" and newer["resume_count"] == 0, landing


# -- user Continue -------------------------------------------------------

def test_continue_resumes_a_stopped_turn_without_claiming_a_restart(fresh_db):
    uid = quick_user()
    thread, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "half done"}))
    chat_store.abort_active(run["id"], "cancelled")

    resumed = chat_recovery.resume_run(uid, run["id"])

    assert resumed["status"] == "queued"
    saved = provider_messages(run["id"])
    assert len(_notes(saved, chat_recovery.USER_RESUME_NOTE_HEAD)) == 1
    assert not _notes(saved)
    assert run_row(run["id"])["cancel_requested"] == 0


def test_a_double_continue_resumes_once_and_refuses_the_other(fresh_db):
    import threading

    uid = quick_user()
    thread, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "half done"}))
    chat_store.abort_active(run["id"], "cancelled")
    both_read = threading.Barrier(2, timeout=5)
    real_fetchone = db.fetchone

    def read_together(sql, *args, **kwargs):
        row = real_fetchone(sql, *args, **kwargs)
        if sql.startswith("SELECT * FROM chat_runs WHERE id=? AND user_id=?"):
            both_read.wait()  # both clicks read the stopped row before either requeues
        return row

    async def body():
        return await asyncio.gather(*(asyncio.to_thread(chat_recovery.resume_run, uid, run["id"]) for _ in range(2)),
                                    return_exceptions=True)

    with patch.object(db, "fetchone", side_effect=read_together):
        outcomes = run_async(body())

    refused = [o for o in outcomes if isinstance(o, ChatValidationError)]
    assert len(refused) == 1 and refused[0].status_code == 409, outcomes
    assert [o["status"] for o in outcomes if isinstance(o, dict)] == ["queued"]
    assert run_row(run["id"])["resume_count"] == 1
    assert len(_notes(provider_messages(run["id"]), chat_recovery.USER_RESUME_NOTE_HEAD)) == 1


def test_a_turn_started_after_continue_checked_the_chat_refuses_the_continue(fresh_db):
    uid = quick_user()
    thread, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "half done"}))
    chat_store.abort_active(run["id"], "cancelled")
    real_fetchone = db.fetchone
    started = []

    def turn_lands_after_the_check(sql, *args, **kwargs):
        row = real_fetchone(sql, *args, **kwargs)
        if not started and sql.startswith("SELECT 1 FROM chat_runs WHERE thread_id=? AND status IN"):
            started.append(True)
            current = chats.get_thread(uid, thread["id"])
            chat_store.start_turn(uid, thread["id"], "newer turn", current["revision"], None)
        return row

    before = json.dumps(dict(run_row(run["id"], "status,resume_count,message")))
    with patch.object(db, "fetchone", side_effect=turn_lands_after_the_check):
        with pytest.raises(ChatValidationError) as refused:
            chat_recovery.resume_run(uid, run["id"])

    assert started and refused.value.status_code == 409
    assert json.dumps(dict(run_row(run["id"], "status,resume_count,message"))) == before


def test_continue_after_stop_tells_the_model_the_user_stopped_its_unanswered_spawn(fresh_db):
    uid = quick_user()
    call = {"id": "s1", "type": "function", "function": {"name": "spawn_subagent", "arguments": "{}"}}
    _, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "", "tool_calls": [call]}))
    chat_store.abort_active(run["id"], "cancelled")

    chat_recovery.resume_run(uid, run["id"])

    (sealed,) = [m for m in provider_messages(run["id"]) if m.get("role") == "tool"]
    assert sealed["content"].startswith(chat_recovery.USER_STOP_TOOL_NOTICE)
    assert "server restart" not in sealed["content"] and "list_subagents" in sealed["content"]


@pytest.mark.parametrize("case", ["completed", "no_transcript", "not_latest", "budget_spent"])
def test_continue_is_refused_when_it_cannot_resume_safely(fresh_db, case):
    uid = quick_user()
    transcript = None if case == "no_transcript" else _transcript({"role": "assistant", "content": "x"})
    thread, run = _crashed_run(uid, transcript)
    chat_store.abort_active(run["id"], "interrupted")
    if case == "completed":
        db.execute("UPDATE chat_runs SET status='completed' WHERE id=?", (run["id"],))
    elif case == "not_latest":
        current = chats.get_thread(uid, thread["id"])
        chat_store.start_turn(uid, thread["id"], "newer turn", current["revision"], None)
    elif case == "budget_spent":
        db.execute("UPDATE chat_runs SET resume_count=? WHERE id=?", (MAX_RESUME_ATTEMPTS, run["id"]))
    before = json.dumps(dict(run_row(run["id"], "status,resume_count,message")))

    with pytest.raises(ChatValidationError) as refused:
        chat_recovery.resume_run(uid, run["id"])

    assert refused.value.status_code == 409
    assert json.dumps(dict(run_row(run["id"], "status,resume_count,message"))) == before


def test_continue_is_refused_after_a_compaction_and_allowed_once_it_is_undone(fresh_db):
    from app import context_compact

    uid = quick_user()
    thread, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "half done"}))
    # The run's own compaction is in its transcript: it does not block Continue.
    own = context_compact.make_checkpoint(summary="OWN", strategy="summarize", trigger="auto", provider=True)
    chat_checkpoint.apply_compaction_checkpoint(uid, thread["id"], own, run_id=run["id"])
    chat_store.abort_active(run["id"], "cancelled")
    prepared = chat_store.prepare_compact(uid, thread["id"], None, "cmp-1")
    manual = context_compact.make_checkpoint(summary="HANDOFF", strategy="summarize", trigger="manual", provider=True)
    view = chat_store.finish_compact(uid, thread["id"], manual, command_id="cmp-1", fingerprint=prepared["fingerprint"],
                                     replay=prepared["history"], history_info=prepared["history_info"])

    with pytest.raises(ChatValidationError, match="compacted") as refused:
        chat_recovery.resume_run(uid, run["id"])
    assert refused.value.status_code == 409 and run_row(run["id"])["status"] == "cancelled"

    chat_store.undo_compact(uid, thread["id"], view["revision"])
    assert chat_recovery.resume_run(uid, run["id"])["status"] == "queued"


def test_boot_examines_every_page_and_resumes_the_oldest_batch_overall():
    # More active runs than one page, oldest last: a page-local cap or a
    # pager that rereads its first page would miss them.
    total, batch = 600, chat_recovery.BOOT_RESUME_BATCH
    rows = {f"r{i:04d}": {"id": f"r{i:04d}", "status": "running", "provider_messages": "[{}]",
                          "cancel_requested": 0, "resume_count": 0, "created_at": f"t{total - i:04d}"}
            for i in range(total)}

    def fetchall(sql, params=()):
        ids = sorted(ident for ident in rows if not params or ident > params[0])
        return [{"id": ident} for ident in ids[:256]]

    recovered = {}
    with patch.object(db, "fetchall", fetchall), \
            patch.object(db, "fetchone", lambda sql, params: rows.get(params[0])), \
            patch.object(chat_recovery, "recover_one",
                         lambda row, allow_resume=True: recovered.setdefault(row["id"], allow_resume)), \
            patch("app.permissions.recover"):
        chat_recovery.recover_runs()

    assert len(recovered) == total
    assert sorted(ident for ident, resume in recovered.items() if resume) == sorted(rows)[-batch:]


# -- parked final writes -------------------------------------------------

def _finish_fails():
    return patch.object(chat_store, "finish_run", side_effect=OSError("database went away"))


def test_a_final_write_that_fails_is_parked_and_the_reaper_commits_it(fresh_db):
    uid = quick_user()
    with fake_provider(text_frames("Done")) as provider, \
            patch.object(chat_runs, "_FINISH_BACKOFF", (0.0, 0.0, 0.0)), _finish_fails() as finish:
        thread_id, run = run_async(run_turn(uid, "go"))

    assert finish.call_count == 3
    assert run["status"] in chat_store.ACTIVE, "never resumed as if it had crashed"
    assert run["id"] in chat_runs._unsettled

    run_async(asyncio.to_thread(chat_runs.reap_orphans))

    assert dict(run_row(run["id"])) == {"status": "completed", "cancel_requested": 0, "resume_count": 0}
    assert run["id"] not in chat_runs._unsettled
    assert len(provider.bodies) == 1
    reply = chats.get_thread(uid, thread_id)["messages"][-1]
    assert reply["content"] == "Done" and not reply.get("stopped")


def test_a_parked_final_write_that_keeps_failing_settles_with_its_status(fresh_db):
    uid = quick_user()
    with fake_provider(text_frames("Done")), patch.object(chat_runs, "_FINISH_BACKOFF", (0.0, 0.0, 0.0)), _finish_fails():
        thread_id, run = run_async(run_turn(uid, "go"))
        for _ in range(chat_runs.UNSETTLED_REAP_ATTEMPTS - 1):
            chat_runs.reap_orphans()
            assert run_row(run["id"])["status"] in chat_store.ACTIVE
        chat_runs.reap_orphans()

    assert run_row(run["id"])["status"] == "completed"
    assert run_row(run["id"])["resume_count"] == 0
    assert run["id"] not in chat_runs._unsettled


def test_a_forced_finish_whose_history_fails_leaves_the_transcript_and_still_ends_the_run(fresh_db):
    from app import chat_history

    uid = quick_user()
    thread, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "half done"}))
    stored = lambda: dict(db.fetchone(  # noqa: E731
        "SELECT messages, revision FROM chat_threads WHERE id=?", (chats.resolve_thread_pk(uid, thread["id"]),)))
    before = stored()
    cursor = chat_store.cursor(uid)

    with patch.object(chat_recovery, "finish_run", side_effect=RuntimeError("finish failed")), \
            patch.object(chat_history, "finalize", side_effect=RuntimeError("history failed")):
        chat_store.abort_active(run["id"], "cancelled")

    assert run_row(run["id"])["status"] == "cancelled"
    assert stored() == before
    ended = [e for e in chat_store.events_after(uid, cursor) if e["type"] == "run.cancelled"]
    assert len(ended) == 1 and ended[0]["payload"]["revision"] is None


def test_a_forced_terminal_keeps_the_stored_reply_and_forgets_the_runs_write_state(fresh_db):
    uid = quick_user()
    thread, run = _crashed_run(uid)
    db.execute("UPDATE chat_runs SET message=? WHERE id=?", (json.dumps({"content": "half done"}), run["id"]))
    chat_checkpoint._state_sizes[run["id"]] = 1

    with patch.object(chat_recovery, "_finalize_abandoned", side_effect=RuntimeError("abandon failed")):
        chat_store.abort_active(run["id"], "cancelled")

    assert run_row(run["id"])["status"] == "cancelled"
    assert json.loads(run_row(run["id"], "message")["message"])["content"] == "half done"
    assert chats.get_thread(uid, thread["id"])["messages"][-1]["content"] == "half done"
    assert run["id"] not in chat_checkpoint._state_sizes


def test_an_abandon_that_requeues_a_pending_send_now_leaves_it_queued(fresh_db):
    from app import chat_children

    uid = quick_user()
    _, run = _crashed_run(uid, _transcript({"role": "assistant", "content": "p"}))
    assert chat_children.queue_steer(run["id"], "steer-1", "also this")

    chat_store.abort_active(run["id"], "failed")

    # finish_run requeued the accepted message; the abandon path must not
    # then force the row terminal and strand it.
    assert run_row(run["id"])["status"] == "queued"


def test_a_forced_terminal_of_a_steered_turn_keeps_the_steer_split(fresh_db):
    from app import chat_children

    uid = quick_user()
    thread, run = _crashed_run(uid)
    chat_checkpoint.checkpoint(run["id"], {"content": "before"}, [])
    chat_store.steer_turn(uid, thread["id"], "also this", "steer-1")
    chat_checkpoint.save_turn_progress(run["id"], [*run["request"]["messages"], {"role": "user", "content": "also this (steer:steer-1)"}])
    chat_children.seal_steer_display(run["id"], ["steer-1"])
    chat_checkpoint.checkpoint(run["id"], {"content": "before, after"}, [])
    cursor = chat_store.cursor(uid)

    with patch.object(chat_recovery, "finish_run", side_effect=RuntimeError("finish failed")):
        chat_store.abort_active(run["id"], "cancelled")

    assert run_row(run["id"])["status"] == "cancelled"
    messages = chats.get_thread(uid, thread["id"])["messages"]
    assert [(m["role"], m["content"]) for m in messages[-3:]] == [
        ("assistant", "before"), ("user", "also this"), ("assistant", ", after")]
    ended = [e for e in chat_store.events_after(uid, cursor) if e["type"] == "run.cancelled"]
    assert len(ended) == 1 and ended[0]["payload"]["message"]["content"] == ", after"


def test_a_forced_terminal_settles_the_tools_still_shown_as_running(fresh_db):
    uid = quick_user()
    thread, run = _crashed_run(uid)
    kid = chat_store.start_child_run(user_id=uid, thread_id=thread["id"], parent_run_id=run["id"],
                                     prompt="sub task", description="helper")
    chat_store.finish_run(kid["id"], {"content": "report"}, "completed")
    db.execute("UPDATE chat_runs SET message=? WHERE id=?", (json.dumps({"content": "", "tools": [
        {"id": "t1", "name": "grep", "status": "running"}, {"id": "t2", "name": "run_code", "status": "progress"},
        {"id": "t3", "name": "spawn_subagent", "status": "running", "child_id": kid["id"]}]}), run["id"]))

    with patch.object(chat_recovery, "_finalize_abandoned", side_effect=RuntimeError("abandon failed")):
        chat_store.abort_active(run["id"], "cancelled")

    assert run_row(run["id"])["status"] == "cancelled"
    reply = chats.get_thread(uid, thread["id"])["messages"][-1]
    assert [t["status"] for t in reply["tools"]] == ["interrupted", "interrupted", "done"]


@pytest.mark.parametrize("ending", ["abandoned", "restarted"])
def test_a_wait_cut_off_by_a_dead_worker_no_longer_says_still_running(fresh_db, ending):
    uid = quick_user()
    _, run = _crashed_run(uid, _transcript())
    waits = [("get_subagent_output", "running"), ("get_command_output", "running"),
             ("get_subagent_output", "interrupted"), ("get_command_output", "done")]
    db.execute("UPDATE chat_runs SET message=? WHERE id=?", (json.dumps({"content": "", "tools": [
        {"id": f"w{i}", "name": name, "status": status, "child_id": "gone", "preview": "still running"}
        for i, (name, status) in enumerate(waits)]}), run["id"]))

    if ending == "abandoned":
        chat_store.abort_active(run["id"], "interrupted")
    else:
        chat_recovery.recover_runs()

    saved = chat_store.get_run(uid, run["id"])
    assert saved["status"] == ("interrupted" if ending == "abandoned" else "queued")
    # A wait that returned while its target ran keeps what it saw.
    assert [(t["status"], t["preview"]) for t in saved["message"]["tools"]] == [
        ("interrupted", ""), ("interrupted", ""), ("interrupted", ""), ("done", "still running")]


def test_a_forced_terminal_keeps_text_written_before_an_undelivered_steer_above_it(fresh_db):
    uid = quick_user()
    thread, run = _crashed_run(uid)
    chat_checkpoint.checkpoint(run["id"], {"content": "before"}, [])
    chat_store.steer_turn(uid, thread["id"], "also this", "steer-1")

    # The worker's live reply is newer than the row's last flush.
    with patch.object(chat_recovery, "finish_run", side_effect=RuntimeError("finish failed")):
        chat_store.abort_active(run["id"], "cancelled", message={"content": "before, and more"})

    messages = chats.get_thread(uid, thread["id"])["messages"]
    assert [(m["role"], m["content"]) for m in messages[-3:]] == [
        ("assistant", "before, and more"), ("user", "also this"), ("assistant", "")]
