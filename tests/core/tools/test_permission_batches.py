"""Parallel permission asks answered together: a burst of calls (run_code's
Promise.all, several subagents) raises a card each, and one answer settles
the ones it obviously covers: the same call again, what a new grant covers,
and with Allow all / Deny all the rest of the same run's asks, never one only
the user may answer (denylist, protected value, secret)."""
import asyncio

import pytest

from app import db, permissions
from tests.core.helpers import quick_user
from tests.core.tools._support import CardUser, make_host, new_thread

ROOT = "/srv/app"


@pytest.fixture
def chat(fresh_db):
    uid = quick_user()
    _, tid = new_thread(uid)
    return type("Chat", (), {"uid": uid, "tid": tid, "host": make_host(uid, "box", default_cwd=ROOT)})


def waiting(chat, ask_id, *, run="run-1", tool="read_file", path="/etc/hosts", command="", grant=("dir", "/etc"),
            secret=0, user_only=0, kind="path"):
    db.execute(
        "INSERT INTO chat_permission_asks (id,user_id,thread_id,run_id,status,kind,tool,host_id,host,path,command,secret,"
        "grant_kind,grant_value,user_only,created_at,expires_at) VALUES (?,?,?,?,'pending',?,?,?,'box',?,?,?,?,?,?,?,?)",
        (ask_id, chat.uid, chat.tid, run, kind, tool, chat.host, path, command, secret, grant[0], grant[1], user_only,
         db.now(), "2999-01-01T00:00:00Z"),
    )


def states(chat):
    rows = db.fetchall("SELECT id, status, decision FROM chat_permission_asks WHERE thread_id=? ORDER BY id", (chat.tid,))
    return {r["id"]: (r["status"], r["decision"]) for r in rows}


def test_one_answer_settles_the_same_call_raised_again(chat):
    for ask in ("pa_a", "pa_b"):
        waiting(chat, ask, tool="run_terminal_command", path="", command="rm -rf build", grant=("", ""))
    waiting(chat, "pa_c", tool="run_terminal_command", path="", command="rm -rf dist", grant=("", ""))

    permissions.resolve(chat.uid, chat.tid, "pa_a", "allow")

    assert states(chat) == {"pa_a": ("allowed", "allow"), "pa_b": ("allowed", "allow"), "pa_c": ("pending", "")}
    permissions.resolve(chat.uid, chat.tid, "pa_c", "deny")
    assert states(chat)["pa_c"] == ("denied", "deny")


def test_allow_always_settles_the_waiting_asks_its_grant_covers_and_no_more(chat):
    waiting(chat, "pa_a", path="/data/in/a.csv", grant=("dir", "/data/in"))
    waiting(chat, "pa_b", path="/data/in/deep/b.csv", grant=("dir", "/data/in/deep"))
    waiting(chat, "pa_c", tool="write_file", path="/data/in/c.csv", grant=("dir", "/data/in"))  # a read grant covers no write
    waiting(chat, "pa_d", path="/data/inbox/d.csv", grant=("dir", "/data/inbox"))
    waiting(chat, "pa_e", path="/data/in/.env", grant=("file", "/data/in/.env"), secret=1)

    permissions.resolve(chat.uid, chat.tid, "pa_a", "allow_session")

    assert {k: v[0] for k, v in states(chat).items()} == {
        "pa_a": "allowed", "pa_b": "allowed", "pa_c": "pending", "pa_d": "pending", "pa_e": "pending"}


def test_allow_all_takes_the_runs_asks_but_never_one_only_the_user_may_answer(chat):
    waiting(chat, "pa_a", path="/etc/a")
    waiting(chat, "pa_b", tool="run_terminal_command", path="", command="kubectl delete ns x", grant=("", ""))
    waiting(chat, "pa_c", tool="run_terminal_command", path="", command="sudo id", grant=("", ""), user_only=1)
    waiting(chat, "pa_d", path="/home/dev/.aws/credentials", grant=("file", "/home/dev/.aws/credentials"), secret=1)
    waiting(chat, "pa_e", path="/etc/e", run="run-2")

    permissions.resolve(chat.uid, chat.tid, "pa_a", "allow_all")

    assert {k: v[0] for k, v in states(chat).items()} == {
        "pa_a": "allowed", "pa_b": "allowed", "pa_c": "pending", "pa_d": "pending", "pa_e": "pending"}
    permissions.resolve(chat.uid, chat.tid, "pa_c", "deny_all")
    assert {k: v[0] for k, v in states(chat).items()} == {
        "pa_a": "allowed", "pa_b": "allowed", "pa_c": "denied", "pa_d": "denied", "pa_e": "pending"}


def test_a_card_says_which_run_raised_it_and_whether_only_the_user_may_answer(chat):
    waiting(chat, "pa_a", user_only=1)
    [card] = permissions.pending_asks(chat.uid, chat.tid)
    assert card["group"] == "run-1" and card["user_only"] is True


def test_a_parallel_burst_of_the_same_call_shares_one_card(chat):
    user = CardUser(chat.uid, chat.tid, "allow")
    gate = permissions.Gate(user_id=chat.uid, thread_id=chat.tid, run_id="run-1", requester=None, unattended=False,
                            notify=user, cancel=None)

    async def burst():
        return await asyncio.gather(*(permissions.review(
            tool="read_file", args={"path": "/etc/hosts"}, user_id=chat.uid, host_id=chat.host, host_alias="box",
            root=ROOT, windows=False, gate=gate) for _ in range(4)))

    verdicts = asyncio.run(burst())

    assert all(v.allowed for v in verdicts)
    assert len(user.asks) == 1 and user.asks[0]["group"] == "run-1"
    assert [s for s, _ in states(chat).values()] == ["allowed"]


def test_the_same_call_after_the_answer_asks_again(chat):
    user = CardUser(chat.uid, chat.tid, "allow")
    gate = permissions.Gate(user_id=chat.uid, thread_id=chat.tid, run_id="run-1", requester=None, unattended=False,
                            notify=user, cancel=None)
    first = asyncio.run(permissions.review(tool="read_file", args={"path": "/etc/hosts"}, user_id=chat.uid,
                                           host_id=chat.host, host_alias="box", root=ROOT, windows=False, gate=gate))
    user.answer = "deny"
    second = asyncio.run(permissions.review(tool="read_file", args={"path": "/etc/hosts"}, user_id=chat.uid,
                                            host_id=chat.host, host_alias="box", root=ROOT, windows=False, gate=gate))
    assert first.allowed and not second.allowed and len(user.asks) == 2


def test_the_users_answer_to_a_call_the_judge_left_open_labels_its_verdict(chat, monkeypatch):
    from app import jev

    labelled = []

    async def no_verdict(user_id, thread_id, action, *, roots=None):
        return None

    monkeypatch.setattr(jev, "user_can_auto", lambda user_id: True)
    monkeypatch.setattr(jev, "judge", no_verdict)
    monkeypatch.setattr(jev, "note_answer", lambda *a: labelled.append(a))
    permissions.set_auto(chat.uid, chat.tid, True)
    user = CardUser(chat.uid, chat.tid, "deny")
    gate = permissions.Gate(user_id=chat.uid, thread_id=chat.tid, run_id="run-1", requester=None, unattended=False,
                            notify=user, cancel=None)

    verdict = asyncio.run(permissions.review(tool="read_file", args={"path": "/etc/hosts"}, user_id=chat.uid,
                                             host_id=chat.host, host_alias="box", root=ROOT, windows=False, gate=gate))

    assert not verdict.allowed
    [(uid, tid, action, answer)] = labelled
    assert (uid, tid, action["path"], answer) == (chat.uid, chat.tid, "/etc/hosts", "denied")
