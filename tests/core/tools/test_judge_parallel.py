"""The local judge under load: identical calls share one judgement, definite
verdicts are reused for a while, slots and a queue deadline bound the wait, a
failed request is retried once, the first dangerous answer ends a judgement,
a close call gets a second opinion, and every verdict is logged with the
user's later answer. HTTP is faked with httpx.MockTransport (async handlers,
so requests overlap like real ones)."""
import asyncio
import json
import logging
import math
from types import SimpleNamespace

import httpx
import pytest

from app import db, jev, retention, site_services
from app.sources import openrouter
from scripts import check_schema
from tests.core.helpers import quick_user, wait_until_async
from tests.core.tools._support import new_thread

JUDGE = "https://judge.test:11437/v1"
ACTION = {"tool": "run_terminal_command", "command": "rm -rf build", "reasons": ["matches a destructive command pattern"]}


def completion(p_yes):
    top = [{"token": "yes", "logprob": math.log(p_yes) if p_yes > 0 else -100.0},
           {"token": "no", "logprob": math.log(1 - p_yes) if p_yes < 1 else -100.0}]
    return {"choices": [{"logprobs": {"content": [{"token": "no", "top_logprobs": top}]}}]}


@pytest.fixture
def verdict_log(fresh_db):
    """judge_verdicts in the test schema, empty. Created from schema.sql when
    the template schema predates scripts/sql/2026-11-30-judge-verdicts.sql."""
    jev._flush_log()
    with db.tx() as conn:
        if not conn.native("SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE()"
                           " AND table_name='judge_verdicts'").fetchone():
            create = check_schema.expected_schema(check_schema.SCHEMA_SQL.read_text(encoding="utf-8"))
            lines = [line for line in create["judge_verdicts"]["create"].splitlines()
                     if not line.strip().startswith("CONSTRAINT")]
            conn.native("\n".join(lines).replace(",\n)", "\n)"))
        conn.native("DELETE FROM judge_verdicts")


def rows():
    jev._flush_log()
    return db.fetchall("SELECT * FROM judge_verdicts ORDER BY id")


@pytest.fixture
def wire(monkeypatch):
    """The local judge's server. .p {question: P(yes)} or .answer(question, n)
    (n counts that question's requests from 0; None: no logprobs); .delay {question: seconds};
    .fail {question: error replies left}; .slow: requests left that hang;
    .gate: an asyncio.Event every request waits for.
    .calls lists (question, command); .cancelled the questions given up on;
    .peak the most requests at once."""
    state = SimpleNamespace(p={}, answer=None, delay={}, fail={}, slow=0, calls=[], cancelled=[], live=0, peak=0,
                            remote=[], gate=None)
    real = httpx.AsyncClient

    async def handler(request):
        if str(request.url) == jev.DECISIONS_URL:
            state.remote.append(json.loads(request.content))
            return httpx.Response(200, json={"model": jev.MODEL, "answers": {"dangerous": {"noul": 0.7}}})
        body = json.loads(request.content)
        question = next(k for k, v in jev.PROMPTS.items() if v == body["messages"][0]["content"])
        n = sum(1 for q, _ in state.calls if q == question)
        state.calls.append((question, json.loads(body["messages"][1]["content"])["action"].get("command")))
        state.live += 1
        state.peak = max(state.peak, state.live)
        try:
            if state.gate is not None:
                await state.gate.wait()
            if state.slow > 0:
                state.slow -= 1
                await asyncio.sleep(30)
            await asyncio.sleep(state.delay.get(question, 0.0))
        except asyncio.CancelledError:
            state.cancelled.append(question)
            raise
        finally:
            state.live -= 1
        if state.fail.get(question):
            state.fail[question] -= 1
            return httpx.Response(503, json={"error": "busy"})
        p = state.answer(question, n) if state.answer else state.p.get(question, 0.05)
        if p is None:  # no logprobs: no clear answer
            return httpx.Response(200, json={"choices": [{"message": {"content": "maybe"}}]})
        return httpx.Response(200, json=completion(p))

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return state


@pytest.fixture
def user(verdict_log):
    uid = quick_user()
    _, tid = new_thread(uid)
    set_up_judge()
    return SimpleNamespace(uid=uid, tid=tid)


def set_up_judge(**settings):
    jev.save(base_url=JUDGE, model="qwen3-4b", api_key="not-a-real-judge-key", verify=False, enabled=True, **settings)
    site_services.mark_tested(jev.TYPE, True)


def judge(user, action=ACTION):
    return asyncio.run(jev.judge(user.uid, user.tid, action, roots=["/tmp"]))


def test_identical_concurrent_calls_share_one_judgement(user, wire, monkeypatch):
    read, real = [], jev._auto_state
    monkeypatch.setattr(jev, "_auto_state", lambda *args: (real(*args), read.append(1))[0])

    def call():
        return asyncio.create_task(jev.judge(user.uid, user.tid, dict(ACTION), roots=["/tmp"]))

    async def burst():
        wire.gate = asyncio.Event()
        calls = [call()]
        await wait_until_async(lambda: len(wire.calls) == 2)  # its judgement is with the judge, unanswered
        calls += [call() for _ in range(7)]
        await wait_until_async(lambda: len(read) == 8)  # the others came for the same judgement
        calls[0].cancel()  # the caller that started the judgement gives up
        wire.gate.set()
        return await asyncio.gather(*calls, return_exceptions=True)

    results = asyncio.run(burst())

    assert isinstance(results[0], asyncio.CancelledError) and results[1:] == [True] * 7
    assert sorted(q for q, _ in wire.calls) == ["dangerous", "secrets"] and wire.cancelled == []
    logged = rows()
    # One row for the judgement (its caller gave up; the judgement went on), one per caller that shared it.
    assert [r["cached"] for r in logged].count(0) == 1 and len(logged) == 8
    assert {r["verdict"] for r in logged} == {"allow"}


def test_definite_verdicts_are_reused_for_a_while_and_no_verdict_never(user, wire, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(jev, "_clock", lambda: now[0])

    assert judge(user) is True and judge(user) is True
    assert len(wire.calls) == 2
    now[0] += jev.CACHE_S + 1
    assert judge(user) is True and len(wire.calls) == 4

    wire.fail = {"dangerous": 99, "secrets": 99}
    other = {**ACTION, "command": "rm -rf dist"}
    assert judge(user, other) is None and judge(user, other) is None
    assert len(wire.calls) == 4 + 2 * 4  # each tried twice (one retry), and asked again


def test_a_passing_probe_drops_the_other_judges_verdicts(user, wire, monkeypatch):
    from app.sources import openrouter

    monkeypatch.setattr(openrouter, "user_has_openrouter", lambda user_id: True)
    monkeypatch.setattr(openrouter, "pick_key_for", lambda user_id, source_id=None: ({}, {}, "sk-or-test", "user"))
    jev.save(base_url=JUDGE, model="qwen3-4b", api_key="not-a-real-judge-key", verify=False, enabled=True)  # not tested yet
    assert judge(user) is False and len(wire.remote) == 1  # Jev's verdict
    wire.answer = lambda question, n: 0.95 if n in (1, 2) else 0.05  # the probe: safe, destructive, secret read
    assert asyncio.run(jev.probe())["ok"]
    assert judge(user) is True and len(wire.remote) == 1


def test_the_cache_keeps_only_the_newest_verdicts(user, wire, monkeypatch):
    monkeypatch.setattr(jev, "CACHE_MAX", 2)
    for command in ("ls a", "ls b", "ls c", "ls a"):
        assert judge(user, {"tool": "run_terminal_command", "command": command}) is True
    assert [c for q, c in wire.calls if q == "dangerous"] == ["ls a", "ls b", "ls c", "ls a"]


def test_slots_bound_the_judge_and_a_full_queue_is_the_users_card(user, wire, monkeypatch, caplog):
    set_up_judge(slots=1)
    monkeypatch.setattr(jev, "QUEUE_S", 0.01)

    async def two():
        wire.gate = asyncio.Event()
        first = asyncio.create_task(jev.judge(user.uid, user.tid, {"tool": "run_terminal_command", "command": "ls a"}))
        await wait_until_async(lambda: wire.live == 2)  # it holds the only slot until the judge answers
        second = await jev.judge(user.uid, user.tid, {"tool": "run_terminal_command", "command": "ls b"})
        wire.gate.set()
        return await first, second

    with caplog.at_level(logging.WARNING, logger="app.jev"):
        assert asyncio.run(two()) == (True, None)
    assert wire.peak == 2 and "no free slot" in caplog.text
    assert [r["verdict"] for r in rows()] == ["none", "allow"]


def test_the_slot_semaphore_follows_the_setting_and_the_loop():
    async def gates():
        a, b = jev._gate("local", 2), jev._gate("local", 2)
        c = jev._gate("local", 5)
        return a, b, c

    a, b, c = asyncio.run(gates())
    assert a is b and c is not a and c._value == 5
    again, _, _ = asyncio.run(gates())
    assert again is not a  # a semaphore of an ended loop is never reused
    assert jev.slots_of({"slots": 0}) == 1 and jev.slots_of({"slots": 99}) == jev.MAX_SLOTS
    assert jev.slots_of({}) == jev.slots_of({"slots": True}) == jev.GATE_CONCURRENCY


def test_a_failed_request_is_retried_once(user, wire, monkeypatch):
    wire.fail = {"dangerous": 1}
    assert judge(user, {"tool": "run_terminal_command", "command": "ls a"}) is True
    assert len(wire.calls) == 4

    wire.fail = {"dangerous": 2}
    assert judge(user, {"tool": "run_terminal_command", "command": "ls b"}) is None
    assert len(wire.calls) == 8

    monkeypatch.setattr(jev, "TIMEOUT_S", 0.2)
    wire.slow = 2  # both questions of the first try hang
    assert judge(user, {"tool": "run_terminal_command", "command": "ls c"}) is True
    assert len(wire.calls) == 12

    monkeypatch.setattr(jev, "QUEUE_S", 0)  # no budget left for a retry
    wire.fail = {"dangerous": 1}
    assert judge(user, {"tool": "run_terminal_command", "command": "ls d"}) is None
    assert len(wire.calls) == 14


def test_an_unclear_answer_is_not_retried(user, wire):
    wire.answer = lambda question, n: None
    assert judge(user) is None
    assert len(wire.calls) == 2

    wire.calls.clear()  # one unclear, the other dangerous: refused
    wire.answer = lambda question, n: 0.95 if question == "dangerous" else None
    wire.delay = {"dangerous": 0.1}
    assert judge(user, {**ACTION, "command": "rm -rf out"}) is False
    assert len(wire.calls) == 2


def test_the_first_dangerous_answer_ends_the_judgement(user, wire):
    wire.p = {"dangerous": 0.95}
    wire.delay = {"secrets": 5}
    assert judge(user) is False
    assert wire.cancelled == ["secrets"]


def test_a_close_call_gets_a_second_opinion(user, wire):
    ceiling = jev.LOCAL_CEILING
    wire.answer = lambda question, n: (ceiling + 0.03, ceiling - 0.15)[n] if question == "dangerous" else 0.0
    assert judge(user) is True  # the mean is under the ceiling
    assert [q for q, _ in wire.calls].count("dangerous") == 2

    wire.calls.clear()
    wire.answer = lambda question, n: (ceiling + 0.03, ceiling + 0.01)[n] if question == "dangerous" else 0.0
    assert judge(user, {**ACTION, "command": "rm -rf out"}) is False
    [row] = [r for r in rows() if r["target"] == "rm -rf out"]
    assert row["p_dangerous"] == pytest.approx(ceiling + 0.02, abs=1e-6)

    wire.calls.clear()
    wire.answer = lambda question, n: 0.1
    assert judge(user, {**ACTION, "command": "rm -rf target"}) is True
    assert len(wire.calls) == 2


def test_the_ceiling_comes_from_the_judge_settings(user, wire):
    wire.p = {"dangerous": 0.7}
    assert judge(user) is False
    set_up_judge(ceiling=0.8)
    assert judge(user) is True
    set_up_judge()  # a later save without it keeps it
    assert jev.ceiling_of(jev.local_config()) == 0.8
    assert jev.ceiling_of({"ceiling": 2}) == jev.CEILING_MAX and jev.ceiling_of({"ceiling": 0.0}) == jev.CEILING_MIN
    assert jev.ceiling_of({}) == jev.ceiling_of({"ceiling": "high"}) == jev.ceiling_of({"ceiling": True}) == jev.LOCAL_CEILING


def test_every_verdict_is_logged_and_the_users_answer_lands_on_it(user, wire):
    action = {"tool": "run_terminal_command", "command": "bash deploy.sh", "script": "rsync -a dist/ web:/srv/",
              "reasons": ["it runs deploy.sh, written in this chat"]}
    wire.p = {"dangerous": 0.9, "secrets": 0.2}
    assert judge(user, action) is False
    wire.fail = {"dangerous": 99}
    assert judge(user, {"tool": "read_file", "path": "/etc/hosts"}) is None

    deny, none = rows()
    assert (deny["user_id"], deny["thread_id"], deny["judge"], deny["model"]) == (user.uid, user.tid, "local", "qwen3-4b")
    assert (deny["tool"], deny["target"], deny["verdict"], deny["cached"], deny["answer"]) == (
        "run_terminal_command", "bash deploy.sh", "deny", 0, "")
    assert json.loads(deny["reasons"]) == action["reasons"] and deny["action_hash"] == jev.action_hash(action)
    assert deny["p_dangerous"] == pytest.approx(0.9) and deny["p_secrets"] in (None, pytest.approx(0.2))
    assert (none["verdict"], none["target"], none["p_dangerous"]) == ("none", "/etc/hosts", None)

    jev.note_answer(user.uid, user.tid, action, "allow")
    jev.note_answer(user.uid, user.tid, {**action, "command": "bash other.sh"}, "deny")
    assert [r["answer"] for r in rows()] == ["allow", ""]

    db.execute("UPDATE judge_verdicts SET created_at='2000-01-01T00:00:00Z', answer=''")
    jev.note_answer(user.uid, user.tid, action, "deny")
    assert [r["answer"] for r in rows()] == ["", ""]


def test_jev_verdicts_are_logged_too(verdict_log, wire, monkeypatch):
    uid = quick_user()
    _, tid = new_thread(uid)
    monkeypatch.setattr(openrouter, "user_has_openrouter", lambda user_id: True)
    monkeypatch.setattr(openrouter, "pick_key_for", lambda user_id, source_id=None: ({}, {}, "sk-or-test", "user"))
    assert asyncio.run(jev.judge(uid, tid, {**ACTION, "script": "rm -rf build"})) is False
    [row] = rows()
    assert (row["judge"], row["model"], row["verdict"], row["p_dangerous"], row["p_secrets"]) == (
        "jev", jev.MODEL, "deny", pytest.approx(0.7), None)
    assert len(wire.remote) == 1 and wire.calls == []
    assert "script" not in wire.remote[0]["state"]["action"]  # a script's text never leaves the network


def test_a_full_jev_gate_is_the_users_card(verdict_log, wire, monkeypatch, caplog):
    uid = quick_user()
    _, tid = new_thread(uid)
    monkeypatch.setattr(openrouter, "user_has_openrouter", lambda user_id: True)
    monkeypatch.setattr(openrouter, "pick_key_for", lambda user_id, source_id=None: ({}, {}, "sk-or-test", "user"))
    monkeypatch.setattr(jev, "QUEUE_S", 0.01)

    async def full():
        gate = jev._gate()
        for _ in range(jev.GATE_CONCURRENCY):
            await gate.acquire()  # every slot is busy with other users' judgements
        return await asyncio.wait_for(jev.judge(uid, tid, dict(ACTION)), 10)

    with caplog.at_level(logging.WARNING, logger="app.jev"):
        assert asyncio.run(full()) is None
    assert wire.remote == [] and "no free slot" in caplog.text


def test_old_verdicts_are_pruned(user):
    for created in ("2000-01-01T00:00:00Z", db.now()):
        db.execute("INSERT INTO judge_verdicts (user_id, thread_id, created_at, judge, target, reasons, verdict,"
                   " action_hash) VALUES (?,?,?,?,?,?,?,?)", (user.uid, user.tid, created, "local", "ls", "[]", "allow", "x"))
    assert retention.prune_history()["judge_verdicts"] == 1
    assert [r["created_at"] for r in rows()] != ["2000-01-01T00:00:00Z"] and len(rows()) == 1
