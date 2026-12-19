"""Asynchronous assistant state: folds and superseded brief writes."""
import asyncio

import pytest

from app import assistant, assistant_brain, assistant_memory, chat_store, context_compact, db, notices
from tests.core.helpers import quick_user, run_async

from ._brain import quiet_board, set_settings  # noqa: F401
from .test_memory import _exchanges, _seed, _thread


def test_fold_budget_includes_formatted_lines_and_keeps_complete_exchanges(adb, monkeypatch):
    uid = quick_user()
    tid = _thread(uid)
    monkeypatch.setattr(assistant_memory, "TAIL_ROWS_HIGH", 6)
    monkeypatch.setattr(assistant_memory, "TAIL_ROWS_LOW", 4)
    monkeypatch.setattr(assistant_memory, "TAIL_MIN_USERS", 2)
    monkeypatch.setattr(context_compact, "FOLD_INPUT_CHARS", 100)
    messages = _seed(uid, tid, _exchanges(4))
    batches = []

    async def write(system, text):
        batches.append(text.split("<conversation>\n")[1].split("\n</conversation>")[0])
        return "- A note."

    assert run_async(assistant_memory.fold(uid, tid, write=write)) == 2
    for i, batch in enumerate(batches):
        assert len(batch) <= 100
        assert batch.startswith("[") and f"] user: question {i}\n" in batch
        assert batch.endswith(f"] assistant: answer {i}")
    saved = db.fetchone("SELECT through_id FROM assistant_memory WHERE thread_id=?", (tid,))
    assert saved["through_id"] == messages[3]["id"]


@pytest.mark.parametrize("change", ["empty", "disabled", "cached"])
def test_a_superseded_brief_cannot_publish_or_replace_the_cache(adb, monkeypatch, change):
    uid = quick_user()
    assistant.profile(uid)
    cursor = chat_store.cursor(uid)

    async def body():
        started, release = asyncio.Event(), asyncio.Event()

        async def write(user_id, source, known):
            started.set()
            await release.wait()
            return "Outdated brief"

        monkeypatch.setattr(assistant_brain, "_write_brief", write)
        if change == "cached":
            await assistant_brain.brief(uid)
        notices.post(uid, "first", title="Waiting")
        assert (await assistant_brain.brief(uid))["pending"]
        await started.wait()
        if change == "disabled":
            set_settings(uid, features={"brief": False})
        else:
            notices.dismiss_key(uid, "first")
            assert not (await assistant_brain.brief(uid))["pending"]
        release.set()
        await assistant_brain._brief_tasks[uid]
        return await assistant_brain.brief(uid)

    result = run_async(body())
    assert result["text"] == (None if change == "disabled" else "Nothing needs you right now.")
    assert not [e for e in chat_store.events_after(uid, cursor) if e["type"] == "assistant.brief"]
