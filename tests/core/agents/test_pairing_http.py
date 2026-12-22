"""Connector pairing (install codes and device tokens), the public connector
endpoints, and the Projects page event socket."""
import threading
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import agent_hub, agent_http, db, hosts, host_events
from app.hosts import HostError
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import quick_user


# -- pairing -------------------------------------------------------------------

def test_an_install_code_is_shown_once_and_stored_only_as_a_hash(fresh_db):
    uid = quick_user()
    with patch.object(hosts.settings, "public_base_url", "https://fuse.test"):
        pairing = hosts.mint_pairing(uid)
    code = pairing["code"]
    assert code.startswith("fuse_") and code in pairing["install"]
    assert pairing["install_mac"] == f"curl -fsSL https://fuse.test/i/{code}.mac | sh"
    row = db.fetchone("SELECT code, code_hash FROM host_pairings WHERE id=?", (pairing["id"],))
    assert row["code"] == "" and row["code_hash"] == hosts.token_hash(code)
    pending = hosts.list_pending_pairings(uid)
    assert [(p["id"], p["code"], p["install"]) for p in pending] == [(pairing["id"], "", "")]


def test_pairing_defaults_the_missing_username(fresh_db):
    uid = quick_user()
    view, _ = hosts.redeem_pairing(hosts.mint_pairing(uid)["code"], {"hostname": "box"})
    assert view["username"] == "user"


def test_a_code_pairs_one_machine_once(fresh_db):
    uid = quick_user()
    code = hosts.mint_pairing(uid)["code"]
    view, token = hosts.redeem_pairing(code, {"hostname": "laptop.local", "username": "ada", "os": "Windows"})
    assert (view["auth_type"], view["username"], view["agent_os"]) == ("agent", "ada", "windows")
    assert token.startswith("fa_")
    stored = db.fetchone("SELECT device_token_hash FROM user_hosts WHERE id=?", (view["id"],))["device_token_hash"]
    assert stored == hosts.token_hash(token) and token not in stored
    with pytest.raises(HostError) as again:
        hosts.redeem_pairing(code, {"hostname": "other"})
    assert again.value.status_code == 401
    assert len(hosts.list_bundle(uid)["hosts"]) == 1 and hosts.list_pending_pairings(uid) == []


def test_concurrent_redeems_of_one_code_pair_one_machine(fresh_db):
    uid = quick_user()
    code = hosts.mint_pairing(uid)["code"]
    barrier = threading.Barrier(2)
    outcomes = []

    def redeem(name):
        barrier.wait()
        try:
            outcomes.append(hosts.redeem_pairing(code, {"hostname": name})[1])
        except HostError:
            outcomes.append(None)

    threads = [threading.Thread(target=redeem, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(o is None for o in outcomes) == [False, True]
    assert len(hosts.list_bundle(uid)["hosts"]) == 1


def test_expired_cancelled_and_malformed_codes_are_refused(fresh_db):
    uid = quick_user()
    expired = hosts.mint_pairing(uid)
    db.execute("UPDATE host_pairings SET expires_at='2000-01-01T00:00:00Z' WHERE id=?", (expired["id"],))
    with pytest.raises(HostError, match="expired"):
        hosts.redeem_pairing(expired["code"], {})
    cancelled = hosts.mint_pairing(uid)
    assert hosts.cancel_pairing(uid, cancelled["id"])
    with pytest.raises(HostError):
        hosts.redeem_pairing(cancelled["code"], {})
    with pytest.raises(HostError):
        hosts.redeem_pairing("fuse_\nnot-a-code", {})
    assert hosts.list_bundle(uid)["hosts"] == []


def test_unused_codes_are_capped_and_another_user_cannot_cancel_them(fresh_db):
    uid, other = quick_user(), quick_user("other@core.test")
    made = [hosts.mint_pairing(uid) for _ in range(hosts.MAX_PENDING_PAIRINGS)]
    with pytest.raises(HostError, match="too many"):
        hosts.mint_pairing(uid)
    assert hosts.cancel_pairing(other, made[0]["id"]) is False
    assert len(hosts.list_pending_pairings(uid)) == hosts.MAX_PENDING_PAIRINGS


def test_the_connector_cap_refuses_a_pairing_without_burning_its_code(fresh_db):
    uid = quick_user()
    hosts.redeem_pairing(hosts.mint_pairing(uid)["code"], {"hostname": "one"})
    pairing = hosts.mint_pairing(uid)
    with patch.object(hosts, "MAX_AGENT_HOSTS", 1):
        with pytest.raises(HostError) as full:
            hosts.redeem_pairing(pairing["code"], {"hostname": "two"})
    assert full.value.status_code == 409
    assert db.fetchone("SELECT used_at FROM host_pairings WHERE id=?", (pairing["id"],))["used_at"] is None
    assert len(hosts.list_bundle(uid)["hosts"]) == 1
    view, _ = hosts.redeem_pairing(pairing["code"], {"hostname": "two"})
    assert view["hostname"] == "two"


def test_an_undone_pairing_reopens_the_code(fresh_db):
    uid = quick_user()
    code = hosts.mint_pairing(uid)["code"]
    view, token = hosts.redeem_pairing(code, {"hostname": "laptop"})
    # hello_ok (the only copy of the token) never reached the connector.
    with patch.object(hosts, "_evict_pool", side_effect=RuntimeError("after commit")):
        with pytest.raises(RuntimeError):
            hosts.undo_pairing(uid, view["id"], code)
    assert hosts.host_by_device_token(token) is None
    again, _ = hosts.redeem_pairing(code, {"hostname": "laptop"})
    assert [h["id"] for h in hosts.list_bundle(uid)["hosts"]] == [again["id"]]


def test_a_second_account_pairs_beside_the_first_and_a_reinstall_reuses_its_machine(fresh_db):
    uid, other = quick_user(), quick_user("other@core.test")
    first, first_token = hosts.redeem_pairing(hosts.mint_pairing(uid)["code"], {"hostname": "box"})
    # Another account installs on the same machine, which already holds uid's token.
    second, second_token = hosts.redeem_pairing(hosts.mint_pairing(other)["code"], {"hostname": "box"},
                                                [first_token])
    assert second["user_id"] == other and second_token not in (first_token, "")
    assert "reused" not in second and second["dead"] == []
    assert int(hosts.host_by_device_token(first_token)["id"]) == first["id"]
    # uid installs again: its own machine comes back, nothing new is created.
    pairing = hosts.mint_pairing(uid)
    again, token = hosts.redeem_pairing(pairing["code"], {"hostname": "box"}, [second_token, first_token])
    assert (again["reused"], again["id"], token) == (True, first["id"], first_token)
    assert len(hosts.list_bundle(uid)["hosts"]) == 1 and hosts.list_pending_pairings(uid) == []
    with pytest.raises(HostError):
        hosts.redeem_pairing(pairing["code"], {}, [first_token])  # still single-use
    hosts.reopen_pairing(uid, pairing["code"])
    assert hosts.redeem_pairing(pairing["code"], {}, [first_token])[0]["reused"]


def test_pairing_reports_held_tokens_whose_machine_was_removed(fresh_db):
    uid = quick_user()
    gone, gone_token = hosts.redeem_pairing(hosts.mint_pairing(uid)["code"], {"hostname": "a"})
    off, off_token = hosts.redeem_pairing(hosts.mint_pairing(uid)["code"], {"hostname": "b"})
    hosts.delete_host(uid, gone["id"])
    hosts.patch_host(uid, off["id"], {"disabled": True})
    view, token = hosts.redeem_pairing(hosts.mint_pairing(uid)["code"], {"hostname": "c"},
                                       [gone_token, off_token, "not-a-token", 7])
    # Removed: dead. Disabled: neither dead nor reused (it may come back).
    assert view["dead"] == [gone_token] and "reused" not in view and token not in (gone_token, off_token)
    assert not hosts.device_token_known(gone_token) and hosts.device_token_known(off_token)


def test_a_connector_host_has_no_ssh_secret_and_is_refused_when_disabled(fresh_db):
    import asyncio
    import json

    from app import workspace

    uid = quick_user()
    view, _ = hosts.redeem_pairing(hosts.mint_pairing(uid)["code"], {"hostname": "box"})
    with pytest.raises(HostError):
        hosts.secret_plain(uid, view["id"])
    hosts.patch_host(uid, view["id"], {"disabled": True})
    text, rec = asyncio.run(workspace.execute("run_terminal_command", json.dumps({"command": "echo hi"}),
                                              user_id=uid, bound_host_id=view["id"], bound_cwd="/tmp"))
    assert rec["status"] == "error" and "disabled" in text


# -- public endpoints ----------------------------------------------------------

@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(agent_http.router)
    app.include_router(host_events.router)
    return TestClient(app)


def test_the_connect_socket_pairs_a_machine_end_to_end(fresh_db, client):
    uid = quick_user()
    code = hosts.mint_pairing(uid)["code"]
    with client.websocket_connect("/agent/v1/connect") as ws:
        ws.send_json({"v": 1, "t": "hello", "code": code, "hostname": "wsbox", "user": "ada", "ver": "1.0.0"})
        hello = ws.receive_json()
        assert hello["t"] == "hello_ok" and hello["token"].startswith("fa_")
        assert agent_hub.is_online(uid, hello["host_id"])
    assert int(hosts.host_by_device_token(hello["token"])["id"]) == hello["host_id"]
    assert hosts.list_pending_pairings(uid) == []


def test_installers_need_an_https_origin_and_bake_only_valid_codes(client):
    with patch.object(hosts.settings, "public_base_url", "http://fuse.test"):
        assert client.get("/install.sh").status_code == 503
    with patch.object(hosts.settings, "public_base_url", "https://fuse.test"):
        good = client.get("/i/fuse_abcdefgh12")
        assert good.status_code == 200 and 'CODE="${1:-fuse_abcdefgh12}"' in good.text
        assert "fuse_abcdefgh12" in client.get("/i/fuse_abcdefgh12.ps1").text
        assert 'MAC_ONLY="0"' in good.text
        mac = client.get("/i/fuse_abcdefgh12.mac")
        assert mac.status_code == 200 and 'CODE="${1:-fuse_abcdefgh12}"' in mac.text and 'MAC_ONLY="1"' in mac.text
        assert client.get("/i/fuse_bad").status_code == 404
        assert client.get("/i/not_a_code").status_code == 404
    # A trailing newline must not become a multi-line default in the script.
    assert 'CODE="${1:-}"' in agent_http.install_script("fuse_abcdefgh12\n")


def test_the_installer_cleans_its_temp_dir_after_the_exec():
    script = agent_http.install_script("fuse_abcdefgh12")
    # exec drops the EXIT trap: something else must outlive the connector.
    cleanup = script.index('while kill -0 $$ 2>/dev/null; do sleep 2; done; rm -rf "$TMP") >/dev/null 2>&1 &')
    assert cleanup < script.index('exec "$TMP/fuse-agent" run') < script.index('exec "$TMP/fuse-agent" install')


def test_mac_binaries_are_served_and_listed_in_the_manifest(client, tmp_path):
    (tmp_path / "fuse-agent-macos-arm64").write_bytes(b"mach-o")
    with patch.object(agent_http, "DIST", tmp_path):
        assert client.get("/agent/dist/fuse-agent-macos-arm64").content == b"mach-o"
        assert client.get("/agent/dist/fuse-agent-macos-arm64.sha256").text.startswith(agent_http._sha256(tmp_path / "fuse-agent-macos-arm64"))
        assert list(agent_http.manifest_payload()["binaries"]) == ["macos-arm64"]


def test_dist_serves_only_known_binary_names(client):
    for name in ("../config.py", "..%2Fconfig.py", "fuse-agent-linux-amd64.sh", "fuse-agent-macos-amd64.exe", "VERSION"):
        assert client.get(f"/agent/dist/{name}").status_code == 404, name


def test_host_events_refuse_cross_origin_and_signed_out_sockets(fresh_db):
    from starlette.middleware.sessions import SessionMiddleware

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="core-test-only")
    app.include_router(host_events.router)
    client = TestClient(app)
    for headers, code in (({"origin": "https://evil.test"}, 4403), ({"origin": "http://testserver"}, 4401)):
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect("/hosts/events", headers=headers) as ws:
                ws.receive_json()
        assert closed.value.code == code


def test_host_events_keep_the_newest_updates_when_a_subscriber_lags():
    import asyncio

    async def body():
        host_events.start()
        queue = asyncio.Queue(maxsize=2)
        host_events._subscribers[7]["sock"] = queue
        try:
            for n in range(3):
                host_events.publish(7, {"n": n})
            host_events.publish(8, {"n": "other user"})
            await asyncio.sleep(0)  # publish hops onto the loop with call_soon_threadsafe
            return [queue.get_nowait()["n"] for _ in range(queue.qsize())]
        finally:
            host_events._subscribers.pop(7, None)
            host_events._loop = None

    assert asyncio.run(body()) == [1, 2]


def test_concurrent_host_event_sockets_cannot_pass_the_per_user_cap(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from app import accounts
    from tests.core.helpers import wait_until_async

    uid = 4242
    monkeypatch.setattr(accounts, "session_user", lambda session: {"id": uid})
    monkeypatch.setattr(hosts, "list_bundle", lambda user_id: {})

    class Sock:
        def __init__(self, gate):
            self.url = SimpleNamespace(scheme="ws", netloc="testserver")
            self.headers = {"origin": "http://testserver"}
            self.session = {"uid": uid}
            self.gate, self.accepting, self.closed = gate, False, None

        async def accept(self):
            self.accepting = True
            await self.gate.wait()

        async def close(self, code=1000):
            if self.closed is None:
                self.closed = code

        async def receive_text(self):
            await asyncio.Event().wait()

        async def send_json(self, data):
            raise OSError("gone")  # ends the socket right after it opens

    async def body():
        gate = asyncio.Event()
        socks = [Sock(gate) for _ in range(host_events.MAX_CONNECTIONS_PER_USER + 2)]
        tasks = [asyncio.create_task(host_events.events(s)) for s in socks]
        # Every open is either refused or parked in accept(): none has been counted by a finished accept yet.
        await wait_until_async(lambda: all(s.accepting or s.closed for s in socks))
        refused = [s.closed for s in socks if not s.accepting]
        held = host_events._event_sockets.get(uid)
        gate.set()
        await asyncio.gather(*tasks)
        return refused, held, host_events._event_sockets.get(uid)

    refused, held, after = asyncio.run(body())
    assert refused == [4429, 4429]
    assert held == host_events.MAX_CONNECTIONS_PER_USER and after is None


# -- machine routes and the stats socket ------------------------------------------

def _hello_token(ws, token):
    ws.send_json({"v": 1, "t": "hello", "token": token, "hostname": "box", "user": "u", "ver": "1.0.0"})
    return ws.receive_json()


def _locked_out(client, token):
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("/agent/v1/connect") as ws:
            assert _hello_token(ws, token)["t"] == "hello_err"
            ws.receive_json()
    return closed.value.code


@pytest.mark.parametrize("action", ["disable", "delete"])
def test_disabling_or_deleting_a_machine_drops_its_live_connector(fresh_db, action):
    uid = quick_user()
    view, token = hosts.redeem_pairing(hosts.mint_pairing(uid)["code"], {"hostname": "box"})
    hid = view["id"]
    with web_client() as client:
        sign_in(client, uid)
        with client.websocket_connect("/agent/v1/connect") as ws:
            assert _hello_token(ws, token)["t"] == "hello_ok" and agent_hub.is_online(uid, hid)
            if action == "disable":
                res = client.patch(f"/hosts/{hid}", json={"disabled": True})
            else:
                res = client.delete(f"/hosts/{hid}")
            assert res.status_code == 200, res.text
            reason = "disabled" if action == "disable" else "removed"
            assert ws.receive_json() == {"v": 1, "t": "bye", "reason": reason}
        assert not agent_hub.is_online(uid, hid)
        assert _locked_out(client, token) == 4401


def _stats_closed(client, host_id, origin="http://testserver"):
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(f"/hosts/{host_id}/stats", headers={"origin": origin}) as ws:
            ws.receive_json()
    return closed.value.code


def test_the_stats_socket_opens_only_for_the_users_own_enabled_connector(fresh_db):
    uid, other = quick_user(), quick_user("other@core.test")
    mine, _ = hosts.redeem_pairing(hosts.mint_pairing(uid)["code"], {"hostname": "mine"})
    theirs, _ = hosts.redeem_pairing(hosts.mint_pairing(other)["code"], {"hostname": "theirs"})
    off, _ = hosts.redeem_pairing(hosts.mint_pairing(uid)["code"], {"hostname": "off"})
    hosts.patch_host(uid, off["id"], {"disabled": True})
    with web_client() as client:
        sign_in(client, uid)
        assert _stats_closed(client, mine["id"], origin="https://evil.test") == 4403
        assert _stats_closed(client, theirs["id"]) == 4404
        assert _stats_closed(client, off["id"]) == 4404
        with patch.dict(host_events._stat_sockets, {uid: host_events.MAX_CONNECTIONS_PER_USER}):
            assert _stats_closed(client, mine["id"]) == 4429


def test_logout_closes_the_stats_socket_at_once(fresh_db):
    uid = quick_user()
    host, _ = hosts.redeem_pairing(hosts.mint_pairing(uid)["code"], {"hostname": "box"})
    with web_client() as client:
        sign_in(client, uid)
        with client.websocket_connect(f"wss://testserver/hosts/{host['id']}/stats",
                                      headers={"origin": "https://testserver"}) as ws:
            assert client.post("/logout", follow_redirects=False).status_code == 303
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
    assert closed.value.code == 4401 and uid not in host_events._stat_open
