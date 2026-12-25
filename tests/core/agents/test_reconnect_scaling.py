"""Handshake races and admission for connector fleets behind a single NAT."""
import asyncio
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import agent_http, agent_hub, hosts, security
from tests.core.agents._support import ConnectorWS, agent_host
from tests.core.helpers import quick_user, run_async, wait_until_async


class SlowHello(ConnectorWS):
    def __init__(self, **hello):
        super().__init__({"t": "hello", **hello})
        self.sending = asyncio.Event()
        self.resume = asyncio.Event()

    async def send_json(self, obj):
        if obj["t"] == "hello_ok":
            self.sending.set()
            await self.resume.wait()
        await super().send_json(obj)


@pytest.mark.parametrize("stall", ["recheck", "send"])
def test_one_stalled_hello_does_not_block_another_machine_or_survive_rotation(fresh_db, monkeypatch, stall):
    uid = quick_user()
    slow, token = agent_host(uid, "slow")
    other, other_token = agent_host(uid, "other")
    checked, resume = threading.Event(), threading.Event()
    current = hosts.agent_token_current

    def recheck(user_id, host_id, digest):
        ok = current(user_id, host_id, digest)
        if host_id == slow["id"]:
            checked.set()
            assert resume.wait(5)
        return ok

    if stall == "recheck":
        monkeypatch.setattr(hosts, "agent_token_current", recheck)

    async def body():
        ws = SlowHello(token=token)
        task = asyncio.create_task(agent_hub.handle_socket(ws))
        try:
            await wait_until_async(checked.is_set if stall == "recheck" else ws.sending.is_set)
            back = ConnectorWS({"t": "hello", "token": other_token})
            back.drop()
            await agent_hub.handle_socket(back)
            assert back.sent[0]["host_id"] == other["id"]
            await hosts.rotate_agent_token(uid, slow["id"])
        finally:
            resume.set()
            ws.resume.set()
            ws.drop()
        await task
        if stall == "recheck":
            assert all(m["t"] != "hello_ok" for m in ws.sent)
        assert ws.sent[-1]["t"] == "bye"
        assert not agent_hub.is_online(uid, slow["id"])

    run_async(body())


def test_hello_send_timeout_reopens_a_pairing(fresh_db, monkeypatch):
    uid = quick_user()
    code = hosts.mint_pairing(uid)["code"]
    monkeypatch.setattr(agent_hub, "HELLO_SEND_TIMEOUT", 0)
    with pytest.raises(TimeoutError):
        run_async(agent_hub.handle_socket(SlowHello(code=code)))
    assert hosts.list_bundle(uid)["hosts"] == []
    assert hosts.redeem_pairing(code)[0]["user_id"] == uid


def test_stalled_replacement_leaves_the_live_socket_and_its_jobs_intact(fresh_db, monkeypatch):
    uid = quick_user()
    host, token = agent_host(uid)
    hid = host["id"]

    async def body():
        live = ConnectorWS({"t": "hello", "token": token})
        task = asyncio.create_task(agent_hub.handle_socket(live))
        await wait_until_async(lambda: agent_hub.is_online(uid, hid))
        caller = asyncio.create_task(agent_hub.call(uid, hid, "exec"))
        await wait_until_async(live.jobs)
        monkeypatch.setattr(agent_hub, "HELLO_SEND_TIMEOUT", 0)
        with pytest.raises(TimeoutError):
            await agent_hub.handle_socket(SlowHello(token=token))
        assert agent_hub.is_online(uid, hid) and not live.closed
        live.reply(live.jobs()[0]["id"], ok=True, out="still here")
        assert (await caller)["out"] == "still here"
        live.drop()
        await task

    run_async(body())


@pytest.fixture
def budgets(monkeypatch):
    limiter = security.RateLimiter()
    monkeypatch.setattr(agent_http, "limiter", limiter)
    monkeypatch.setattr(agent_hub, "limiter", limiter)


def test_a_fleet_reconnects_and_recovers_a_job_past_300_opens_from_one_ip(budgets, monkeypatch):
    class Peer(ConnectorWS):
        client = SimpleNamespace(host="192.0.2.1")

        async def accept(self):
            pass

    # Keep the full route, limiter, pending-job handoff and receive loop;
    # stand in for hundreds of machines' DB reads and status writes.
    rows = {f"machine-{i}": {"user_id": 1, "id": i, "alias": str(i)} for i in range(1, 302)}
    monkeypatch.setattr(hosts, "host_by_device_token", rows.get)
    monkeypatch.setattr(hosts, "agent_token_current", lambda uid, hid, digest: digest == hosts.token_hash(f"machine-{hid}"))
    monkeypatch.setattr(hosts, "touch_agent", lambda *args, **kwargs: None)
    monkeypatch.setattr(hosts, "enable_coding_if_off", lambda uid: None)
    monkeypatch.setattr(hosts, "mark_agent_offline", lambda uid, hid: None)

    async def body():
        fleet = [Peer({"t": "hello", "token": f"machine-{i}"}) for i in range(1, 301)]
        for ws in fleet:
            ws.drop()
        await asyncio.gather(*(agent_http.connect(ws) for ws in fleet))
        assert all(ws.sent[0]["t"] == "hello_ok" for ws in fleet)
        job = "abcdef123456"
        attached = asyncio.Event()
        waiter = asyncio.create_task(agent_hub.attach(1, 301, job, None, attached.set))
        await wait_until_async(lambda: (1, 301) in agent_hub._held)
        back = Peer({"t": "hello", "token": "machine-301", "jobs": [job]})
        back.reply(job, ok=True, out="done")
        back.drop()
        await agent_http.connect(back)
        assert attached.is_set() and (await waiter)["out"] == "done"
        assert not back.jobs() and not back.cancels()

    run_async(body())


def test_reconnect_abuse_is_limited_per_machine_and_bad_tokens_per_ip(fresh_db, budgets, monkeypatch):
    uid = quick_user()
    _, one = agent_host(uid, "one")
    _, two = agent_host(uid, "two")
    monkeypatch.setattr(agent_hub, "RECONNECT_LIMIT", 1)
    monkeypatch.setattr(agent_hub, "HELLO_IP_LIMIT", 1)
    app = FastAPI()
    app.include_router(agent_http.router)

    with TestClient(app) as client:
        def hello(**fields):
            with client.websocket_connect("/agent/v1/connect") as ws:
                ws.send_json({"t": "hello", **fields})
                return ws.receive_json()

        assert hello(code=hosts.mint_pairing(uid)["code"])["t"] == "hello_ok"
        code = hosts.mint_pairing(uid)["code"]
        with pytest.raises(WebSocketDisconnect) as closed:
            hello(code=code, token=one)
        assert closed.value.code == 4429
        assert hosts.redeem_pairing(code)[0]["user_id"] == uid
        assert hello(token=one)["t"] == "hello_ok"
        with pytest.raises(WebSocketDisconnect) as closed:
            hello(token=one)
        assert closed.value.code == 4429
        assert hello(token=two)["t"] == "hello_ok"
        assert hello(token="fa_" + "x" * 30)["code"] == "auth"
        with pytest.raises(WebSocketDisconnect) as closed:
            hello(token="fa_" + "y" * 30)
        assert closed.value.code == 4429
