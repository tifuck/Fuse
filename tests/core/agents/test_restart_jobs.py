"""Background commands and monitors on a connector outlive a Fuse restart.

The connector is a fake socket that keeps its jobs across the restart, as the
real one does: it lists them in its next hello and goes on answering. A
restart here is what the process loses: every module global, and at a clean
one what app.main's shutdown runs first (command_jobs.detach).
"""
import asyncio
import json
from unittest.mock import patch

import pytest

from app import agent_hub, chat_runs, chat_store, command_jobs, db, hosts, monitor, workspace
from tests.core.agents._support import ConnectorWS, agent_host
from tests.core.helpers import quick_user, run_async, wait_until_async
from tests.core.tools._support import launch, new_run, new_thread


@pytest.fixture
def box(fresh_db, monkeypatch):
    monkeypatch.setattr(monitor, "BATCH_S", 0)
    monkeypatch.setattr(chat_runs, "schedule_wake", lambda uid, tid: None)
    uid = quick_user()
    host, token = agent_host(uid)
    command_jobs._live.clear()
    yield Box(uid, host["id"], token)
    command_jobs._live.clear()


class Box:
    def __init__(self, uid, hid, token):
        self.uid, self.hid, self.token = uid, hid, token
        self.ws = self.task = None

    async def connect(self, **hello):
        self.ws = ConnectorWS({"v": 1, "t": "hello", "token": self.token, "ver": "1.18.0", "inst": "p1", **hello})
        self.task = asyncio.create_task(agent_hub.handle_socket(self.ws))
        await wait_until_async(lambda: (agent_hub._conns.get((self.uid, self.hid)) or {}).get("ws") is self.ws)

    async def drop(self):
        self.ws.drop()
        await asyncio.wait_for(self.task, 5)

    async def start(self, *, kind="command", **kwargs):
        make = workspace._make_monitor_agent_runner if kind == "monitor" else workspace._make_agent_runner
        runner = make(self.uid, self.hid, "make", "/srv/app", 60_000)
        rec = await launch(self.uid, runner, host_id=self.hid, kind=kind, **kwargs)
        if kind == "command":
            await command_jobs.hand_off(rec)
        await wait_until_async(lambda: self.ws.jobs())
        assert [job["id"] for job in self.ws.jobs()] == [rec["id"]]  # the connector knows it by the job's own id
        return rec

    def say(self, job_id, data, stream="out"):
        self.ws.inbox.put_nowait(json.dumps({"v": 1, "t": "chunk", "id": job_id, "stream": stream, "data": data}))

    async def restart(self, *, clean=True):
        """The old process ends, the new one recovers its jobs."""
        old = [rec["task"] for rec in command_jobs._live.values() if not rec["task"].done()]
        await self.drop()
        if clean:
            await command_jobs.detach()
        stored = {row["id"]: dict(row) for row in db.fetchall("SELECT * FROM command_jobs")}
        # What a dead process no longer does: write.
        command_jobs._live.clear()
        for held in agent_hub._held.values():
            held["task"].cancel()
        for state in (agent_hub._conns, agent_hub._held, agent_hub._cancel_replay, agent_hub._released):
            state.clear()
        assert all(task.done() is clean for task in old)
        command_jobs.recover()
        return stored


def row(job_id):
    return db.fetchone("SELECT * FROM command_jobs WHERE id=?", (job_id,))


async def settled(job_id):
    rec = command_jobs._live[job_id]
    await asyncio.wait_for(asyncio.shield(rec["future"]), 5)
    return rec


@pytest.mark.parametrize("clean", [True, False])
def test_a_background_command_goes_on_across_a_restart(box, clean):
    _, tid, run_id = new_run(box.uid)

    async def body():
        await box.connect()
        rec = await box.start(thread_id=tid, run_id=run_id)
        box.say(rec["id"], "one\n")
        box.say(rec["id"], "warned\n", "err")
        await wait_until_async(lambda: rec.get("err_live"))
        stored = await box.restart(clean=clean)
        assert stored[rec["id"]]["status"] == "running" and stored[rec["id"]]["finished_at"] is None
        await box.connect(jobs=[rec["id"]])
        box.say(rec["id"], "two\n")
        await wait_until_async(lambda: "two" in command_jobs._live[rec["id"]]["out"])
        [listed] = command_jobs.list_thread_jobs(box.uid, tid)
        assert (listed["id"], listed["status"]) == (rec["id"], "running")
        box.ws.reply(rec["id"], ok=True, exit=0, truncated=False, termination_confirmed=True)
        await settled(rec["id"])
        # Never sent again and never cancelled.
        assert box.ws.jobs() == [] and box.ws.cancels() == []
        await box.drop()
        return rec["id"]

    job_id = run_async(body())
    done = row(job_id)
    assert (done["status"], done["exit_code"], done["resume_state"]) == ("completed", 0, None)
    # A clean restart keeps the earlier output, a crash says that some is missing.
    assert done["out"] == ("one\ntwo\n[stderr]\nwarned\n" if clean else "two\n")
    assert done["output_incomplete"] == 1
    queued = chat_store.take_child_results(run_id)
    assert len(queued) == 1 and f'<command_result id="{job_id}" state="completed">' in queued[0]


@pytest.mark.parametrize("hello", [{"jobs": []}, {}, {"jobs": "x"}, {"jobs": ["0" * 12, 7]}])
def test_a_job_the_connector_no_longer_holds_is_interrupted_as_before(box, hello):
    async def body():
        await box.connect()
        rec = await box.start()
        await box.restart()
        await box.connect(**hello)
        await settled(rec["id"])
        assert box.ws.cancels() == []
        await box.drop()
        return rec["id"]

    done = row(run_async(body()))
    assert (done["status"], done["error"], done["output_incomplete"], done["termination_confirmed"]) == (
        "interrupted", "service restarted", 1, 0)


def test_a_job_whose_connector_stays_away_is_interrupted(box, monkeypatch):
    async def body():
        await box.connect()
        rec = await box.start()
        monkeypatch.setattr(agent_hub, "HOLD_SECONDS", 0.01)
        await box.restart()
        await settled(rec["id"])
        # As before: a silent command nobody waits for is left alone.
        await box.connect(jobs=[rec["id"]])
        await box.drop()
        assert box.ws.cancels() == []
        return rec["id"]

    done = row(run_async(body()))
    assert (done["status"], done["error"]) == ("interrupted", "service restarted")


def test_only_connector_jobs_in_the_background_are_waited_for(box):
    async def body():
        ids = {}
        for name, values in {
            "foreground": {"background": 0, "notify": 0}, "code": {"kind": "code"}, "ws": {"kind": "monitor", "source": "ws"},
            "other_host": {"host_id": box.hid + 1000}, "kept": {},
        }.items():
            job_id = ids[name] = f"{len(ids):012x}"
            fields = {"id": job_id, "user_id": box.uid, "host_id": box.hid, "command": "make", "background": 1, "notify": 1,
                      "timeout_ms": 60_000, "status": "running", "created_at": db.now(), "started_at": db.now(), **values}
            db.execute(f"INSERT INTO command_jobs ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})", tuple(fields.values()))
        command_jobs.recover()
        states = {name: row(job_id)["status"] for name, job_id in ids.items()}
        hosts.patch_host(box.uid, box.hid, {"disabled": True})
        command_jobs._live.clear()
        command_jobs.recover()
        return states, row(ids["kept"])["status"]

    states, disabled = run_async(body())
    assert states == {"foreground": "interrupted", "code": "interrupted", "ws": "interrupted", "other_host": "interrupted",
                      "kept": "running"}
    assert disabled == "interrupted"


def test_a_monitor_keeps_its_count_numbers_and_partial_line(box):
    _, tid = new_thread(box.uid)

    async def body():
        await box.connect()
        rec = await box.start(kind="monitor", thread_id=tid, max_events=3, pattern="ERROR")
        box.say(rec["id"], "ERROR one\nERR")
        await wait_until_async(lambda: rec["pending_events"])
        await box.restart()
        await box.connect(jobs=[rec["id"]])
        box.say(rec["id"], "OR two\n")
        now = command_jobs._live[rec["id"]]
        await wait_until_async(lambda: len(now["pending_events"]) == 2)
        items = command_jobs.pending_envelopes(box.uid, tid)
        box.say(rec["id"], "ERROR three\n")
        await settled(rec["id"])
        # The third event was the last: the watch ends and the connector is told.
        assert box.ws.cancels() == [rec["id"]]
        await box.drop()
        return rec["id"], items

    job_id, items = run_async(body())
    assert [item["id"] for item in items] == [f"{job_id}:e1", f"{job_id}:e2"]
    assert "ERROR one" in items[0]["envelope"] and "ERROR two" in items[1]["envelope"]
    assert (row(job_id)["status"], row(job_id)["event_count"]) == ("completed", 3)


def test_a_crash_neither_loses_nor_repeats_a_monitors_events(box):
    _, tid = new_thread(box.uid)

    async def body():
        await box.connect()
        rec = await box.start(kind="monitor", thread_id=tid, max_events=9)
        for n in range(1, 4):
            box.say(rec["id"], f"line {n}\n")
            await wait_until_async(lambda: len(rec["pending_events"]) == n)
        # Taken out of order, as a wake that fits only a shorter batch does.
        command_jobs.mark_delivered([f"{rec['id']}:e2"], user_id=box.uid, thread_id=tid)
        for _ in range(2):  # a second crash finds the same
            await box.restart(clean=False)
            left = [item["id"] for item in command_jobs.pending_envelopes(box.uid, tid)]
            assert left == [f"{rec['id']}:e1", f"{rec['id']}:e3"]
            await box.connect(jobs=[rec["id"]])
        box.say(rec["id"], "line 4\n")
        await wait_until_async(lambda: len(command_jobs._live[rec["id"]]["pending_events"]) == 3)
        last = command_jobs.pending_envelopes(box.uid, tid)[-1]
        command_jobs.kill(rec["id"], box.uid)
        await settled(rec["id"])
        await box.drop()
        return rec["id"], last

    job_id, last = run_async(body())
    assert last["id"] == f"{job_id}:e4" and "line 4" in last["envelope"]


def test_a_monitor_retries_an_uncertain_write_without_duplicating_the_event(box, monkeypatch):
    _, tid = new_thread(box.uid)
    save = command_jobs._persist_monitor_event
    attempts = []

    def interrupted(*args):
        result = save(*args)
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("lost commit response")
        return result

    monkeypatch.setattr(command_jobs, "_persist_monitor_event", interrupted)

    async def body():
        await box.connect()
        rec = await box.start(kind="monitor", thread_id=tid, max_events=5)
        box.say(rec["id"], "one\n")
        await wait_until_async(lambda: rec["pending_events"])
        await box.restart(clean=False)
        [event] = command_jobs.pending_envelopes(box.uid, tid)
        assert event["id"] == f"{rec['id']}:e1" and len(attempts) == 2
        await box.connect(jobs=[])
        await settled(rec["id"])
        await box.drop()

    run_async(body())


@pytest.mark.parametrize("ended", [False, True])
def test_failed_event_writes_survive_detach_and_finish_without_reviving_receipts(box, ended):
    _, tid = new_thread(box.uid)

    async def body():
        await box.connect()
        rec = await box.start(kind="monitor", thread_id=tid, max_events=9)
        job_id = rec["id"]
        for n in range(1, 4):
            with patch.object(db, "tx", side_effect=OSError("event write unavailable")) as failed:
                box.say(job_id, f"line {n}\n")
                await wait_until_async(lambda: any(e["seq"] == n for e in rec["pending_events"]))
                assert failed.called
            if n == 2:
                command_jobs.mark_delivered([f"{job_id}:e2"], user_id=box.uid, thread_id=tid)
        if ended:
            box.ws.reply(job_id, ok=True, exit=0, truncated=False)
            await settled(job_id)
        await box.restart()
        events = command_jobs.pending_envelopes(box.uid, tid)
        if not ended:
            await box.connect(jobs=[])
            await settled(job_id)
            await box.drop()
        return job_id, events

    job_id, events = run_async(body())
    assert [item["id"] for item in events] == [f"{job_id}:e1", f"{job_id}:e3"] + ([job_id] if ended else [])
    assert row(job_id)["event_count"] == 3


def test_a_monitor_that_had_reached_its_last_event_ends(box):
    _, tid = new_thread(box.uid)

    async def body():
        await box.connect()
        rec = await box.start(kind="monitor", thread_id=tid, max_events=5)
        await box.restart(clean=False)
        command_jobs._live.clear()
        agent_hub._held.clear()
        db.execute("UPDATE command_jobs SET event_count=5 WHERE id=?", (rec["id"],))
        command_jobs.recover()
        await settled(rec["id"])
        await box.connect(jobs=[rec["id"]])
        await wait_until_async(lambda: box.ws.cancels() == [rec["id"]])
        await box.drop()
        return rec["id"]

    assert row(run_async(body()))["status"] == "completed"


def _child_run(uid):
    _, _, parent = new_run(uid)
    _, tid, child = new_run(uid)
    db.execute("UPDATE chat_runs SET parent_run_id=? WHERE id=?", (parent, child))
    return tid, child


def test_a_subagents_job_reports_to_that_subagent(box):
    tid, child = _child_run(box.uid)

    async def body():
        await box.connect()
        rec = await box.start(thread_id=tid, run_id=child)
        await box.restart()
        await box.connect(jobs=[rec["id"]])
        box.ws.reply(rec["id"], ok=True, exit=0, out="built\n", truncated=False)
        await settled(rec["id"])
        await box.drop()

    run_async(body())
    [envelope] = chat_store.take_child_results(child)
    assert "built" in envelope
    assert command_jobs.pending_envelopes(box.uid, tid) == []  # never the main agent's


def test_a_result_saved_but_not_queued_before_a_crash_reaches_its_subagent(box, monkeypatch):
    tid, child = _child_run(box.uid)

    async def never(rec):
        pass

    async def body():
        await box.connect()
        rec = await box.start(thread_id=tid, run_id=child)
        monkeypatch.setattr(command_jobs, "_deliver", never)
        box.ws.reply(rec["id"], ok=True, exit=0, out="built\n", truncated=False)
        await settled(rec["id"])
        assert chat_store.take_child_results(child) == []
        for _ in range(2):
            command_jobs.recover()
        await box.drop()

    run_async(body())
    assert len(chat_store.take_child_results(child)) == 1


@pytest.mark.parametrize("kind, ends", [("command", True), ("monitor", False)])
def test_a_stop_from_before_the_restart_ends_the_runs_commands_not_its_monitors(box, kind, ends):
    _, tid, run_id = new_run(box.uid)
    db.execute("UPDATE chat_runs SET status='running' WHERE id=?", (run_id,))

    async def body():
        await box.connect()
        rec = await box.start(kind=kind, thread_id=tid, run_id=run_id)
        db.execute("UPDATE chat_runs SET cancel_requested=1 WHERE id=?", (run_id,))
        await box.restart(clean=False)
        chat_store.recover_runs()
        if ends:
            await settled(rec["id"])
        await box.connect(jobs=[rec["id"]])
        if ends:
            await wait_until_async(lambda: box.ws.cancels() == [rec["id"]])
        state = row(rec["id"])["status"]
        if not ends:
            assert box.ws.cancels() == []
            command_jobs.kill(rec["id"], box.uid)
            await settled(rec["id"])
        await box.drop()
        return state

    assert run_async(body()) == ("cancelled" if ends else "running")


def test_a_kill_on_its_way_at_the_restart_still_reaches_the_connector(box):
    async def body():
        await box.connect()
        rec = await box.start()
        db.execute("UPDATE command_jobs SET status='cancelling' WHERE id=?", (rec["id"],))
        await box.restart(clean=False)
        assert row(rec["id"])["status"] == "interrupted"
        await box.connect(jobs=[rec["id"]])
        await wait_until_async(lambda: box.ws.cancels() == [rec["id"]])
        await box.drop()

    run_async(body())


@pytest.mark.parametrize("connected", [True, False])
def test_a_restart_never_extends_a_jobs_time(box, monkeypatch, connected):
    monkeypatch.setattr(command_jobs, "_RUNNER_GRACE_S", 0)

    async def body():
        await box.connect()
        rec = await box.start()
        # Moved to the background: the limit is Fuse's, the connector would run on.
        command_jobs.arm_background(rec, 30_000)
        await command_jobs.hand_off(rec)
        db.execute("UPDATE command_jobs SET started_at='2020-01-01T00:00:00Z' WHERE id=?", (rec["id"],))
        await box.restart()
        now = command_jobs._live[rec["id"]]
        await wait_until_async(lambda: now.get("_deadline"))
        loop = asyncio.get_running_loop()
        away = now["_deadline"].when() - loop.time()
        assert agent_hub.HOLD_SECONDS < away < agent_hub.HOLD_SECONDS + 10  # the connector may bring a result yet
        if connected:
            monkeypatch.setattr(command_jobs, "_COLLECT_S", 0)
            await box.connect(jobs=[rec["id"]])
            await settled(rec["id"])
            await wait_until_async(lambda: box.ws.cancels() == [rec["id"]])
            await box.drop()
        else:
            command_jobs.kill(rec["id"], box.uid)
            await settled(rec["id"])
        return rec["id"]

    done = row(run_async(body()))
    if connected:
        assert done["status"] == "timed_out" and "background time limit" in done["error"]


def test_a_job_with_time_left_keeps_exactly_that(box):
    async def body():
        await box.connect()
        rec = await box.start(timeout_ms=600_000)
        db.execute("UPDATE command_jobs SET started_at=? WHERE id=?", (_ago(500), rec["id"]))
        await box.restart()
        now = command_jobs._live[rec["id"]]
        await box.connect(jobs=[rec["id"]])
        left = now["_deadline"].when() - asyncio.get_running_loop().time()
        assert 100 < left <= 100 + command_jobs._RUNNER_GRACE_S
        command_jobs.kill(rec["id"], box.uid)
        await settled(rec["id"])
        await box.drop()

    run_async(body())


def _ago(seconds):
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_lines_saved_at_a_clean_restart_are_not_seen_again_after_a_crash(box, monkeypatch):
    _, tid = new_thread(box.uid)

    async def body():
        await box.connect()
        rec = await box.start(kind="monitor", thread_id=tid, max_events=9)
        monkeypatch.setattr(monitor, "BATCH_S", 3600)  # the restart finds the batch waiting
        box.say(rec["id"], "whole\nhalf")
        await wait_until_async(lambda: rec["batcher"].buf == "half")
        monkeypatch.setattr(monitor, "BATCH_S", 0)
        await box.restart()
        await wait_until_async(lambda: command_jobs._live[rec["id"]]["pending_events"])
        [event] = command_jobs.pending_envelopes(box.uid, tid)
        assert "whole" in event["envelope"] and "half" not in event["envelope"]
        command_jobs.mark_delivered([event["id"]], user_id=box.uid, thread_id=tid)
        await box.connect(jobs=[rec["id"]])
        await box.restart(clean=False)
        await box.connect(jobs=[rec["id"]])
        box.say(rec["id"], "later\n")
        await wait_until_async(lambda: command_jobs._live[rec["id"]]["pending_events"])
        last = command_jobs.pending_envelopes(box.uid, tid)
        command_jobs.kill(rec["id"], box.uid)
        await settled(rec["id"])
        await box.drop()
        return last

    [last] = run_async(body())
    assert "\nlater\n" in last["envelope"] and "whole" not in last["envelope"] and "half" not in last["envelope"]


@pytest.mark.parametrize("joined", [False, True])
def test_a_watch_that_ended_before_the_restart_still_delivers_its_events(box, joined):
    _, tid = new_thread(box.uid)

    async def body():
        await box.connect()
        rec = await box.start(kind="monitor", thread_id=tid, max_events=1)
        box.say(rec["id"], "matched\n")
        await settled(rec["id"])
        if joined:
            await command_jobs.join(rec["id"], box.uid, 1, thread_id=tid)
        await box.restart(clean=True)
        await box.drop() if (box.uid, box.hid) in agent_hub._conns else None
        return rec["id"], command_jobs.pending_envelopes(box.uid, tid)

    job_id, items = run_async(body())
    assert [item["id"] for item in items] == ([f"{job_id}:e1"] if joined else [f"{job_id}:e1", job_id])
    command_jobs.mark_delivered([item["id"] for item in items], user_id=box.uid, thread_id=tid)
    assert row(job_id)["resume_state"] is None
    command_jobs._live.clear()
    command_jobs.recover()
    assert command_jobs.pending_envelopes(box.uid, tid) == []


@pytest.mark.parametrize("state", ["{", "[]", '{"events":42,"lines":3}', '{"seq":"x","events":[1,{"seq":"1"}],"lines":{"pending":4,"buf":7},"head":3}'])
def test_a_damaged_saved_state_does_not_stop_the_start(box, state):
    async def body():
        await box.connect()
        rec = await box.start(kind="monitor")
        await box.restart(clean=False)
        command_jobs._live.clear()
        agent_hub._held.clear()
        db.execute("UPDATE command_jobs SET resume_state=? WHERE id=?", (state, rec["id"]))
        command_jobs.recover()
        await box.connect(jobs=[rec["id"]])
        box.ws.reply(rec["id"], ok=True, exit=0, truncated=False)
        await settled(rec["id"])
        await box.drop()
        db.execute("UPDATE command_jobs SET resume_state=? WHERE id=?", (state, rec["id"]))
        command_jobs._live.clear()
        command_jobs.recover()  # nor does an ended one's
        return rec["id"]

    assert row(run_async(body()))["status"] == "completed"


def test_a_deeply_nested_ended_job_does_not_block_other_jobs(box, monkeypatch, caplog):
    _, tid = new_thread(box.uid)
    monkeypatch.setattr(command_jobs, "MAX_RESUME_CHARS", 100_000)
    good = json.dumps({"events": [{"seq": 1, "envelope": "matched"}]})
    for name, state in [("deep", "[" * 30_000 + "]" * 30_000), ("huge", good + " " * 100_000), ("good", good)]:
        db.execute(
            "INSERT INTO command_jobs (id,user_id,host_id,thread_id,command,timeout_ms,status,kind,created_at,finished_at,resume_state)"
            " VALUES (?,?,?,?, 'make',60000,'completed','monitor',?,?,?)",
            (name, box.uid, box.hid, tid, db.now(), db.now(), state),
        )
    command_jobs.recover()
    assert "resume state for job deep" in caplog.text and "resume state for job huge" in caplog.text
    [event] = command_jobs.pending_envelopes(box.uid, tid)
    assert event["id"] == "good:e1" and event["envelope"] == "matched"


def test_a_running_background_command_keeps_its_row_in_a_resumed_reply(box):
    from app import chat_recovery

    async def body():
        await box.connect()
        rec = await box.start()
        await box.restart()
        message = {"tools": [
            {"name": "run_terminal_command", "status": "running", "child_id": rec["id"]},
            {"name": "get_command_output", "status": "running", "child_id": rec["id"]},
            {"name": "run_terminal_command", "status": "running", "child_id": "0" * 12},
        ]}
        chat_recovery._settle_tools(message, box.uid)
        command_jobs.kill(rec["id"], box.uid)
        await settled(rec["id"])
        return [tool["status"] for tool in message["tools"]]

    assert run_async(body()) == ["running", "interrupted", "interrupted"]
