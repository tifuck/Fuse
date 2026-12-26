"""The SSH connection pool: one dial per host, reuse while in use, safe eviction.

The dial itself (ssh_pool._connect_once: vault, pinning, asyncssh) is the
boundary and is replaced by a counter handing out fake connections.
"""
import asyncio
import time
from types import SimpleNamespace

import pytest

from app import ssh_pool


class Conn:
    def __init__(self, channels=()):
        self._channels = list(channels)
        self.closed = False

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def pool(monkeypatch):
    """A private pool (and loop-free locks) for each test."""
    monkeypatch.setattr(ssh_pool, "unlocked", lambda uid: True)
    monkeypatch.setattr(ssh_pool, "_pool", {})
    monkeypatch.setattr(ssh_pool, "_gen", {})
    monkeypatch.setattr(ssh_pool, "_key_locks", {})
    monkeypatch.setattr(ssh_pool, "_lock", asyncio.Lock())
    return ssh_pool._pool


@pytest.fixture
def dials(monkeypatch):
    made = []

    async def connect_once(user_id, host_id, *, probe=False):
        await asyncio.sleep(0)  # a real dial yields; concurrent callers interleave here
        made.append(Conn())
        return made[-1], "ssh-ed25519", "digest"

    monkeypatch.setattr(ssh_pool, "_connect_once", connect_once)
    return made


def stale():
    return time.monotonic() - ssh_pool.IDLE_CLOSE - 5


def test_concurrent_first_uses_share_one_dial(dials):
    async def body():
        return await asyncio.gather(*(ssh_pool.connection(1, 9) for _ in range(5)))

    conns = asyncio.run(body())
    assert len(dials) == 1 and all(c is dials[0] for c in conns)
    assert asyncio.run(ssh_pool.connection(1, 9)) is dials[0]
    assert asyncio.run(ssh_pool.connection(1, 10)) is not dials[0]


def test_the_reaper_closes_idle_sessions_but_never_busy_ones(pool):
    idle, busy, fresh, sftp_only = Conn(), Conn(channels=["job"]), Conn(), Conn(channels=["sftp"])
    ssh_pool.note_cached_channel(sftp_only)
    pool.update({(1, 1): {"conn": idle, "last": stale()}, (1, 2): {"conn": busy, "last": stale()},
                 (1, 3): {"conn": fresh, "last": time.monotonic()}, (1, 4): {"conn": sftp_only, "last": stale()}})

    asyncio.run(ssh_pool.reap_idle())

    assert idle.closed and (1, 1) not in pool
    assert not busy.closed and (1, 2) in pool  # a running command's channel
    assert not fresh.closed and (1, 3) in pool
    assert sftp_only.closed and (1, 4) not in pool  # the cached SFTP channel alone is not "in use"


def test_a_shared_sftp_connection_is_only_idle_after_the_last_lease(pool, dials):
    from app import workspace

    conn = Conn(channels=["sftp"])
    pool[(1, 5)] = {"conn": conn, "last": time.monotonic()}
    exits = []

    async def start():
        return SimpleNamespace(exit=lambda: exits.append(True))

    conn.start_sftp_client = start

    async def body():
        async with await workspace._sftp(1, 5):
            with pytest.raises(asyncio.CancelledError):
                async with await workspace._sftp(1, 5):
                    raise asyncio.CancelledError
            pool[(1, 5)]["last"] = stale()
            await ssh_pool.reap_idle()
            assert not conn.closed and not exits
            assert await ssh_pool.connection(1, 5) is conn
            pool[(1, 5)]["last"] = stale()
        await ssh_pool.reap_idle()
        assert conn.closed and not dials

    asyncio.run(body())


def test_a_busy_connection_past_the_idle_window_is_reused_not_replaced(pool, dials):
    busy = Conn(channels=["running-job"])
    pool[(1, 5)] = {"conn": busy, "last": stale()}

    assert asyncio.run(ssh_pool.connection(1, 5)) is busy
    assert not busy.closed and dials == []


def test_a_locked_vault_refuses_a_pooled_connection(pool, monkeypatch):
    pool[(1, 5)] = {"conn": Conn(), "last": time.monotonic()}
    monkeypatch.setattr(ssh_pool, "unlocked", lambda uid: False)
    with pytest.raises(ssh_pool.SshError, match="vault locked"):
        asyncio.run(ssh_pool.connection(1, 5))


def test_a_connect_racing_an_eviction_is_discarded(pool, monkeypatch):
    old_key, new_key = Conn(), Conn()
    calls = []

    async def connect_once(user_id, host_id, *, probe=False):
        calls.append(1)
        if len(calls) == 1:
            ssh_pool.evict(user_id, host_id)  # the host's pin changed while this dial ran
            return old_key, "a", "d"
        return new_key, "a", "d"

    monkeypatch.setattr(ssh_pool, "_connect_once", connect_once)
    got = asyncio.run(ssh_pool.connection(1, 7))

    assert got is new_key and old_key.closed
    assert pool[(1, 7)]["conn"] is new_key
    ssh_pool.evict(1, 7)
    assert new_key.closed and (1, 7) not in pool


@pytest.mark.parametrize("address, private", [
    ("192.168.254.77", True), ("172.31.250.9", True), ("10.200.1.2", True), ("::ffff:192.168.254.77", True),
    ("fd12:3456::7", None), ("127.0.0.1", None), ("169.254.169.254", None), ("::1", None), ("0.0.0.0", None),
])
def test_hosts_on_private_or_local_addresses_are_never_dialed_by_default(monkeypatch, address, private):
    """private=True: allowed only with ALLOW_PRIVATE_HOSTS; None: never (loopback, link-local, ULA)."""
    monkeypatch.setattr(ssh_pool.settings, "allow_private_hosts", False)
    with pytest.raises(ssh_pool.SshError):
        ssh_pool.resolve_public(address, 22)

    monkeypatch.setattr(ssh_pool.settings, "allow_private_hosts", True)
    if private:
        assert ssh_pool.resolve_public(address, 22) == [address]
    else:
        with pytest.raises(ssh_pool.SshError):
            ssh_pool.resolve_public(address, 22)


@pytest.mark.parametrize("ip", ["64:ff9b::7f00:1", "::a00:1", "::7f00:1"])
def test_names_resolving_to_v6_forms_of_private_v4_are_refused(monkeypatch, ip):
    """NAT64 and IPv4-compatible addresses reach the IPv4 host they embed."""
    monkeypatch.setattr(ssh_pool.settings, "allow_private_hosts", False)
    monkeypatch.setattr(ssh_pool.socket, "getaddrinfo", lambda host, port, *a, **kw: [(10, 1, 6, "", (ip, port, 0, 0))])
    with pytest.raises(ssh_pool.SshError, match="blocked address"):
        ssh_pool.resolve_public("sneaky.example.com", 22)


def test_a_public_address_is_dialable():
    assert ssh_pool.resolve_public("93.184.216.34", 22) == ["93.184.216.34"]


@pytest.fixture
def dialed(monkeypatch):
    """asyncssh.connect replaced by a recorder that never reaches the network."""
    import asyncssh

    calls = []
    pub = {"hostname": "box.example.com", "port": 22, "username": "u", "auth_type": "password",
           "fingerprint": "f" * 64, "key_algo": "ssh-ed25519"}
    monkeypatch.setattr(ssh_pool, "_dial_target", lambda user_id, host_id: ("pw", None, pub, ["93.184.216.34"]))
    monkeypatch.setattr(ssh_pool, "set_host_status", lambda *a, **kw: calls.append(("status", kw)))

    async def connect(**kwargs):
        calls.append(("connect", kwargs))
        raise calls_errors.pop(0)

    calls_errors: list = []
    monkeypatch.setattr(asyncssh, "connect", connect)
    return calls, calls_errors


def test_cancelled_pty_open_does_not_hold_the_connect_gate_on_a_stalled_close(dialed, monkeypatch):
    import asyncssh

    conn = Conn()
    opening = asyncio.Event()

    async def connect(**kwargs):
        return conn

    async def run(*args, **kwargs):
        opening.set()
        await asyncio.Event().wait()

    conn.get_extra_info = lambda name: None
    conn.get_server_host_key = lambda: SimpleNamespace(export_public_key=lambda: b"key")
    conn.run = run
    conn.wait_closed = asyncio.Event().wait
    monkeypatch.setattr(asyncssh, "connect", connect)
    monkeypatch.setattr(ssh_pool, "_key_id", lambda key: ("ssh-ed25519", "f" * 64))
    monkeypatch.setattr(ssh_pool, "CONNECT_CLOSE_SECONDS", 0)

    async def body():
        task = asyncio.create_task(ssh_pool.open_pty(1, 2, cols=80, rows=24))
        await opening.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(1):
                await task
        assert conn.closed and not ssh_pool._connect_gate((1, 2)).locked()

    asyncio.run(body())


def test_a_probe_offers_no_credential_of_the_server_and_reads_no_ssh_config(dialed):
    calls, errors = dialed
    errors.append(ConnectionRefusedError())
    with pytest.raises(ssh_pool.SshError):
        asyncio.run(ssh_pool.probe(1, 2))
    kwargs = calls[0][1]
    assert kwargs["client_keys"] is None and kwargs["password"] is None
    assert kwargs["agent_path"] is None and kwargs["config"] is None
    assert not any(kwargs[k] for k in ("public_key_auth", "password_auth", "kbdint_auth", "gss_auth", "host_based_auth"))


def test_a_pinned_connect_uses_only_the_stored_secret(dialed):
    calls, errors = dialed
    errors.append(OSError("down"))
    with pytest.raises(ssh_pool.SshError):
        asyncio.run(ssh_pool.test(1, 2))
    kwargs = calls[0][1]
    assert kwargs["password"] == "pw" and kwargs["client_keys"] is None
    assert kwargs["agent_path"] is None and kwargs["config"] is None


def test_probe_failures_read_the_same_whatever_is_on_the_port(dialed):
    calls, errors = dialed
    errors.extend([ConnectionRefusedError(), asyncio.TimeoutError(), ValueError("not ssh")])
    seen = set()
    for _ in range(3):
        with pytest.raises(ssh_pool.SshError) as exc:
            asyncio.run(ssh_pool.probe(1, 2))
        seen.add(exc.value.detail)
    assert seen == {"could not reach an SSH server"}


def test_a_name_no_resolver_can_encode_reads_as_unresolved():
    with pytest.raises(ssh_pool.SshError, match="could not be resolved"):
        ssh_pool.resolve_public("a" * 64 + ".example.com", 22)


def test_a_disabled_host_is_never_dialed_and_can_be_enabled_again(fresh_db, monkeypatch):
    from app import hosts
    from tests.core.helpers import quick_user
    from tests.core.tools._support import make_host

    monkeypatch.setattr(ssh_pool, "resolve_public", lambda *a: pytest.fail("dialed"))
    uid = quick_user()
    hid = make_host(uid)
    hosts.patch_host(uid, hid, {"disabled": True})
    for dial in (ssh_pool.probe, ssh_pool.test, ssh_pool.connection):
        with pytest.raises(hosts.HostError, match="host is disabled"):
            asyncio.run(dial(uid, hid))
    assert hosts.get_host(uid, hid)["last_error"] == ""
    hosts.patch_host(uid, hid, {"disabled": False})
    with pytest.raises(hosts.HostError, match="vault locked"):  # past the disabled check
        asyncio.run(ssh_pool.test(uid, hid))
