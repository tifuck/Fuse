"""The QA harness's own bookkeeping, against a fake dev instance: what an eval
puts back and how long it waits, and which chat a seeded skill draft belongs to."""
import json

import httpx

from app import db
from scripts.qa import dev_qa_account, evals
from tests.core.helpers import quick_user


def _dev(handler):
    dev = evals.Dev.__new__(evals.Dev)
    dev.http = httpx.Client(base_url="https://dev.invalid", transport=httpx.MockTransport(handler), timeout=30)
    return dev


def test_an_eval_restores_only_what_it_changed_and_waits_for_compaction():
    seen = []

    def handler(request):
        path = request.url.path
        seen.append((request.method, path, json.loads(request.content or b"null"), request.extensions["timeout"]["read"]))
        if path == "/assistant/state":
            return httpx.Response(200, json={"profile": {"settings": {"level": "read"}}, "thread": {"id": "t1"}})
        if path == "/settings/secrets":
            return httpx.Response(200, json={"items": [{"id": 5, "label": "EVAL_API_KEY"}]})
        if path == "/chat/runs/r1":
            return httpx.Response(200, json={"status": "completed", "message": {"content": "hello"}})
        return httpx.Response(200, json={"id": "t1", "revision": 1, "run": {"id": "r1"}})

    task = {"secret": "not-a-real-key", "turns": ["hi", "/compact"]}
    assert evals.run_task(_dev(handler), "x", task, "m") == (True, "ok")
    assert not [call for call in seen if call[1] == "/assistant/profile"]
    assert ("DELETE", "/settings/secrets/5") in [call[:2] for call in seen]
    waits = {path: wait for _, path, _, wait in seen}
    assert waits["/chat/threads/t1/compact"] == evals.TURN_TIMEOUT_S > waits["/chat/threads/t1/turns"]

    seen.clear()
    assert evals.run_task(_dev(handler), "x", {**task, "assistant": {"level": "see"}}, "m") == (True, "ok")
    assert [body for _, path, body, _ in seen if path == "/assistant/profile"] == [
        {"settings": {"level": "see"}}, {"settings": {"level": "read"}}]


def test_a_seeded_skill_draft_belongs_to_the_planning_chat(fresh_db, monkeypatch):
    monkeypatch.setattr(dev_qa_account, "THREADS", [
        (title, build) for title, build in dev_qa_account.THREADS
        if build in (dev_qa_account.question_thread, dev_qa_account.planning_thread)][::-1])
    uid = quick_user()
    titles = dev_qa_account._seed(uid)
    assert len(titles) == 2
    planning = next(title for title, build in dev_qa_account.THREADS if build is dev_qa_account.planning_thread)
    row = db.fetchone("SELECT t.title FROM skill_proposals p JOIN chat_threads t ON t.id=p.thread_id WHERE p.user_id=?", (uid,))
    assert row["title"] == planning
