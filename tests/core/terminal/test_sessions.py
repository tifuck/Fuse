"""Terminal sessions: flow control thresholds, credit to the connector,
the detached timeout, the audit row, and the project binding.

The registry runs for real; SSH channels are FakePty and connectors a fake
socket on the real hub. Nothing executes.
"""
import asyncio
import json
import threading
from unittest.mock import patch

import anyio
import pytest

from app import agent_hub, chats, ssh_pool, terminal
from app.web import terminal as routes
from tests.core.agents._support import agent_host
from tests.core.helpers import quick_user, run_async, wait_until_async
from tests.core.terminal._support import FakePty, PtyConnector, audit
from tests.core.tools._support import make_host, make_project

FRAME = terminal.FRAME_BYTES


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0)


def test_output_pauses_above_the_high_water_mark_and_resumes_below_the_low(ssh_ptys):
    uid = quick_user()
    hid = make_host(uid)

    async def body():
        s = await terminal.open_session(uid, "login", host_id=hid)
        pty = ssh_ptys[0]
        s.attach(terminal.Client())
        frames = terminal.HIGH_WATER // FRAME + 4
        for _ in range(frames):
            pty.emit(b"x" * FRAME)
        # The frame that crosses HIGH_WATER is the last one read.
        crossed = terminal.HIGH_WATER // FRAME + 1
        await wait_until_async(lambda: s.unacked == crossed * FRAME)
        await _settle()
        assert s.unacked == crossed * FRAME and pty.queue.qsize() == frames - crossed
        s.ack(s.unacked - terminal.LOW_WATER)  # exactly LOW_WATER left: still paused
        await _settle()
        assert pty.queue.qsize() == frames - crossed
        s.ack(1)
        await wait_until_async(lambda: pty.queue.qsize() == 0)
        await s.close("closed")

    run_async(body())


def test_a_detached_session_closes_after_the_grace_and_kills_its_shell(ssh_ptys, monkeypatch):
    uid = quick_user()
    hid = make_host(uid)
    monkeypatch.setattr(terminal, "DETACH_SECONDS", 0.05)

    async def body():
        s = await terminal.open_session(uid, "login", host_id=hid)
        client = terminal.Client()
        s.attach(client)
        s.detach(client)
        await wait_until_async(lambda: not s.alive)
        await asyncio.gather(*terminal._background)
        return s

    s = run_async(body())
    assert s.reason == "detached" and ssh_ptys[0].closed
    assert audit(s.id)["close_reason"] == "detached"


def test_a_failed_ssh_read_closes_the_channel(ssh_ptys):
    uid = quick_user()
    hid = make_host(uid)

    async def body():
        s = await terminal.open_session(uid, "login", host_id=hid)
        pty = ssh_ptys[0]

        async def broken(_n):
            raise ConnectionResetError("channel lost")

        pty.stdout.read = broken
        pty.emit(b"$ ")  # answers the read already waiting; the next one fails
        await wait_until_async(lambda: not s.alive)
        return s, pty

    s, pty = run_async(body())
    assert s.reason == "offline" and pty.closed


def test_socket_disconnect_during_teardown_still_finishes_the_close(ssh_ptys, monkeypatch):
    uid = quick_user()
    hid = make_host(uid)

    class Socket:
        closed = False

        async def accept(self):
            pass

        async def receive_text(self):
            return json.dumps({"t": "attach", "id": self.session.id})

        async def send_json(self, data):
            pass

        async def receive(self):
            return {"type": "websocket.disconnect"}

        async def close(self, code):
            await anyio.lowlevel.checkpoint()
            self.closed = True

    async def body():
        socket = Socket()
        session = socket.session = await terminal.open_session(uid, "login", host_id=hid)
        detach = session.detach
        with anyio.CancelScope() as scope:
            def disconnect(client):
                detach(client)
                scope.cancel()

            monkeypatch.setattr(session, "detach", disconnect)
            await routes._stream(socket, uid)
        assert socket.closed and session.client is None and session.alive
        await terminal.drain()

    run_async(body())


def test_cancelling_a_pending_ssh_drain_ends_the_session(ssh_ptys):
    uid = quick_user()
    hid = make_host(uid)

    async def body():
        s = await terminal.open_session(uid, "login", host_id=hid)
        pty = ssh_ptys[0]
        pty.stdin.drain = asyncio.Event().wait
        task = asyncio.create_task(s.write(b"paste"))
        await wait_until_async(lambda: pty.input)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pty.closed and not s.alive and s.reason == "offline"
        assert pty.input == b"paste" and s.bytes_in == 0
        await terminal.drain()

    run_async(body())


def test_connector_credit_follows_the_browser_and_runs_free_while_detached(fresh_db):
    uid = quick_user()
    host, token = agent_host(uid)
    hid = host["id"]

    async def body():
        ws = PtyConnector(token)
        task = asyncio.create_task(agent_hub.handle_socket(ws))
        await wait_until_async(lambda: agent_hub.has_cap(uid, hid, "pty"))
        s = await terminal.open_session(uid, "login", host_id=hid, cols=100, rows=30)
        job = ws.opens()[0]["id"]
        client = terminal.Client()
        s.attach(client)
        ws.output(job, b"hello")
        await wait_until_async(lambda: b"hello" in client.items)
        await _settle()
        assert ws.acks() == []  # not processed by the browser yet
        s.ack(5)
        await wait_until_async(lambda: ws.acks() == [5])
        await s.write(b"ls\r")
        s.detach(client)
        ws.output(job, b"more")
        await wait_until_async(lambda: ws.acks() == [5, 4])
        ws.reply(job, ok=True, exit=0)
        await wait_until_async(lambda: not s.alive)
        await asyncio.gather(*terminal._background)
        ws.drop()
        await asyncio.wait_for(task, 5)
        return s, ws, client

    s, ws, client = run_async(body())
    assert ws.opens()[0]["cols"] == 100 and ws.opens()[0]["shell"] == ""
    assert ws.binary == [bytes([2]) + ws.opens()[0]["id"].encode() + b"ls\r"]
    assert client.items[0]["t"] == "ready"
    assert (s.reason, s.exit_code) == ("exit", 0)


@pytest.mark.parametrize("frame", ["input", "ack", "resize"])
def test_connector_loss_closes_the_session_and_cancels_the_shell_on_reconnect(frame):
    uid = quick_user()
    host, token = agent_host(uid)
    hid = host["id"]

    async def body():
        ws = PtyConnector(token, inst="proc-a")
        task = asyncio.create_task(agent_hub.handle_socket(ws))
        await wait_until_async(lambda: agent_hub.has_cap(uid, hid, "pty"))
        s = await terminal.open_session(uid, "login", host_id=hid)
        job = ws.opens()[0]["id"]
        client = terminal.Client()
        s.attach(client)
        ws.output(job, b"hello")
        await wait_until_async(lambda: b"hello" in client.items)
        ws.drop()
        await asyncio.wait_for(task, 5)
        assert s.alive  # in reconnect grace
        if frame == "input":
            await s.write(b"test")
        elif frame == "ack":
            s.ack(5)
        else:
            await s.resize(100, 40)
        await wait_until_async(lambda: not s.alive)
        await asyncio.gather(*terminal._background)
        assert client.items[-1] == {"t": "exit", "code": None, "reason": "offline"}
        assert client.close_code == 4410 and client.drain
        back = PtyConnector(token, inst="proc-a", ptys=[job])
        task = asyncio.create_task(agent_hub.handle_socket(back))
        await wait_until_async(lambda: job in back.cancels())
        assert back.binary == [] and back.acks() == []
        back.drop()
        await asyncio.wait_for(task, 5)
        return s

    s = run_async(body())
    assert audit(s.id)["close_reason"] == "offline" and audit(s.id)["bytes_in"] == 0


def test_a_shell_never_reaped_ends_the_terminal_with_no_exit_code(fresh_db):
    uid = quick_user()
    host, token = agent_host(uid)

    async def body():
        ws = PtyConnector(token)
        task = asyncio.create_task(agent_hub.handle_socket(ws))
        await wait_until_async(lambda: agent_hub.has_cap(uid, host["id"], "pty"))
        s = await terminal.open_session(uid, "login", host_id=host["id"])
        client = terminal.Client()
        s.attach(client)
        ws.reply(ws.opens()[0]["id"], ok=True, exit=None)
        await wait_until_async(lambda: not s.alive)
        await asyncio.gather(*terminal._background)
        ws.drop()
        await asyncio.wait_for(task, 5)
        return s, client

    s, client = run_async(body())
    assert (s.reason, s.exit_code) == ("exit", None)
    assert client.items[-1] == {"t": "exit", "code": None, "reason": "exit"} and client.close_code == 4410
    assert audit(s.id)["exit_code"] is None and audit(s.id)["close_reason"] == "exit"


def test_attaching_to_a_session_that_just_ended_sends_the_exit(ssh_ptys):
    # The socket checks alive, then awaits a resize: the shell can exit there.
    uid = quick_user()
    hid = make_host(uid)

    async def body():
        s = await terminal.open_session(uid, "login", host_id=hid)
        ssh_ptys[0].exit(3)
        await wait_until_async(lambda: not s.alive)
        client = terminal.Client()
        s.attach(client)
        await asyncio.gather(*terminal._background)
        return s, client

    s, client = run_async(body())
    assert list(client.items) == [{"t": "exit", "code": 3, "reason": "exit"}]
    assert (client.close_code, client.drain) == (4410, True) and s.client is None


def test_terminal_opens_while_audit_insert_is_pending_but_close_waits_for_it(ssh_ptys, monkeypatch):
    uid = quick_user()
    hid = make_host(uid)
    started, release = threading.Event(), threading.Event()
    insert = terminal._audit_open

    def held(s):
        started.set()
        release.wait(5)
        insert(s)

    monkeypatch.setattr(terminal, "_audit_open", held)

    async def body():
        try:
            s = await terminal.open_session(uid, "login", host_id=hid)
            await wait_until_async(started.is_set)
            assert s.alive and audit(s.id) is None
            await s.close("closed")
            await _settle()
            assert ssh_ptys[0].closed
        finally:
            release.set()
        await terminal.drain()
        return s.id

    sid = run_async(body())
    terminal.recover()
    assert audit(sid)["close_reason"] == "closed"


@pytest.mark.parametrize("outcome", ["cancel", "error", "logout"])
def test_interrupted_terminal_open_releases_the_slot_and_records_one_close(monkeypatch, outcome):
    uid = quick_user()
    hid = make_host(uid)
    opening, fail = asyncio.Event(), asyncio.Event()

    async def open_pty(*args, **kwargs):
        opening.set()
        await fail.wait()
        raise terminal.HostError("unavailable", 409)

    monkeypatch.setattr(ssh_pool, "open_pty", open_pty)

    async def body():
        task = asyncio.create_task(terminal.open_session(uid, "login", host_id=hid))
        await wait_until_async(opening.is_set)
        sid = terminal.list_for(uid)[0]["id"]
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            if outcome == "logout":
                assert await terminal.close_where(uid, "logout") == 1
            fail.set()
            with pytest.raises(terminal.TerminalError, match="unavailable") as exc:
                await task
            assert exc.value.status_code == 409
        assert not terminal.list_for(uid)
        await terminal.drain()
        return sid

    with patch.object(terminal, "_audit_close", wraps=terminal._audit_close) as close:
        row = audit(run_async(body()))
    close.assert_called_once()
    assert row["closed_at"] and row["close_reason"] == ("logout" if outcome == "logout" else "error")


def test_stalled_ssh_open_releases_its_slot_and_closes_a_late_channel(monkeypatch):
    uid = quick_user()
    hid = make_host(uid)
    pty = FakePty(80, 24, None)
    opened = []

    async def open_pty(*args, **kwargs):
        opened.append(terminal.list_for(uid)[0]["id"])
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return pty

    monkeypatch.setattr(ssh_pool, "open_pty", open_pty)
    monkeypatch.setattr(terminal, "SSH_OPEN_SECONDS", 0)

    async def body():
        async with asyncio.timeout(2):
            with pytest.raises(terminal.TerminalError, match="timed out") as exc:
                await terminal.open_session(uid, "login", host_id=hid)
        assert exc.value.status_code == 504 and not terminal.list_for(uid)
        await wait_until_async(lambda: pty.closed)
        await terminal.drain()

    run_async(body())
    assert audit(opened[0])["close_reason"] == "error"


def test_the_audit_row_holds_metadata_and_never_the_bytes(ssh_ptys):
    uid = quick_user()
    hid = make_host(uid, "web")

    async def body():
        s = await terminal.open_session(uid, "sid-1", host_id=hid, client_ip="203.0.113.9", user_agent="UA/1")
        s.attach(terminal.Client())
        await s.write(b"echo hunter2\r")
        ssh_ptys[0].emit(b"hunter2\r\n")
        await wait_until_async(lambda: s.bytes_out)
        ssh_ptys[0].exit(0)
        await wait_until_async(lambda: not s.alive)
        await asyncio.gather(*terminal._background)
        return s

    s = run_async(body())
    row = audit(s.id)
    assert (row["user_id"], row["host_id"], row["alias"], row["transport"], row["remote_user"]) == (uid, hid, "web", "ssh", "dev")
    assert (row["close_reason"], row["exit_code"], row["bytes_in"], row["bytes_out"]) == ("exit", 0, 13, 9)
    assert (row["client_ip"], row["user_agent"], row["shell"]) == ("203.0.113.9", "UA/1", "login")
    assert row["closed_at"] and not any("hunter2" in str(value) for value in row.values())


def test_a_project_chat_opens_in_the_bound_folder_whatever_the_client_sends(ssh_ptys):
    uid = quick_user()
    bound, other = make_host(uid, "bound"), make_host(uid, "other")
    project = make_project(uid, bound, "/srv/app")
    thread = chats.create_thread(uid, model="offline", kind="project", host_id=bound, project_id=project)

    async def body():
        return await terminal.open_session(uid, "login", host_id=other, thread_id=thread["id"])

    s = run_async(body())
    assert (s.host_id, s.cwd, s.project_id) == (bound, "/srv/app", project)
    # The login shell must not start in $HOME if the bound folder is gone.
    assert ssh_ptys[0].command == "cd -- /srv/app && exec \"${SHELL:-/bin/sh}\" -l"
    assert audit(s.id)["cwd"] == "/srv/app"


def test_pings_from_a_client_that_does_not_read_queue_one_pong():
    class Socket:
        def __init__(self):
            self.pings, self.sent = 500, []

        async def receive(self):
            if not self.pings:
                return {"type": "websocket.disconnect"}
            self.pings -= 1
            return {"type": "websocket.receive", "text": json.dumps({"t": "ping"})}

        async def send_json(self, item):
            self.sent.append(item)

        async def close(self, code=1000):
            pass

    async def body():
        ws, client = Socket(), terminal.Client()
        await routes._reader(ws, None, client)
        assert list(client.items) == [{"t": "pong"}]
        sender = asyncio.create_task(routes._sender(ws, client))
        await wait_until_async(lambda: ws.sent)
        ws.pings = 1  # read again: the next ping is answered
        await routes._reader(ws, None, client)
        client.end(1000, drain=True)
        await sender
        return ws.sent

    assert run_async(body()) == [{"t": "pong"}] * 2
