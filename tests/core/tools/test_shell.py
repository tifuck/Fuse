"""run_terminal_command, get_command_output and kill_command.

The host is a recording fake (tests.core.tools._support.FakeShell): it is
asked to run the command, records it, and answers with the scripted output
of a real host. Nothing is executed. What is real: command_jobs (the job
row a reload or restart would see), the foreground/background handoff, the
output caps, the denylist and cwd confinement in front of the host.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from app import command_jobs, db, run_inbox, workspace
from app.workspace import WorkspaceError
from app.workspace_ops.common import join_wait_s
from tests.core.helpers import quick_user, run_async, wait_until_async
from tests.core.tools._support import FakeConnector, FakeFS, FakeShell, make_host, new_thread


async def tool(h, name, *, run_id="", thread_id=None, **args):
    text, rec = await workspace.execute(
        name, json.dumps(args), user_id=h.uid, bound_host_id=h.host_id, bound_cwd=h.root,
        run_id=run_id, thread_id=thread_id)
    return workspace.unlabel_host(h.alias, text), rec


def job_row(job_id):
    return db.fetchone("SELECT * FROM command_jobs WHERE id=?", (job_id,))


async def arrive_until_returned(call, run_id):
    """Signal an inbox arrival until the blocked call returns (a signal sent
    before its wait starts listening is not queued, so keep sending)."""
    def signalled():
        run_inbox.arrived(run_id, "steer-1")
        return call.done()

    await wait_until_async(signalled)
    return await call


def test_a_failing_command_completes_with_its_exit_code_and_both_streams(ssh_host):
    ssh_host.shell.on("make check", out="out\n", err="err\n", code=3)

    body, rec = run_async(tool(ssh_host, "run_terminal_command", command="make check"))

    assert ssh_host.shell.reached == ["make check"]
    assert rec["state"] == "completed" and rec["exit_code"] == 3
    assert rec["status"] == "done"  # a non-zero exit is still a finished command
    assert "exit_code: 3" in body
    assert "out" in rec["output"] and "err" in rec["output"]
    row = job_row(rec["id"])
    assert (row["status"], row["exit_code"], row["background"]) == ("completed", 3, 0)
    assert (row["command"], row["cwd"]) == ("make check", ssh_host.root)


def test_commands_run_in_the_working_root_and_cwd_stays_inside_it(ssh_host):
    ssh_host.fs.makedirs(f"{ssh_host.root}/sub")
    ssh_host.shell.on("ls", out="a\n")

    run_async(tool(ssh_host, "run_terminal_command", command="ls"))
    run_async(tool(ssh_host, "run_terminal_command", command="ls", cwd="sub"))
    first, second = ssh_host.shell.raw
    assert f"cd -- {ssh_host.root} || exit 1" in first
    assert f"cd -- {ssh_host.root}/sub || exit 1" in second

    for cwd in ("../", "/etc", f"{ssh_host.root}-other"):
        text, rec = run_async(tool(ssh_host, "run_terminal_command", command="ls", cwd=cwd))
        assert rec["status"] == "error" and "outside the project root" in text, cwd
    assert len(ssh_host.shell.raw) == 2


def test_a_home_cwd_is_confined_like_any_other(ssh_host):
    ssh_host.fs.makedirs(f"{ssh_host.home}/proj/sub")
    ssh_host.shell.on("ls", out="a\n")

    def ls(cwd, root):
        return run_async(workspace.execute("run_terminal_command", json.dumps({"command": "ls", "cwd": cwd}),
                                           user_id=ssh_host.uid, bound_host_id=ssh_host.host_id, bound_cwd=root))

    for root in (ssh_host.root, "~/proj"):
        for cwd in ("~", "$HOME", "~/other", "$HOME/other", "~/proj/../../etc", "$HOME/../../etc", "~root", "~\nid"):
            text, rec = ls(cwd, root)
            assert rec["status"] == "error", (root, cwd)
    assert ssh_host.shell.raw == []

    for cwd in ("~/proj/sub", "$HOME/proj/sub"):
        _, rec = ls(cwd, "~/proj")
        assert rec["status"] == "done" and 'cd -- "$HOME"/proj/sub || exit 1' in ssh_host.shell.raw[-1], cwd


def test_an_approved_home_cwd_runs_but_a_climbing_one_never_does(ssh_host):
    from app import permissions
    from tests.core.tools._support import CardUser

    ssh_host.fs.makedirs(f"{ssh_host.home}/other")
    ssh_host.shell.on("ls", out="a\n")
    _, tid = new_thread(ssh_host.uid)

    def ls(cwd):
        gate = permissions.Gate(user_id=ssh_host.uid, thread_id=tid, run_id="run-g", requester=None, unattended=False,
                                notify=CardUser(ssh_host.uid, tid, "allow"), cancel=None)
        return run_async(workspace.execute("run_terminal_command", json.dumps({"command": "ls", "cwd": cwd}), thread_id=tid,
                                           user_id=ssh_host.uid, bound_host_id=ssh_host.host_id, bound_cwd=ssh_host.root,
                                           gate=gate))

    for cwd in ("~/other", "$HOME/other"):
        text, rec = ls(cwd)
        assert rec["status"] == "done", text
    assert ssh_host.shell.reached == ["ls", "ls"]
    for cwd in ("~/../../etc", "$HOME/../../etc", "~root", "~\nid"):
        text, rec = ls(cwd)
        assert rec["status"] == "error" and ("outside the project root" in text or "invalid path" in text), cwd
    assert ssh_host.shell.reached == ["ls", "ls"]


def test_a_missing_cwd_stops_the_command_instead_of_running_it_elsewhere(ssh_host):
    _, rec = run_async(tool(ssh_host, "run_terminal_command", command="make", cwd="nosuch"))

    assert rec["state"] == "completed" and rec["exit_code"] == 1
    assert ssh_host.shell.asked == ["make"] and ssh_host.shell.reached == []
    # The wrapper stops on a failed cd instead of running the rest in $HOME.
    assert f"cd -- {ssh_host.root}/nosuch || exit 1" in ssh_host.shell.raw[0]


def test_a_working_directory_is_never_read_as_an_option_or_the_previous_one():
    from app.workspace_ops.transport import _probe_cmd, _shell_prefix

    assert [_shell_prefix(cwd) for cwd in ("-P", "-", "~", "~/-P", "$HOME/a b")] == [
        "cd -- -P", "cd -- ./-", 'cd -- "$HOME"', 'cd -- "$HOME"/-P', "cd -- \"$HOME\"/'a b'"]
    # PowerShell expands no ~ in a quoted string either: a bare one is the profile folder.
    assert _probe_cmd("~", windows=True).startswith("$p = $env:USERPROFILE\n")


# Destructive commands appear only here: as pure strings for the matcher, and
# once through the recording fake to prove nothing is even asked of a host.
DESTRUCTIVE = ("rm -rf /", "rm -rf /*", "rm --no-preserve-root -rf /", "mkfs.ext4 /dev/sda",
               "chmod -R 777 /", "x; reboot", "nohup poweroff", "echo x; sudo true", "bash -c 'shutdown now'",
               "ssh other true", "scp f other:")
WINDOWS_DESTRUCTIVE = ("Stop-Computer -Force", "Restart-Computer", "Format-Volume -DriveLetter D",
                       "Clear-Disk 1", "dir; shutdown /s")


def test_the_denylist_matches_catastrophic_commands():
    for command in DESTRUCTIVE:
        assert workspace.denied(command), command
    for command in WINDOWS_DESTRUCTIVE:
        assert workspace.denied(command, windows=True), command
    for command in ("rm -rf build", "ls /", "git status", "make test", "echo rebooted", "chmod 755 bin/run"):
        assert workspace.denied(command) is None, command


# Pure strings for the matcher only: quoted or escaped words, a command named
# by its path, power verbs, every-process signals and other privilege tools.
DENY_BYPASSES = ("\\sudo ls", '"sudo" ls', "s\\udo ls", "'reboot'", "/sbin/reboot", "systemctl reboot",
                 "systemctl --no-wall poweroff", "systemctl halt", "systemctl kexec", "systemctl suspend",
                 "systemctl hibernate", "init 0", "x && init 6", "telinit 1", "kill -9 -1", "kill -s KILL -1",
                 "doas ls", "pkexec ls",
                 # Leading blanks, assignments, ! and wrappers with their own options.
                 " sudo ls", "\tsudo ls", "cd x\n  sudo ls", "FOO=1 sudo ls",
                 "DEBIAN_FRONTEND=noninteractive sudo apt-get install -y jq", "env -i sudo ls", "env -u PATH sudo ls",
                 "timeout 5 sudo ls", "timeout -s KILL 5 sudo ls", "nice -n 5 sudo ls", "ionice -c 3 sudo ls",
                 "stdbuf -oL sudo ls", "command -p sudo ls", "! sudo ls", 'bash --norc -c "sudo ls"', "sh -e -c 'reboot'",
                 "FOO=1 ssh other true", " rm -rf /", "x; LANG=C reboot",
                 "loginctl reboot", "loginctl poweroff", "systemctl start reboot.target", "systemctl isolate poweroff.target",
                 "systemctl --no-block start halt.target")
WINDOWS_DENY_BYPASSES = (" shutdown -r -t 0", "dir;  shutdown /s", "& ('Stop-'+'Computer')", "& (\"Restart-\" + \"Computer\")")


def test_the_denylist_sees_through_quoting_and_covers_power_and_privilege_commands():
    for command in DENY_BYPASSES:
        assert workspace.denied(command), command
    for command in ("systemctl status nginx", "kill -9 1234", "echo init 0", "git commit -m 'docs: sudo usage'",
                    "grep -r reboot docs", " make test", "FOO=1 make", "env -i make", "timeout 5 make test",
                    "nice -n 5 make", "systemctl start nginx", "loginctl list-sessions", "FOO=sudo make", "echo sudo"):
        assert workspace.denied(command) is None, command
    for command in WINDOWS_DENY_BYPASSES:
        assert workspace.denied(command, windows=True), command
    for command in ("Get-Date", " Get-ChildItem", "Write-Output ('Get-'+'Date')"):
        assert workspace.denied(command, windows=True) is None, command


# Pure strings for the matcher only: programs that run a command from their
# arguments, which put options and values before it.
RUNNER_BYPASSES = ("strace -f sudo reboot", "script -qc 'sudo reboot' /dev/null", "tmux new-session -d 'sudo reboot'",
                   "systemd-run reboot", "nsenter -t 1 -m reboot", "strace -o /dev/null shutdown -h now",
                   "chroot /mnt sudo id", "flock /tmp/x.lock poweroff", "su -c 'halt'", "unshare -r ssh host",
                   "bwrap --bind / / --dev /dev reboot", "runuser -u bob -- sudo id", "/usr/bin/strace -e trace=all poweroff")
WINDOWS_RUNNER_BYPASSES = ("Start-Process shutdown -ArgumentList '/s'", "saps -FilePath shutdown.exe", "cmd /c shutdown /r",
                           "& 'C:\\Windows\\System32\\shutdown.exe' /s", "Invoke-Command { shutdown /s }")


def test_the_denylist_sees_commands_run_by_other_programs():
    for command in RUNNER_BYPASSES:
        assert workspace.denied(command), command
    for command in WINDOWS_RUNNER_BYPASSES:
        assert workspace.denied(command, windows=True), command
    for command in ("strace -f ls", "tmux ls", "python script.py", "echo the script reboots", "flock /tmp/x.lock make"):
        assert workspace.denied(command) is None, command
    for command in ("Start-Process notepad", "Get-WinEvent -LogName System"):
        assert workspace.denied(command, windows=True) is None, command


def test_a_denylisted_word_anywhere_asks_a_gated_caller_but_blocks_no_one():
    # A variable can run what no command start shows; so can any program.
    for command in ("cmd=sudo; $cmd id", "c=s\\udo; $c id", "foo-wrapper --run reboot", "man ssh", "grep sudo notes.txt",
                    "echo reboot", "mkfs.ext4 -n x", "telinit q", "x init 6", "/usr/bin/sudo id", "/sbin/reboot"):
        assert workspace.names_denied(command), command
        if command.startswith(("cmd=", "c=", "foo", "man", "grep", "echo")):
            assert workspace.denied(command) is None, command  # gateless callers run it as before
    for command in ("ssh-keygen -l -f key.pub", "cat ~/.ssh/config", "git log --oneline", "cat reboot.txt", "make sudoku",
                    "ls ./halt-notes", "openssh --version", "cat /etc/ssh/sshd_config"):
        assert workspace.names_denied(command) is None, command
    assert workspace.names_denied("Get-Content C:\\logs\\shutdown.log", windows=True) is None
    assert workspace.names_denied("cmd /c shutdown.exe /s", windows=True)


def test_only_a_hit_owed_to_sudo_alone_is_privilege_only():
    for command in ("sudo systemctl restart app", "sudo -n true", "doas service nginx reload", "pkexec make install"):
        assert workspace.denied(command) and workspace.privilege_only(command), command
    for command in ("sudo rm -rf /", "sudo reboot", "s\\udo reboot", "sudo ssh host", "sudo su", "sudo mkfs.ext4 /dev/sda",
                    "sudo sh -c 'rm -rf /'", "c=sudo; $c reboot"):
        assert not workspace.privilege_only(command), command


def test_denylisted_commands_are_never_sent_to_a_host(ssh_host):
    for command in DESTRUCTIVE:
        text, rec = run_async(tool(ssh_host, "run_terminal_command", command=command))
        assert rec["status"] == "error" and "denylist" in text, command
        text, rec = run_async(tool(ssh_host, "monitor", command=command, description="d"))
        assert rec["status"] == "error" and "denylist" in text, command
    assert ssh_host.shell.raw == []
    assert not db.fetchone("SELECT 1 FROM command_jobs")


def test_destructive_windows_commands_are_never_sent_to_a_windows_host(fresh_db, monkeypatch):
    from app import agent_hub

    uid = quick_user()
    host = make_host(uid, "win", default_cwd="C:\\proj", auth_type="agent", agent_os="windows", agent_version="1.9.0")
    fs = FakeFS()
    connector = FakeConnector(fs, FakeShell(fs))
    monkeypatch.setattr(agent_hub, "call", connector)

    for command in WINDOWS_DESTRUCTIVE:
        text, rec = run_async(workspace.execute("run_terminal_command", json.dumps({"command": command}),
                                                user_id=uid, bound_host_id=host, bound_cwd="C:\\proj"))
        assert rec["status"] == "error" and "denylist" in text, command
    assert connector.calls == []


def test_the_per_host_exec_budget_is_180_a_minute(ssh_host):
    # The budget's window has no public reader: spend 179 of it directly
    # (179 commands through command_jobs cost seconds of database writes).
    for _ in range(179):
        workspace._rate_ok(ssh_host.uid, ssh_host.host_id)
    ssh_host.shell.on("make", out="ok\n")

    _, last = run_async(tool(ssh_host, "run_terminal_command", command="make"))
    assert last["state"] == "completed"
    text, refused = run_async(tool(ssh_host, "run_terminal_command", command="make"))
    assert refused["status"] != "done" and "exec rate limit" in (text + str(refused.get("error")))
    assert ssh_host.shell.reached == ["make"]


def test_a_host_list_is_one_shell_family_of_known_hosts(ssh_host):
    make_host(ssh_host.uid, "box2", default_cwd="/srv")
    make_host(ssh_host.uid, "pc", default_cwd="C:\\p", auth_type="agent", agent_os="windows")

    assert workspace.host_list(ssh_host.uid, ["box", "BOX2", "box"]) == ["box", "box2"]
    for raw, why in ((["box", "pc"], "mixes Windows"), (["box", "nowhere"], "nowhere: unknown host alias"),
                     ([], "1-32"), (["h"] * 33, "1-32"), ("box", "1-32"), (["box", ""], "1-32")):
        with pytest.raises(WorkspaceError, match=why):
            workspace.host_list(ssh_host.uid, raw)


def test_one_host_may_be_a_plain_string(ssh_host):
    make_host(ssh_host.uid, "box2", default_cwd="/srv")
    ssh_host.shell.on("uptime", out="up\n")
    _, rec = run_async(tool(ssh_host, "run_terminal_command", command="uptime", host="box2"))
    assert rec["host"] == "box2" and rec["state"] == "completed"


def test_a_valid_host_list_inside_run_code_is_told_to_make_one_call_per_host(ssh_host):
    # The runner splits a direct call's list; only run_code's calls arrive whole.
    make_host(ssh_host.uid, "box2", default_cwd="/srv")
    text, rec = run_async(tool(ssh_host, "run_terminal_command", command="uptime", host=["box", "box2"]))
    assert rec["kind"] == "invalid_arguments" and text.startswith("inside run_code, host takes one alias")
    assert "hosts.map((host) => run_terminal_command({command, host}))" in text

    text, _ = run_async(tool(ssh_host, "run_terminal_command", command="uptime", host=["box", "nowhere"]))
    assert text.startswith("nowhere: unknown host alias")
    assert ssh_host.shell.reached == []


def test_a_join_reads_timeout_as_run_terminal_command_does():
    waits = [join_wait_s(a) for a in ({}, {"timeout_ms": 0}, {"timeout_ms": 1500}, {"timeout": 30}, {"timeout": 5000},
                                      {"timeout_ms": 9e9}, {"timeout_ms": "x"})]
    assert waits == [600, 0, 1.5, 30, 5, 600, 600]


def test_empty_and_oversized_commands_are_refused(ssh_host):
    text, rec = run_async(tool(ssh_host, "run_terminal_command", command="   "))
    assert rec["status"] == "error" and "command is required" in text
    text, rec = run_async(tool(ssh_host, "run_terminal_command", command="echo " + "x" * 8000))
    assert rec["status"] == "error" and "8000" in text
    assert ssh_host.shell.raw == []


def test_long_output_keeps_its_head_and_tail_and_counts_every_character(ssh_host):
    output = "".join(f"{i}\n" for i in range(1, 20001))
    ssh_host.shell.on("seq 1 20000", out=output)

    _, rec = run_async(tool(ssh_host, "run_terminal_command", command="seq 1 20000"))

    assert rec["output_chars"] == len(output) and rec["output_chars_exact"] is True
    assert rec["truncated"] is True
    row = job_row(rec["id"])
    assert row["out_chars"] == len(output)
    assert len(row["out"]) == command_jobs.OUT_TAIL_CHARS and row["out"].endswith("19999\n20000\n")
    body, _ = run_async(tool(ssh_host, "get_command_output", id=rec["id"]))
    assert "\n1\n2\n3\n" in body and body.rstrip().endswith("20000")
    assert "characters of output omitted" in body


def test_background_command_returns_an_id_at_once_and_joins_later(ssh_host):
    build = ssh_host.shell.on("make build", out="finished\n", hold=True)

    async def body():
        text, rec = await tool(ssh_host, "run_terminal_command", background=True, command="make build")
        assert rec["status"] == "running" and rec["background"] is True
        row = job_row(rec["id"])
        assert (row["status"], row["background"], row["notify"]) == ("running", 1, 1)
        build.release()
        joined, result = await tool(ssh_host, "get_command_output", id=rec["id"], timeout_ms=5000)
        return rec["id"], joined, result

    job_id, joined, result = run_async(body())

    assert result["state"] == "completed" and result["exit_code"] == 0
    assert "finished" in joined
    row = job_row(job_id)
    assert (row["status"], row["delivered"]) == ("completed", 1)  # the join was the delivery


def test_a_foreground_command_moves_to_the_background_when_something_arrives(ssh_host):
    build = ssh_host.shell.on("make build", out="released\n", hold=True)

    async def body():
        call = asyncio.create_task(tool(ssh_host, "run_terminal_command", run_id="run-x", command="make build"))
        text, rec = await arrive_until_returned(call, "run-x")
        moved = job_row(rec["id"])
        build.release()
        _, result = await tool(ssh_host, "get_command_output", id=rec["id"], timeout_ms=5000)
        return text, rec, moved, result

    text, rec, moved, result = run_async(body())

    assert text.startswith("Background results arrived for you")
    assert rec["status"] == "running" and rec["background"] is True
    assert (moved["background"], moved["notify"]) == (1, 1)
    assert result["state"] == "completed" and "released" in result["output"]


def test_a_foreground_command_past_its_timeout_moves_to_the_background(ssh_host):
    # The shortest foreground timeout is 1 s, so this test waits that long.
    build = ssh_host.shell.on("make build", out="late\n", hold=True)

    async def body():
        text, rec = await tool(ssh_host, "run_terminal_command", timeout=1, command="make build")
        build.release()
        _, result = await tool(ssh_host, "get_command_output", id=rec["id"], timeout_ms=5000)
        return text, rec, result

    text, rec, result = run_async(body())

    assert text.startswith("Command did not complete within its 1s timeout and was moved to the background.")
    assert rec["status"] == "running" and result["state"] == "completed"  # moved, not killed
    row = job_row(rec["id"])
    assert (row["status"], row["background"], row["notify"]) == ("completed", 1, 1)
    assert row["out"] == "late\n"


def test_a_bare_sleep_stops_instead_of_moving_to_the_background(ssh_host):
    ssh_host.shell.on("sleep 2", hold=True)

    async def body():
        call = asyncio.create_task(tool(ssh_host, "run_terminal_command", run_id="run-y", command="sleep 2"))
        text, rec = await arrive_until_returned(call, "run-y")
        await wait_until_async(lambda: job_row(rec["id"])["status"] == "cancelled")
        return text, rec

    text, rec = run_async(body())

    assert text.startswith("Sleep stopped early.")
    assert job_row(rec["id"])["status"] == "cancelled"
    assert ssh_host.conn.processes[0].killed


def test_kill_command_cancels_a_running_job_and_a_second_kill_is_harmless(ssh_host):
    ssh_host.shell.on("make serve", hold=True)
    _, tid = new_thread(ssh_host.uid)

    async def body():
        _, rec = await tool(ssh_host, "run_terminal_command", background=True, thread_id=tid, command="make serve")
        _, killed = await tool(ssh_host, "kill_command", id=rec["id"], thread_id=tid)
        await wait_until_async(lambda: job_row(rec["id"])["status"] == "cancelled" and job_row(rec["id"])["delivered"])
        _, again = await tool(ssh_host, "kill_command", id=rec["id"], thread_id=tid)
        return rec["id"], killed, again

    job_id, killed, again = run_async(body())

    assert killed["state"] == "cancelling"
    assert again["state"] == "cancelled"
    assert ssh_host.conn.processes[0].killed
    row = job_row(job_id)
    assert row["status"] == "cancelled" and row["delivered"] == 1
    # The model asked for the kill: its own receipt is not delivered again.
    assert command_jobs.pending_envelopes(ssh_host.uid, tid) == []


# -- connector ----------------------------------------------------------------

def test_a_connector_command_streams_stdout_and_labels_stderr(agent_host):
    agent_host.shell.on("make check", out="out\n", err="err\n", code=4)

    _, rec = run_async(tool(agent_host, "run_terminal_command", command="make check"))

    assert rec["state"] == "completed" and rec["exit_code"] == 4
    assert rec["output"] == "out\n[stderr]\nerr\n"
    assert [op for op, _ in agent_host.connector.calls if op.startswith("exec")][-1] == "exec_stream"


def test_a_running_connector_command_shows_its_output_before_it_exits(agent_host):
    finish = asyncio.Event()

    async def exec_stream(args, on_chunk):
        on_chunk("out", "collected 3 items\n")
        on_chunk("err", "warning: slow\n")
        await finish.wait()
        on_chunk("out", "3 passed\n")
        return {"ok": True, "exit": 0, "out": "", "err": "", "error": "", "truncated": False}

    agent_host.connector.op_exec_stream = exec_stream
    shown = []

    async def body():
        call = asyncio.create_task(workspace.execute(
            "run_terminal_command", json.dumps({"command": "pytest"}), user_id=agent_host.uid,
            bound_host_id=agent_host.host_id, bound_cwd=agent_host.root, on_output=shown.append))
        await wait_until_async(lambda: shown)
        finish.set()
        return await call

    _, rec = run_async(body())

    assert shown[0] == {"output": "collected 3 items\n[stderr]\nwarning: slow\n"}
    assert rec["output"] == "collected 3 items\n3 passed\n[stderr]\nwarning: slow\n"


def test_a_connector_command_defaults_python_to_unbuffered_output(agent_host):
    agent_host.shell.on("pytest", out="ok\n")

    run_async(tool(agent_host, "run_terminal_command", command="pytest"))

    sent = [args["cmd"] for op, args in agent_host.connector.calls if op == "exec_stream"][-1]
    assert sent == 'export PYTHONUNBUFFERED="${PYTHONUNBUFFERED:-1}"; pytest'


def test_an_ssh_command_defaults_python_to_unbuffered_output(ssh_host):
    ssh_host.shell.on("pytest", out="ok\n")

    run_async(tool(ssh_host, "run_terminal_command", command="pytest"))

    assert 'export PYTHONUNBUFFERED="${PYTHONUNBUFFERED:-1}"' in ssh_host.shell.raw[-1]


def test_a_connector_deadline_kill_is_a_timeout_not_an_exit(agent_host):
    agent_host.connector.overrides["exec_stream"] = {
        "ok": False, "exit": 137, "out": "partial\n", "err": "", "error": "timed out", "timeout": True,
        "termination_confirmed": True}

    _, rec = run_async(tool(agent_host, "run_terminal_command", command="make slow"))

    assert rec["state"] == "timed_out" and rec["exit_code"] is None
    assert "partial" in rec["output"] and rec["termination_confirmed"] is True


def test_a_command_the_connector_could_not_start_is_an_error_not_an_exit(agent_host):
    agent_host.shell.on("make quiet", code=2)

    _, rec = run_async(tool(agent_host, "run_terminal_command", command="make quiet"))
    assert rec["state"] == "completed" and rec["exit_code"] == 2  # a silent failing command still ran

    for error, code in (("invalid cwd", 127), ("invalid env", 1)):
        agent_host.connector.overrides["exec_stream"] = {"ok": False, "exit": code, "out": "", "err": "", "error": error}
        text, rec = run_async(tool(agent_host, "run_terminal_command", command="make"))
        assert rec["state"] != "completed" and rec.get("exit_code") is None, error
        assert f"connector could not execute command: {error}" in text


def test_a_temp_dir_another_account_owns_is_refused(ssh_host):
    cwd = "/tmp/fuse/c-1/s-1"
    h = SimpleNamespace(**{**vars(ssh_host), "root": cwd})  # a chat working in its temp dir
    h.shell.on("ls", out="a\n")

    _, rec = run_async(tool(h, "run_terminal_command", command="ls"))
    assert rec["state"] == "completed" and h.shell.reached == ["ls"]
    assert h.fs.mode("/tmp/fuse") == 0o700 and h.fs.mode(cwd) == 0o700

    h.fs.nodes["/tmp/fuse"].uid = 1001  # made first by another local user
    text, rec = run_async(tool(h, "run_terminal_command", command="ls"))
    assert rec["status"] == "error" and "refusing to use the Fuse temp dir: /tmp/fuse" in text
    text, rec = run_async(tool(h, "write_file", path=cwd + "/new/run.sh", content="echo hi\n"))
    assert rec["status"] == "error" and "refusing to use the Fuse temp dir" in text
    assert h.shell.reached == ["ls"] and not h.fs.exists(cwd + "/new/run.sh")


def test_the_posix_temp_dir_checks_each_folder_before_creating_its_child():
    script = workspace._fuse_temp_mkdir_cmd("/tmp/fuse/c-1/wt/x", False)
    loop = script.split("for d in ", 1)[1]
    assert "mkdir -p" not in script
    assert loop.index('mkdir -- "$d"') < loop.index('ls -ldn -- "$d"') < loop.index("exit 3") < loop.index("done")
    # Group write goes only from this account's folder in its private group, and the mode is read again.
    heal = '[ "$3" = "$u" ] && [ "$4" = "$g" ] && chmod g-w -- "$d" 2>/dev/null && set -- $(ls -ldn'
    assert '[ "$n" = "$(id -gn 2>/dev/null)" ] && g=$(id -g)' in script and loop.index(heal) < loop.index("exit 3")
    # Below a folder only this account may enter (drwx------, no ACL), checks stop.
    assert loop.index("exit 3") < loop.index("d???------|d???------.) p=1") < loop.index("done")


def test_a_group_writable_folder_under_a_private_temp_dir_is_used(ssh_host):
    # Telemetry 2026-11-30..12-12: unsafe_temp on worktrees and chat dirs a umask 002 git or mkdir made 775.
    cwd = "/tmp/fuse/c-1/wt"
    h = SimpleNamespace(**{**vars(ssh_host), "root": cwd})
    h.shell.on("git status", out="clean\n")
    h.fs.makedirs("/tmp/fuse", 0o700)
    h.fs.makedirs("/tmp/fuse/c-1", 0o775)
    h.fs.makedirs(cwd, 0o775)

    _, rec = run_async(tool(h, "run_terminal_command", command="git status"))
    assert rec["state"] == "completed" and h.shell.reached == ["git status"]


def test_a_umask_002_temp_dir_loses_group_write_unless_the_group_is_shared(ssh_host):
    cwd = "/tmp/fuse/c-1/wt"
    h = SimpleNamespace(**{**vars(ssh_host), "root": cwd})
    h.shell.on("git status", out="clean\n")
    h.fs.makedirs(cwd, 0o775)  # /tmp/fuse too: others may enter, so every folder is checked

    _, rec = run_async(tool(h, "run_terminal_command", command="git status"))
    assert rec["state"] == "completed" and h.shell.reached == ["git status"]
    assert [h.fs.mode(d) for d in ("/tmp/fuse", "/tmp/fuse/c-1", cwd)] == [0o755] * 3

    for mode, gid in ((0o775, 100), (0o777, 1000)):  # a shared group, everyone
        h.fs.chmod("/tmp/fuse/c-1", mode)
        h.fs.nodes["/tmp/fuse/c-1"].gid = gid
        text, rec = run_async(tool(h, "run_terminal_command", command="git status"))
        assert rec["status"] == "error" and "refusing to use the Fuse temp dir: /tmp/fuse/c-1 " in text
        assert h.fs.mode("/tmp/fuse/c-1") == mode


def test_the_windows_temp_dir_script_makes_private_folders_and_checks_each_one():
    # Text only: the script is never run here.
    script = workspace._fuse_temp_mkdir_cmd("%TEMP%\\fuse\\c-1\\it's", True)
    home = "(Join-Path $env:USERPROFILE 'AppData\\Local\\Temp\\fuse"
    assert f"$dirs = @({home}'), {home}\\c-1'), {home}\\c-1\\it''s'))" in script
    assert "SetAccessRuleProtection($true, $false)" in script and "CreateDirectory($d, $sec)" in script
    assert "$ok = @($me, 'S-1-5-18', 'S-1-5-32-544')" in script
    for check in ("ReparsePoint", "GetOwner(", "-band 0x500d0046", "InheritOnly", "'fuse-temp-unsafe:' + $d"):
        assert check in script, check
    # SYSTEM's C:\Windows\Temp is temp too, and any user may create folders there.
    script = workspace._fuse_temp_mkdir_cmd("C:/Windows/Temp/fuse/skills/demo-1", True)
    assert "$dirs = @(('C:\\Windows\\Temp\\fuse'), ('C:\\Windows\\Temp\\fuse\\skills'), " \
           "('C:\\Windows\\Temp\\fuse\\skills\\demo-1'))" in script


def test_an_older_connector_without_streaming_still_runs_the_command(agent_host):
    agent_host.connector.overrides["exec_stream"] = {"ok": False, "exit": None, "out": "", "err": "",
                                                     "error": "unknown op"}
    agent_host.shell.on("make legacy", out="legacy\n")

    _, rec = run_async(tool(agent_host, "run_terminal_command", command="make legacy"))

    assert rec["state"] == "completed" and rec["exit_code"] == 0 and rec["output"] == "legacy\n"
    assert [op for op, _ in agent_host.connector.calls][-2:] == ["exec_stream", "exec"]
