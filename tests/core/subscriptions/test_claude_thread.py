"""Claude message threads stay bounded: threads past Anthropic's idle window
and the oldest past the cap are forgotten, and a reply is kept as a digest."""
from types import SimpleNamespace

from app.sources import claude_thread

TURN1 = {"messages": [{"role": "user", "content": "hi"}]}
TURN2 = {"messages": TURN1["messages"] + [{"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                                        {"role": "user", "content": "more"}]}


def _record(session_id):
    claude_thread.record(session_id, 1, TURN1, "create", {"id": f"msg_{session_id}", "text": "ok"})


def _mode(session_id):
    return claude_thread.plan(session_id, 1, TURN2)[1]


def test_the_oldest_thread_goes_past_the_cap(monkeypatch):
    monkeypatch.setattr(claude_thread, "MAX_THREADS", 2)
    for sid in ("a", "b", "c"):
        _record(sid)
    assert [_mode(sid) for sid in ("a", "b", "c")] == ["create", "continue", "continue"]


def test_idle_threads_are_dropped_and_a_reply_is_held_as_a_digest(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(claude_thread, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    _record("old")
    clock[0] += claude_thread.IDLE_S + 1
    _record("new")
    assert list(claude_thread._threads) == ["new"]
    assert "ok" not in claude_thread._threads["new"].reply
    assert _mode("new") == "continue"
