"""Transcript images: stored once per thread as a reference, back inline only
for their owner, copied on fork, and gone with the thread."""
import asyncio
import json

import pytest

from app import api, chat_images, chat_store, chats, db

from tests.core.helpers import make_user, wait_until_async

from ._support import image_attachment, image_url, pk


def _drop_image_cache():
    chat_images._cache.clear()
    chat_images._cache_bytes = 0


@pytest.fixture(autouse=True)
def _cold_image_cache():
    # Exercise the cold path first; rehydration caches per (user, sha).
    _drop_image_cache()
    yield
    _drop_image_cache()


def _image_rows(thread_pk):
    return db.fetchall("SELECT sha FROM chat_images WHERE thread_id=?", (thread_pk,))


def _turn_with_image(uid, thread, seed=1):
    return chat_store.start_turn(uid, thread["id"], "what is this?", chats.get_thread(uid, thread["id"])["revision"], None,
                                 attachments=[image_attachment(seed)])["run"]


def _stored_request(run_id):
    return json.loads(db.fetchone("SELECT request FROM chat_runs WHERE id=?", (run_id,))["request"])


def test_an_image_is_stored_once_and_the_request_carries_a_reference(fresh_db):
    uid = make_user()
    thread = chats.create_thread(uid, model="offline")
    run = _turn_with_image(uid, thread)
    chat_store.finish_run(run["id"], {"content": "a cat"}, "completed")
    second = _turn_with_image(uid, thread)  # history replays the same picture

    assert len(_image_rows(pk(uid, thread["id"]))) == 1
    stored = json.dumps(_stored_request(second["id"])["messages"])
    assert image_url(1) not in stored
    assert stored.count(chat_images.PREFIX) == 2
    # On its way to a provider the reference becomes the original bytes again.
    back = chat_images.rehydrate(uid, _stored_request(second["id"])["messages"])
    urls = [p["image_url"]["url"] for m in back if isinstance(m.get("content"), list)
            for p in m["content"] if p.get("type") == "image_url"]
    assert urls == [image_url(1), image_url(1)]


def test_references_resolve_only_for_the_owner(fresh_db):
    owner, other = make_user("owner@core.test"), make_user("other@core.test")
    thread = chats.create_thread(owner, model="offline")
    run = _turn_with_image(owner, thread)
    messages = _stored_request(run["id"])["messages"]

    leaked = json.dumps(chat_images.rehydrate(other, messages))
    assert image_url(1) not in leaked and chat_images.MISSING in leaked
    ref = next(p["image_url"]["url"] for m in messages if isinstance(m.get("content"), list)
               for p in m["content"] if p.get("type") == "image_url")
    assert chat_images.resolve(other, ref) is None
    assert chat_images.resolve(owner, ref) == image_url(1)


def test_a_fork_keeps_its_images_after_the_source_is_deleted(fresh_db_fk):
    uid = make_user()
    thread = chats.create_thread(uid, model="offline")
    run = _turn_with_image(uid, thread)
    chat_store.finish_run(run["id"], {"content": "a cat"}, "completed")
    source = chats.get_thread(uid, thread["id"])
    source_pk = pk(uid, source["id"])
    fork = chats.fork_thread(uid, source["id"])
    [row] = _image_rows(source_pk)
    ref = chat_images.PREFIX + row["sha"]
    assert chat_images.resolve(uid, ref) == image_url(1)

    assert chats.delete_thread(uid, source["id"]) is True
    assert chat_images.resolve(uid, ref) == image_url(1)
    _drop_image_cache()

    # The source's rows went with it, so every lookup below reads the fork's copy.
    assert _image_rows(source_pk) == []
    assert len(_image_rows(pk(uid, fork["id"]))) == 1
    # The fork's retained provider history replays the picture, not a gap.
    retained = json.loads(db.fetchone("SELECT retained_history FROM chat_threads WHERE id=?",
                                      (pk(uid, fork["id"]),))["retained_history"])
    assert chat_images.PREFIX in json.dumps(retained["messages"])
    back = json.dumps(chat_images.rehydrate(uid, retained["messages"]))
    assert image_url(1) in back and chat_images.MISSING not in back


def test_deleting_the_thread_deletes_its_images(fresh_db_fk):
    uid = make_user()
    thread = chats.create_thread(uid, model="offline")
    run = _turn_with_image(uid, thread)
    thread_pk = pk(uid, thread["id"])
    ref = next(p["image_url"]["url"] for m in _stored_request(run["id"])["messages"] if isinstance(m.get("content"), list)
               for p in m["content"] if p.get("type") == "image_url")
    chat_store.finish_run(run["id"], {"content": "a cat"}, "completed")
    assert len(_image_rows(thread_pk)) == 1 and chat_images.resolve(uid, ref) == image_url(1)

    messages = [{"content": [{"type": "input_image", "image_url": ref}]}]
    plan = chat_images.plan_rehydrate(uid, messages)
    assert chats.delete_thread(uid, thread["id"]) is True
    assert chat_images.attachment_image(uid, ref[len(chat_images.PREFIX):]) is None
    assert chat_images.MISSING in json.dumps(chat_images.rehydrate(uid, messages, plan))
    _drop_image_cache()

    assert _image_rows(thread_pk) == []
    assert db.fetchone("SELECT COUNT(*) AS n FROM chat_images WHERE user_id=?", (uid,))["n"] == 0
    assert chat_images.resolve(uid, ref) is None


def test_only_admitted_images_are_fetched_and_repeats_cost_each_time(fresh_db, monkeypatch):
    uid = make_user()
    tid = pk(uid, chats.create_thread(uid, model="offline")["id"])
    urls = [image_url(i) for i in (1, 2, 3, 3)]
    parts = [{"type": "input_image", "image_url": url} for url in urls]
    with db.tx() as conn:
        messages = chat_images.store(conn, tid, uid, [{"role": "user", "content": parts}])
    limit = sum(map(len, urls[-2:]))
    monkeypatch.setattr(chat_images, "REHYDRATE_CHARS", limit)
    fetched = []
    fetch = db.fetchall

    def record(sql, args):
        rows = fetch(sql, args)
        fetched.extend(row["url"] for row in rows if "url" in row)
        return rows

    monkeypatch.setattr(db, "fetchall", record)
    plan = chat_images.plan_rehydrate(uid, messages)
    assert plan.chars == limit and not fetched
    [restored] = chat_images.rehydrate(uid, messages, plan)
    assert fetched == [urls[-1]]
    assert restored["content"] == [{"type": "text", "text": chat_images.MISSING}] * 2 + parts[-2:]


def test_waiting_for_global_budget_does_not_load_images(fresh_db, monkeypatch):
    from contextlib import AsyncExitStack

    uid = make_user()
    run = _turn_with_image(uid, chats.create_thread(uid, model="offline"))
    messages = _stored_request(run["id"])["messages"]
    plan = chat_images.plan_rehydrate(uid, messages)
    assert plan.chars > 0
    budget = api._CharBudget(plan.chars)
    monkeypatch.setattr(api, "_rehydrated", budget)
    observed = []

    def fetch(*args):
        observed.append(budget.used)
        raise RuntimeError("stop before provider dispatch")

    monkeypatch.setattr(chat_images, "rehydrate", fetch)

    async def send():
        async with AsyncExitStack() as held:
            await api._invoke_chat(None, {"id": uid}, {"messages": messages}, held=held)

    async def exercise():
        async with budget.hold(1):
            waiting = asyncio.create_task(send())
            await wait_until_async(lambda: budget._queue or waiting.done())
            assert not observed and not waiting.done()
        with pytest.raises(RuntimeError, match="stop before provider dispatch"):
            await waiting
        assert observed == [plan.chars] and not budget.used

    asyncio.run(exercise())


def test_requests_hold_their_rehydrated_image_data_within_one_budget_in_turn():
    budget = api._CharBudget(10)
    held = []

    async def request(name, chars, done):
        async with budget.hold(chars):
            held.append(name)
            await done.wait()

    async def body():
        done = {name: asyncio.Event() for name in "abcd"}
        tasks = {"a": asyncio.create_task(request("a", 6, done["a"]))}
        await wait_until_async(lambda: held == ["a"])
        # b is over the whole budget: it waits to run alone; c and d would fit, but wait their turn.
        for name, chars in (("b", 50), ("c", 1), ("d", 2)):
            tasks[name] = asyncio.create_task(request(name, chars, done[name]))
        await asyncio.sleep(0.01)
        assert held == ["a"] and budget.used == 6
        tasks["d"].cancel()  # gave up while waiting: takes nothing
        done["a"].set()
        await wait_until_async(lambda: held == ["a", "b"])
        assert budget.used == 10
        done["b"].set()
        await wait_until_async(lambda: held == ["a", "b", "c"])
        done["c"].set()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        return budget.used, len(budget._queue)

    assert asyncio.run(body()) == (0, 0)
    assert api._rehydrated.limit == api._REHYDRATED_CHARS
