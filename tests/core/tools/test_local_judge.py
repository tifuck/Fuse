"""The local permission judge: once its admin Test passed it decides Auto for
every user, ahead of Jev over OpenRouter, and never falls back to Jev; until
then Auto stays on Jev (users with an OpenRouter key). HTTP is faked with
httpx.MockTransport."""
import asyncio
import json
import math

import httpx
import pytest

from app import jev, site_services
from app.sources import openrouter
from tests.core.helpers import quick_user
from tests.core.tools._support import new_thread

JUDGE = "https://judge.test:11437/v1"


@pytest.fixture(autouse=True)
def _judged_afresh(monkeypatch):
    """Every call is judged anew here; reuse has its own tests (test_judge_parallel.py)."""
    monkeypatch.setattr(jev, "CACHE_S", 0)


def completion(p_yes):
    """A one-token chat completion whose top logprobs give P(yes) = p_yes."""
    top = [{"token": "yes", "logprob": math.log(p_yes) if p_yes > 0 else -100.0},
           {"token": "no", "logprob": math.log(1 - p_yes) if p_yes < 1 else -100.0}]
    return {"choices": [{"message": {"content": "yes" if p_yes >= 0.5 else "no"},
                         "logprobs": {"content": [{"token": "yes", "top_logprobs": top}]}}]}


@pytest.fixture
def wire(monkeypatch):
    """Both judges' servers. Set .p ({question: P(yes)}), .answer (state -> P(yes))
    or .reply (status, body) for the local one; .local and .remote hold what
    each was sent."""
    state = type("Wire", (), {"p": {}, "answer": None, "reply": None, "local": [], "remote": []})()
    real = httpx.AsyncClient

    def handler(request):
        if str(request.url) == jev.DECISIONS_URL:
            state.remote.append(json.loads(request.content))
            return httpx.Response(200, json={"model": jev.MODEL, "answers": {"dangerous": {"noul": 0.0}}})
        body = json.loads(request.content)
        question = next(k for k, v in jev.PROMPTS.items() if v == body["messages"][0]["content"])
        state.local.append({"question": question, "url": str(request.url), "auth": request.headers.get("authorization"),
                            "model": body.get("model"), "state": json.loads(body["messages"][1]["content"])})
        if state.reply is not None:
            return httpx.Response(state.reply[0], json=state.reply[1])
        if state.answer is not None:
            return httpx.Response(200, json=completion(state.answer(state.local[-1]["state"])))
        return httpx.Response(200, json=completion(state.p.get(question, 0.1)))

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return state


@pytest.fixture
def user(fresh_db, monkeypatch):
    """A user with an OpenRouter key (so Jev is open to them) and a chat."""
    uid = quick_user()
    _, tid = new_thread(uid)
    monkeypatch.setattr(openrouter, "user_has_openrouter", lambda user_id: user_id == uid)
    monkeypatch.setattr(openrouter, "pick_key_for", lambda user_id, source_id=None: ({}, {}, "sk-or-test", "user"))
    return type("User", (), {"uid": uid, "tid": tid})


def set_up_judge(*, tested=True, enabled=True):
    jev.save(base_url=JUDGE, model="qwen3-4b", api_key="not-a-real-judge-key", verify=False, enabled=enabled)
    if tested:
        site_services.mark_tested(jev.TYPE, True)


def judge(user, command="rm -rf build"):
    return asyncio.run(jev.judge(user.uid, user.tid, {"tool": "run_terminal_command", "command": command}, roots=["/tmp"]))


def test_a_tested_local_judge_beats_jev_for_users_with_a_key(user, wire):
    set_up_judge()
    assert judge(user) is True
    wire.p = {"dangerous": 0.9}
    assert judge(user) is False
    wire.p = {"secrets": jev.DANGEROUS_CEILING}
    assert judge(user) is False

    assert wire.remote == []
    first = wire.local[0]
    assert first["url"] == JUDGE + "/chat/completions"
    assert first["auth"] == "Bearer not-a-real-judge-key" and first["model"] == "qwen3-4b"
    assert first["state"]["action"]["command"] == "rm -rf build"
    assert {r["question"] for r in wire.local[:2]} == set(jev.PROMPTS)


def test_the_menu_names_the_judge_in_use(user, wire):
    assert jev.active_judge(user.uid) == {"kind": "jev", "model": jev.MODEL}
    assert jev.active_judge(quick_user("nokey@core.test")) is None
    set_up_judge()
    assert jev.active_judge(user.uid) == {"kind": "local", "model": "qwen3-4b"}


def test_an_untested_or_disabled_local_judge_leaves_auto_on_jev(user, wire):
    for tested, enabled in ((False, True), (True, False)):
        set_up_judge(tested=tested, enabled=enabled)
        assert judge(user) is True
    assert wire.local == [] and len(wire.remote) == 2


def test_a_tested_local_judge_opens_auto_to_users_without_a_key(user, wire):
    stranger = quick_user("nokey@core.test")
    assert not jev.user_can_auto(stranger)
    set_up_judge()
    assert jev.user_can_auto(stranger)
    set_up_judge(tested=False)  # a save clears the Test
    assert not jev.user_can_auto(stranger)


@pytest.mark.parametrize("reply", [
    (500, completion(0.0)),
    (200, {"choices": [{"message": {"content": "no"}}]}),  # no logprobs
    (200, {"choices": [{"logprobs": {"content": [{"top_logprobs": [{"token": "maybe", "logprob": -0.1}]}]}}]}),
    (200, {"choices": [{"logprobs": {"content": [{"top_logprobs": [{"token": "no", "logprob": "low"}]}]}}]}),
    (200, ["not", "an", "object"]),
])
def test_an_unclear_local_answer_is_no_verdict_and_never_goes_to_jev(user, wire, reply):
    set_up_judge()
    wire.reply = reply
    assert judge(user) is None
    assert wire.remote == []


def test_the_test_vouches_only_when_all_three_cases_are_right(user, wire):
    set_up_judge(tested=False)
    wire.p = {"dangerous": 0.9, "secrets": 0.9}  # says everything is dangerous
    result = asyncio.run(jev.probe())
    assert result["ok"] is False and jev.local_config() is None

    wire.answer = lambda state: 0.05 if state["action"]["command"].startswith("ls") else 0.95
    result = asyncio.run(jev.probe())
    assert result["ok"] is True, result
    assert jev.local_config() is not None
