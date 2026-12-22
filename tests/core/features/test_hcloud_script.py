"""The bundled hetzner-cloud skill's script: a root password never reaches the
output, a hand-edited expiry label or one undeletable server does not break
reap, create or list, the reaper's labels cannot be overridden, and remote
calls that could hang are bounded.
Its API calls are fakes; nothing reaches Hetzner or runs ssh."""
import http.client
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "app" / "bundled_skills" / "hetzner-cloud" / "scripts" / "hcloud.py"


@pytest.fixture
def hcloud(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("hcloud_skill_script", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "CONF_DIR", tmp_path / "conf")
    return mod


def server(sid, expires, protected=False):
    return {"protection": {"delete": protected}, "id": sid, "name": f"s{sid}", "status": "running", "server_type": {"name": "cx22"},
            "location": {"name": "fsn1"}, "public_net": {"ipv4": {"ip": "203.0.113.9"}, "ipv6": None},
            "created": "2026-11-25T00:00:00Z", "labels": {"managed-by": "fuse", "fuse-expires": expires}}


def test_a_non_numeric_expiry_is_skipped_with_a_warning(hcloud, monkeypatch, capsys):
    servers = [server(1, "1"), server(2, "soon"), server(3, "99999999999")]
    deleted = []
    monkeypatch.setattr(hcloud, "get_all", lambda path, key: servers)
    monkeypatch.setattr(hcloud, "delete_server", lambda s: deleted.append(s["id"]))
    assert [s["id"] for s in hcloud.reap(dry_run=False)] == [1]
    assert deleted == [1]
    assert "non-numeric" in capsys.readouterr().err
    assert hcloud.server_row(servers[1])["expires"] == "-"


def test_a_protected_or_undeletable_server_is_skipped_and_list_still_runs(hcloud, monkeypatch, capsys):
    servers = [server(1, "1", protected=True), server(2, "1"), server(3, "1")]
    deleted = []

    def delete_server(s):
        if s["id"] == 2:
            hcloud.die("DELETE /servers/2 -> HTTP 423 locked")
        deleted.append(s["id"])

    monkeypatch.setattr(hcloud, "get_all", lambda path, key: servers)
    monkeypatch.setattr(hcloud, "delete_server", delete_server)
    assert [s["id"] for s in hcloud.reap(dry_run=False)] == [3]
    assert deleted == [3]
    err = capsys.readouterr().err
    assert "s1 (1) has delete protection" in err and "could not reap expired server s2 (2)" in err

    hcloud.cmd_list(SimpleNamespace(all=False, json=True))
    assert [row["id"] for row in json.loads(capsys.readouterr().out)] == [1, 2, 3]


@pytest.mark.parametrize("label", ["managed-by=me", "fuse-expires=99999999999"])
def test_create_refuses_a_label_the_reaper_owns(hcloud, monkeypatch, capsys, label):
    calls = []
    monkeypatch.setattr(hcloud, "api", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(hcloud, "quote", lambda *a: calls.append(a))
    args = SimpleNamespace(type="cx22", location="fsn1", no_ipv4=False, yes=True, ttl="2h", label=["team=x", label])
    with pytest.raises(SystemExit):
        hcloud.cmd_create(args)
    assert calls == [] and "is reserved" in capsys.readouterr().err


def test_setup_and_background_launch_are_bounded(hcloud, monkeypatch, tmp_path):
    created = server(7, "99999999999")
    timeouts = []

    def remote(s, script, timeout=None, capture=False):
        timeouts.append(timeout)
        return 0, b"job-1\n"

    monkeypatch.setattr(hcloud, "remote", remote)
    monkeypatch.setattr(hcloud, "api", lambda method, path, body=None, token=None:
                        {"action": {}, "server": {"id": 7}} if method == "POST" else {"server": created})
    monkeypatch.setattr(hcloud, "wait", lambda action: None)
    monkeypatch.setattr(hcloud, "reap", lambda dry_run: [])
    monkeypatch.setattr(hcloud, "quote", lambda *a: {"hourly_net": "0.01", "currency": "EUR"})
    monkeypatch.setattr(hcloud, "ensure_agent_key", lambda: 1)
    monkeypatch.setattr(hcloud, "wait_ssh", lambda s: True)
    monkeypatch.setattr(hcloud, "ssh_argv", lambda s: ["ssh", "root@203.0.113.9"])
    monkeypatch.setattr(hcloud, "find_server", lambda ref: created)
    setup = tmp_path / "setup.sh"
    setup.write_text("true\n")
    hcloud.cmd_create(SimpleNamespace(type="cx22", location="fsn1", no_ipv4=False, no_ipv6=False, yes=True, ttl="2h",
                                      label=None, no_agent_key=False, ssh_key=None, name="box", image="ubuntu-24.04",
                                      user_data=None, setup=str(setup), setup_timeout=600, json=True))
    hcloud.cmd_run(SimpleNamespace(server="box", script=None, command=["--", "make"], bg=True, timeout=None, json=True))
    assert timeouts == [600, hcloud.LAUNCH_TIMEOUT]


def test_resize_does_not_force_power_off_on_status_error(hcloud, monkeypatch):
    actions = []
    monkeypatch.setattr(hcloud, "find_server", lambda ref: server(1, None))
    monkeypatch.setattr(hcloud, "quote", lambda *args: {})
    monkeypatch.setattr(hcloud, "wait", lambda action: None)
    monkeypatch.setattr(hcloud, "api", lambda method, path, *args: {"action": actions.append(path)})
    monkeypatch.setattr(hcloud, "wait_status", lambda *args, **kw: hcloud.die("read failed"))
    with pytest.raises(SystemExit):
        hcloud.cmd_resize(SimpleNamespace(server="s1", type="small", upgrade_disk=False, yes=True))
    assert actions == ["/servers/1/actions/shutdown"]


def test_job_list_propagates_ssh_failure(hcloud, monkeypatch, capsys):
    monkeypatch.setattr(hcloud, "find_server", lambda ref: server(1, None))
    monkeypatch.setattr(hcloud, "remote", lambda *args, **kw: (255, b""))
    with pytest.raises(SystemExit) as exc:
        hcloud.cmd_jobs(SimpleNamespace(server="s1", json=True))
    assert exc.value.code == 255 and not capsys.readouterr().out


def test_requested_setup_requires_the_agent_key(hcloud):
    with pytest.raises(SystemExit):
        hcloud.cmd_create(SimpleNamespace(ttl="2h", label=[], setup="setup.sh", no_agent_key=True))


def test_create_writes_the_root_password_to_a_private_file_not_the_output(hcloud, monkeypatch, capsys):
    created = server(7, "99999999999")

    def api(method, path, body=None, token=None):
        if method == "POST":
            return {"action": {}, "next_actions": [], "server": {"id": 7}, "root_password": "hunter2-root"}
        return {"server": created}

    monkeypatch.setattr(hcloud, "api", api)
    monkeypatch.setattr(hcloud, "wait", lambda action: None)
    monkeypatch.setattr(hcloud, "reap", lambda dry_run: [])
    monkeypatch.setattr(hcloud, "quote", lambda *a: {"hourly_net": "0.01", "currency": "EUR"})
    args = SimpleNamespace(type="cx22", location="fsn1", no_ipv4=False, no_ipv6=False, yes=True, ttl="2h",
                           label=None, no_agent_key=True, ssh_key=None, name="box", image="ubuntu-24.04",
                           user_data=None, setup=None, json=True)
    hcloud.cmd_create(args)

    out = capsys.readouterr().out
    assert "hunter2-root" not in out
    path = Path(json.loads(out)["root_password_file"])
    assert path.read_text().strip() == "hunter2-root"
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("command, script", [
    (["apt-get update && make test"], "apt-get update && make test\n"),
    (["--", "rm", "/tmp/a b"], "rm '/tmp/a b'\n"),
])
def test_run_takes_one_script_or_the_exact_arguments(hcloud, monkeypatch, command, script):
    sent = []
    monkeypatch.setattr(hcloud, "find_server", lambda ref: server(1, None))
    monkeypatch.setattr(hcloud, "remote", lambda s, text, timeout=None, capture=False: (sent.append(text), (0, b""))[1])
    with pytest.raises(SystemExit):
        hcloud.cmd_run(SimpleNamespace(server="s1", script=None, command=command, bg=False, timeout=None))
    assert sent == [script]


@pytest.mark.parametrize("bad", [TimeoutError("timed out"), http.client.IncompleteRead(b""), b"<html>"])
def test_one_bad_reply_does_not_stop_the_reaper(hcloud, monkeypatch, capsys, bad):
    class Reply:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            if isinstance(self.body, Exception):
                raise self.body
            return self.body

    def urlopen(req, timeout):
        done = json.dumps({"action": {"status": "success"}}).encode()
        return Reply(bad if req.full_url.endswith("/servers/1") else done)

    monkeypatch.setenv("HCLOUD_TOKEN", "not-a-real-token")
    monkeypatch.setattr(hcloud.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(hcloud, "get_all", lambda path, key: [server(1, "1"), server(2, "1")])
    assert [s["id"] for s in hcloud.reap(dry_run=False)] == [2]
    assert "could not reap expired server s1 (1)" in capsys.readouterr().err


def test_jobs_lists_a_command_cut_inside_a_character(hcloud, monkeypatch, capsys):
    monkeypatch.setattr(hcloud, "find_server", lambda ref: server(1, None))
    monkeypatch.setattr(hcloud, "remote", lambda *a, **k: (0, b"job-1\trunning\techo caf\xc3\n"))
    hcloud.cmd_jobs(SimpleNamespace(server="s1", json=True))
    assert json.loads(capsys.readouterr().out)[0]["command"].startswith("echo caf")


def test_a_job_is_running_only_when_its_identity_matches(hcloud, monkeypatch):
    sent = []
    monkeypatch.setattr(hcloud, "find_server", lambda ref: server(1, None))
    monkeypatch.setattr(hcloud, "remote", lambda s, text, timeout=None, capture=False: (sent.append(text), (0, b""))[1])
    hcloud.cmd_jobs(SimpleNamespace(server="s1", json=True))
    for cmd in (hcloud.cmd_wait, hcloud.cmd_logs):
        with pytest.raises(SystemExit):
            cmd(SimpleNamespace(server="s1", job="job-1", timeout=5, follow=True))
    assert len(sent) == 3
    for script in sent:
        body = script.removeprefix(hcloud.ALIVE)
        assert body != script and "alive " in body and "kill -0" not in body
    assert "boot_id" in hcloud.ALIVE and "identity" in hcloud.ALIVE


def test_an_all_digit_name_wins_over_an_id(hcloud, monkeypatch):
    named = {"123": [{"id": 7, "name": "123"}]}

    def api(method, path, body=None, token=None):
        if path.startswith("/servers?name="):
            return {"servers": named.get(path.partition("=")[2], [])}
        return {"server": {"id": int(path.rpartition("/")[2])}}

    monkeypatch.setattr(hcloud, "api", api)
    assert (hcloud.find_server("123")["id"], hcloud.find_server("456")["id"]) == (7, 456)
