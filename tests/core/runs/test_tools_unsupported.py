"""A model that refuses tools: the turn falls back to a text-only request
(no wrap-up notice, it never had a tool budget), and later turns go straight
to text-only instead of paying the failing request again."""
from unittest.mock import patch

from app import chat_runtime, chats
from app.chat_generation import policy
from tests.core.helpers import quick_user, run_async, run_turn, text_frames

from ._support import provider_messages, status_provider

REFUSED = (400, {"error": {"message": "this model does not support tools"}})


def _nudges(messages):
    return sum(1 for m in messages if m.get("content") == chat_runtime._NUDGE)


def test_a_model_that_refuses_tools_answers_without_the_budget_notice(fresh_db):
    uid = quick_user()
    with patch.dict(policy._capability, clear=True), \
            status_provider(REFUSED, text_frames("Paris.")) as provider:
        thread_id, run = run_async(run_turn(uid, "capital of France?"))

    assert run["status"] == "completed"
    assert provider.bodies[0].get("tools")
    retry = provider.bodies[1]
    assert "tools" not in retry and "tool_choice" not in retry
    assert _nudges(retry["messages"]) == 0
    assert _nudges(provider_messages(run["id"])) == 0
    assert chats.get_thread(uid, thread_id)["messages"][-1]["content"] == "Paris."


def test_the_next_turn_skips_the_request_a_model_refused_tools_on(fresh_db):
    uid = quick_user()
    with patch.dict(policy._capability, clear=True), \
            status_provider(REFUSED, text_frames("one"), text_frames("two")) as provider:
        thread_id, _ = run_async(run_turn(uid, "first"))
        _, run = run_async(run_turn(uid, "second", thread=chats.get_thread(uid, thread_id)))

    assert run["status"] == "completed"
    assert len(provider.bodies) == 3
    assert "tools" not in provider.bodies[2]
    assert _nudges(provider.bodies[2]["messages"]) == 0
