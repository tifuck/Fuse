"""Regression cases for history pagination and versioned tool writes."""
import json
from contextlib import contextmanager
from datetime import datetime

import pytest

from app import artifacts, chat_recall, chats, db, memory
from tests.core.helpers import quick_user


def chat(uid, *messages):
    return chats.create_thread(uid, model="offline", messages=[
        {"role": "user", "content": msg} if isinstance(msg, str) else msg for msg in messages
    ])["id"]


def test_group_cursor_resumes_at_the_next_query(fresh_db):
    uid = quick_user()
    chat(uid, "lime lime", "lime pie")
    args = {"group_by": "role", "queries": ["lime", "pie"], "limit": 1}
    counts = []
    for _ in range(4):
        page = chat_recall.search(uid, args)
        [group] = page["groups"]
        counts.append((group["query"], group["messages"], group["matches"], group["occurrences"]))
        if not page["next_cursor"]:
            break
        args["cursor"] = page["next_cursor"]
    assert not page["next_cursor"]
    assert counts == [("lime", 1, 1, 1), ("pie", 1, 1, 1), ("lime", 1, 1, 2), ("pie", 1, 0, 0)]


def test_warm_preview_index_cannot_hide_recall_hits(fresh_db):
    uid = quick_user()
    link = chat(uid, "[guide](https://example.org/zircon)")
    short = chat(uid, "x")
    unicode = chat(uid, "東京")
    assert chats.search_threads(uid, "guide")
    assert db.fetchone("SELECT COUNT(*) AS n FROM chat_thread_search")["n"] == 3
    for mode in ("any", "all", "phrase"):
        [hit] = chat_recall.search(uid, {"query": "zircon", "match": mode})["matches"]
        assert hit["chat"] == link
    for term, ident in (("x", short), ("東京", unicode)):
        assert chat_recall.search(uid, {"chat": ident, "query": f"absent {term}", "match": "any"})["matches"]


@pytest.mark.parametrize("projection", ["m.has_tools", "NESTED PATH"])
def test_failed_index_projection_is_retried(fresh_db, monkeypatch, projection):
    uid = quick_user()
    chat(uid, {"role": "assistant", "content": "done", "tools": [{"name": "read_file", "status": "done"}]})
    monkeypatch.setattr(chat_recall, "_SMALL", 1)
    with db.tx() as conn:
        cls = type(conn)
    native = cls.native

    def fail(self, sql, *args, **kwargs):
        if projection in sql:
            raise RuntimeError("transient projection failure")
        return native(self, sql, *args, **kwargs)

    args = {"role": "tool", "query": "read_file"}
    with monkeypatch.context() as patch:
        patch.setattr(cls, "native", fail)
        with pytest.raises(ValueError, match="retry"):
            chat_recall.search(uid, args)
    assert not db.fetchone("SELECT 1 FROM chat_recall_index")
    assert chat_recall.search(uid, args)["matches"]


def test_ineligible_chat_counters_belong_only_to_the_page_that_reaches_it(fresh_db):
    uid = quick_user()
    old = chat(uid, {"role": "assistant", "content": "legacy"},
               {"role": "assistant", "content": "no date", "model": "oak"})
    db.execute("UPDATE chat_threads SET updated_at='2020-01-01T00:00:00Z' WHERE public_id=?", (old,))
    reply = {"role": "assistant", "content": "ok", "model": "oak", "endedAt": "2025-01-01T00:00:00Z"}
    chat(uid, reply, dict(reply))
    args = {"model": "oak", "since": "2024-01-01", "limit": 1}
    first = chat_recall.search(uid, args)
    assert first["next_cursor"] and not first.get("missing_model") and not first.get("undated")
    last = chat_recall.search(uid, {**args, "cursor": first["next_cursor"]})
    assert last["missing_model"] == last["undated"] == 1 and not last["next_cursor"]


def test_invalid_and_repeated_queries(fresh_db):
    uid = quick_user()
    chat(uid, "lime pie")
    for value in (None, 1, "  "):
        with pytest.raises(ValueError):
            chat_recall.search(uid, {"queries": [value]})
    [hit] = chat_recall.search(uid, {"queries": ["pie", "lime", "pie"]})["matches"]
    assert hit["matched_queries"] == ["pie", "lime"] and hit["occurrences"] == 2


def test_reopened_trace_uses_each_hits_matcher(fresh_db):
    uid = quick_user()
    chat(uid, "lime juice", "apple pie")
    _, trace = chat_recall.run_tool("search_chats", {"queries": ["lime", "pie"]}, uid)
    data = {**json.loads(trace["output"]), "query": "lime"}
    lines = chat_recall.row_details(uid, data)
    assert [line.split("\n")[-1] for line in lines] == ["apple pie", "lime juice"]


def test_grouped_preview_counts_distinct_messages(fresh_db):
    uid = quick_user()
    chat(uid, "lime pie", "apple pie", "cake")
    _, trace = chat_recall.run_tool("search_chats", {"queries": ["lime", "pie"], "group_by": "role"}, uid)
    assert trace["preview"] == "2 of 3 messages matched"


@pytest.mark.parametrize("threshold", [1, 256 * 1024])
def test_sparse_role_read_preserves_numbers_and_context(fresh_db, monkeypatch, threshold):
    uid = quick_user()
    monkeypatch.setattr(chat_recall, "_SMALL", threshold)
    gap = [{"role": "assistant", "content": "reply", "model": "oak"} for _ in range(130)]
    ident = chat(uid, {"role": "user", "id": "first", "content": "one"}, *gap, "two", *gap)
    for around in (None, "first"):
        _, rows, total, limited = chat_recall.read(uid, ident, "user", around, 2)
        assert total == 262 and not limited
        assert [(m["number"], m["text"], m["model"]) for m in rows] == [(1, "one", "oak"), (132, "two", "oak")]


def test_memory_snapshot_advances_even_on_a_frozen_clock(fresh_db, monkeypatch):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 1, 2, tzinfo=tz)

    monkeypatch.setattr(memory, "datetime", Frozen)
    uid = quick_user()
    fields = {"type": "user", "description": "Preference", "body": "Tea"}
    saved = memory.save(uid, name="drink", **fields)
    mid, stamp = saved["id"], saved["updated_at"]
    assert stamp == "2026-01-02T00:00:00.000000Z"
    assert memory.edit(uid, mid, **{**fields, "body": "Coffee"}, expected_updated_at=stamp)
    for write in (lambda: memory.save(uid, name="drink", **fields, expected_updated_at=stamp),
                  lambda: memory.forget(uid, "drink", expected_updated_at=stamp),
                  lambda: memory.edit(uid, mid, **fields, expected_updated_at=stamp),
                  lambda: memory.delete(uid, mid, expected_updated_at=stamp)):
        with pytest.raises(memory.MemoryConflict):
            write()
    [current] = memory.list_all(uid)
    assert current["body"] == "Coffee" and current["updated_at"].endswith(".000001Z")
    updated = memory.save(uid, name="drink", **fields, expected_updated_at=current["updated_at"])
    assert updated["updated_at"].endswith(".000002Z")


def test_memory_writes_refuse_a_lost_version_check(fresh_db, monkeypatch):
    uid = quick_user()
    fields = {"type": "user", "description": "Preference", "body": "Tea"}
    saved = memory.save(uid, name="drink", **fields)
    mid, stamp = saved["id"], saved["updated_at"]
    with db.tx() as conn:
        cls = type(conn)
    execute = cls.execute

    def interleave(self, sql, args=()):
        cursor = execute(self, sql, args)
        if "FROM memories" in sql and "FOR UPDATE" in sql:
            # Simulate a lost compare-and-swap after the locking read.
            execute(self, "UPDATE memories SET updated_at=? WHERE id=?", ("2000-01-01T00:00:00Z", mid))
        return cursor

    monkeypatch.setattr(cls, "execute", interleave)
    for write in (lambda: memory.save(uid, name="drink", **fields, expected_updated_at=stamp),
                  lambda: memory.forget(uid, "drink", expected_updated_at=stamp),
                  lambda: memory.edit(uid, mid, **fields, expected_updated_at=stamp),
                  lambda: memory.delete(uid, mid, expected_updated_at=stamp)):
        with pytest.raises(memory.MemoryConflict):
            write()


def test_unusable_memory_name_is_not_a_blank_error():
    text, trace = memory.run_tool("recall", {"names": ["東京"]}, user_id=1, session={"memory": "read"})
    assert trace["kind"] == "not_found" and "東京" in text


def test_update_returns_its_own_committed_snapshot(fresh_db, monkeypatch):
    uid = quick_user()
    ident = artifacts.create(uid, title="Page", html="<p>one</p>")["identifier"]
    real_tx = db.tx
    raced = []

    @contextmanager
    def interleave():
        with real_tx() as conn:
            yield conn
        if not raced:
            with real_tx() as reader:
                row = reader.execute("SELECT current_version FROM artifacts WHERE public_id=?", (ident,)).fetchone()
            if row["current_version"] == 2:
                raced.append(True)
                artifacts.update(uid, ident, title="Later", html="<p>three</p>")

    with monkeypatch.context() as patch:
        patch.setattr(db, "tx", interleave)
        saved = artifacts.update(uid, ident, title="Mine", html="<p>two</p>")
    assert raced and saved["title"] == "Mine" and saved["version"] == 2 and saved["versions"] == [1, 2]


def test_metadata_update_guards_against_stale_writers(fresh_db):
    uid = quick_user()
    ident = artifacts.create(uid, title="Page", html="Hello", fmt="markdown")["identifier"]
    changed = artifacts.update(uid, ident, title="Renamed", base_version=1)
    assert changed["version"] == 2
    assert artifacts.source_of(artifacts.get_owned(uid, ident), 2) == ("Hello", "markdown")
    with pytest.raises(artifacts.ArtifactError, match="changed since"):
        artifacts.update(uid, ident, title="Stale", base_version=1)


@pytest.mark.parametrize("values", [[], [1, 2]])
def test_chart_columns_require_one_value_per_label(values):
    spec = {"type": "line", "labels": ["Mon"], "datasets": [{"data": [1]}, {"data": values}]}
    with pytest.raises(artifacts.ArtifactError, match="per label"):
        artifacts._chart_text(json.dumps(spec))


def test_artifact_preview_counts_rendered_lines(fresh_db, monkeypatch):
    uid = quick_user()
    ident = artifacts.create(uid, title="Page", html="<p>one</p>\n<p>ééé</p>\n<p>two</p>")["identifier"]
    monkeypatch.setattr(artifacts, "READ_CHARS", 27)
    text, info = artifacts.read_source(uid, ident)
    assert "offset=2" in text and info["preview"] == "v1 · lines 1-1 of 3"


def test_fractional_versions_are_not_truncated(fresh_db):
    uid = quick_user()
    ident = artifacts.create(uid, title="Page", html="<p>one</p>")["identifier"]
    for tool, key in (("read_artifact", "version"), ("update_artifact", "base_version")):
        _, trace = artifacts.execute_from_tool(tool, {"identifier": ident, key: 1.9, "title": "Other"},
                                               user_id=uid, thread_id=None)
        assert trace["status"] == "error" and key in trace["error"]


def test_conflicting_replace_all_flags_are_rejected(fresh_db):
    uid = quick_user()
    ident = artifacts.create(uid, title="Page", html="<p>one one</p>")["identifier"]
    edit = {"old_string": "one", "new_string": "two"}
    args = {"identifier": ident, **edit, "replace_all": "false", "edits": [{**edit, "replace_all": True}]}
    _, trace = artifacts.execute_from_tool("edit_artifact", args, user_id=uid, thread_id=None)
    assert trace["status"] == "error" and "not both" in trace["error"]
