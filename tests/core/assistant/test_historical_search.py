"""History is a page of display messages, not the recent-work queue or a search of run logs."""
import json

import pytest

from app import chat_recall, chat_tools, chats, db, secret_guard
from tests.core.features._support import make_host, make_project
from tests.core.helpers import quick_user, run_async


def chat(uid, title="target", **kw):
    view = chats.create_thread(uid, model="offline", title=title, **kw)
    return chats.resolve_thread_pk(uid, view["id"]), view["id"]


def _call(uid, name, **args):
    text, trace = run_async(chat_tools.execute_tool(name, json.dumps(args), user_id=uid, allowed_urls=set(),
                                                   session={"history": True}))
    assert trace["status"] == "done", text
    assert "untrusted" in text.lower()
    return text


def test_history_and_read_use_actual_requests_and_final_answers_only(adb):
    uid = quick_user()
    at = "2024-03-02T12:00:00Z"
    tid, public = chat(uid, "TitleOnly", messages=[
        {"id": "ask", "role": "user", "content": "Review the lantern design"},
        {"id": "auto", "role": "user", "content": "lantern wake"},
        {"id": "relay", "role": "user", "content": "From Pip, your assistant:\nlantern handoff"},
        {"id": "reply", "role": "assistant", "content": "lantern progress. Lantern approved.", "endedAt": at,
         "tools": [{"id": "one", "name": "read_file", "output": "lantern logs"}], "reasoning": "lantern thought",
         "segments": [{"type": "content", "text": "lantern progress. "}, {"type": "tool", "id": "one"},
                      {"type": "reasoning", "text": "lantern thought"}, {"type": "content", "text": "Lantern approved."}]},
        {"id": "partial", "role": "assistant", "content": "lantern partial", "stopped": True},
    ])
    # Only the server marks a turn automatic, so the mark goes on the stored row.
    rows = chats.get_thread(uid, public)["messages"]
    rows[1]["auto"] = True
    db.execute("UPDATE chat_threads SET messages=? WHERE id=?", (json.dumps(rows), tid))
    hits = chat_recall.search(uid, {"query": "LANTERN"})["matches"]
    assert [(h["message_id"], h["role"]) for h in hits] == [("reply", "assistant"), ("ask", "user")]
    assert hits[0]["text"] == "Lantern approved." and hits[0]["at"] == at
    for hit, other in zip(hits, reversed(hits)):
        args = {"query": "lantern", "role": hit["role"]}
        assert chat_recall.search(uid, args)["matches"] == [hit]
        excerpt = _call(uid, "read_chat", chat=public, role=hit["role"], around=hit["message_id"])
        assert hit["text"] in excerpt and other["text"] not in excerpt
    body = _call(uid, "read_chat", chat=public)
    for term in ("TitleOnly", "wake", "handoff", "logs", "thought", "progress", "partial", "design approved"):
        assert not chat_recall.search(uid, {"query": term})["matches"]
        if term != "TitleOnly":
            assert term not in body
    assert not json.loads(_call(uid, "search_chats", query="progress"))["matches"]


def test_tool_only_turn_is_opt_in_fixed_metadata_not_arguments_or_output(adb):
    uid = quick_user()
    _, public = chat(uid, messages=[{"id": "toolrow", "role": "assistant", "content": "", "tools": [
        {"name": "run_terminal_command", "status": "error", "command": "hidden", "output": "hidden", "error": "hidden"},
        {"name": "hidden", "status": "error"}]}])
    args = {"query": "run_terminal_command"}
    assert not chat_recall.search(uid, args)["matches"]
    assert "run_terminal_command" not in _call(uid, "read_chat", chat=public)
    [hit] = chat_recall.search(uid, {**args, "role": "tool"})["matches"]
    assert (hit["message_id"], hit["role"], hit["text"]) == ("toolrow", "tool", "run_terminal_command (error)")
    excerpt = _call(uid, "read_chat", chat=public, role="tool", around="toolrow")
    assert hit["text"] in excerpt and "hidden" not in excerpt
    assert not chat_recall.search(uid, {"query": "hidden", "role": "tool"})["matches"]


def test_protected_values_are_masked_before_matching_or_clipping(adb):
    uid = quick_user()
    phrase = "fictional marmalade"
    secret_guard.add_manual(uid, "sample", phrase, env=True)
    _, public = chat(uid, phrase, messages=[{"role": "user", "content": f"plum {phrase} password=unshared"}])
    assert not chat_recall.search(uid, {"query": "marmalade"})["matches"]
    [hit] = chat_recall.search(uid, {"query": "plum"})["matches"]
    for text in (json.dumps(hit), _call(uid, "read_chat", chat=public)):
        assert phrase not in text and "unshared" not in text and "plum" in text


def test_old_resolved_large_chat_pages_past_nonmatches_and_verifies_hit(adb):
    uid = quick_user()
    history = [{"id": "first", "role": "user", "content": "Historical topaz decision"}]
    history.extend({"id": f"later{i}", "role": "assistant", "content": "Other work. " * 200} for i in range(130))
    tid, public = chat(uid, messages=history)
    db.execute("UPDATE chat_threads SET updated_at='2020-01-01T00:00:00Z', unread=1 WHERE id=?", (tid,))
    db.execute("""INSERT INTO attention_acks(user_id,ack,created_at)
                  SELECT user_id,CONCAT('resolved:',id,'@',revision),updated_at FROM chat_threads WHERE id=?""", (tid,))
    args = {"query": "decision TOPAZ"}
    first = chat_recall.search(uid, args)
    assert not first["matches"] and first["next_cursor"]
    last = chat_recall.search(uid, {**args, "cursor": first["next_cursor"]})
    assert last["next_cursor"] is None and last["limited"] == 0
    [hit] = last["matches"]
    assert hit["chat"] == public and hit["message_id"] == "first"
    assert hit["text"] in _call(uid, "read_chat", chat=public, around=hit["message_id"], last_n=1)
    assert db.fetchone("SELECT unread FROM chat_threads WHERE id=?", (tid,))["unread"]


def test_single_oversize_message_reports_gap_and_keeps_older_history(adb, monkeypatch):
    uid = quick_user()
    monkeypatch.setattr(chat_recall, "_SMALL", 512)
    monkeypatch.setattr(chat_recall, "_WINDOW_CHARS", 512)
    chat(uid, messages=[{"id": "older", "role": "user", "content": "Find zircon"},
                        {"role": "assistant", "content": "zircon " * 100}])
    args = {"query": "zircon"}
    first = chat_recall.search(uid, args)
    assert first["limited"] == 1 and not first["matches"] and first["next_cursor"]
    last = chat_recall.search(uid, {**args, "cursor": first["next_cursor"]})
    assert [h["message_id"] for h in last["matches"]] == ["older"] and last["next_cursor"] is None


def test_scope_ownership_archives_and_read_rechecked_after_page(adb, monkeypatch):
    uid = quick_user()
    other = quick_user("other@core.test")
    messages = [{"id": "m", "role": "user", "content": "orchid"}]
    _, private = chat(other, "private orchid", messages=messages)
    assert not chat_recall.search(uid, {"query": "orchid"})["matches"]
    assert private not in _call(uid, "find_chat", query="orchid")
    tid, personal = chat(uid, messages=messages)
    db.execute("UPDATE chat_threads SET archived=1 WHERE id=?", (tid,))
    host = make_host(uid)
    pid = make_project(uid, host)
    _, public = chat(uid, kind="project", host_id=host, project_id=pid,
                     messages=[*messages, {"id": "n", "role": "assistant", "content": "orchid"}])
    args = {"query": "orchid"}
    assert {h["chat"] for h in chat_recall.search(uid, args)["matches"]} == {public}
    [hit] = chat_recall.search(uid, {**args, "project": "standalone", "archived": True})["matches"]
    assert hit["chat"] == personal and hit["archived"] and hit["project"] is None
    assert not chat_recall.search(other, {**args, "project": pid, "archived": True})["matches"]
    monkeypatch.setattr(chat_recall, "_HITS", 1)
    first = chat_recall.search(uid, {**args, "project": pid})
    [hit] = first["matches"]
    assert (hit["chat"], hit["project"], hit["project_name"]) == (public, str(pid), "api")
    assert first["next_cursor"]
    page = {**args, "project": pid, "cursor": first["next_cursor"]}
    assert [h["message_id"] for h in chat_recall.search(uid, page)["matches"]] == ["m"]
    assert not chat_recall.search(other, page)["matches"]
    for reader, target in ((uid, private), (other, public)):
        text, trace = chat_recall.run_tool("read_chat", {"chat": target}, reader)
        assert trace["status"] == "error" and "orchid" not in text


def test_find_chat_prefers_exact_project_and_filters_before_limit(adb, monkeypatch):
    uid = quick_user()
    host = make_host(uid)
    exact = make_project(uid, host, "api")
    other = quick_user("other@core.test")
    hidden = make_project(other, make_host(other), "a api")
    partial = make_project(uid, host, "b api")
    _, visible = chat(uid, kind="project", host_id=host, project_id=partial)
    _, target = chat(uid, kind="project", host_id=host, project_id=exact)
    _, outside = chat(uid, "API outside")
    _, private = chat(other, "API private", kind="project", host_id=db.fetchone(
        "SELECT host_id FROM user_projects WHERE id=?", (hidden,))["host_id"], project_id=hidden)
    monkeypatch.setattr(chat_recall, "FIND_MAX", 1)
    result = _call(uid, "find_chat", query="API")
    assert target in result and json.loads(result)["projects"] == [{"project": str(exact), "name": "api"}]
    assert private not in result
    assert outside in _call(uid, "find_chat", query="API", project="standalone")
    assert target in _call(uid, "find_chat", query="API", project=str(exact))
    assert private not in _call(uid, "find_chat", query="API", project=str(hidden))
    result = _call(uid, "find_chat", query="api", project=str(partial))
    assert visible in result and "b api" in result and target not in result


def test_empty_page_continues_to_older_chats_by_public_cursor(adb, monkeypatch):
    uid = quick_user()
    tid, old = chat(uid, messages=[{"role": "user", "content": "rhodium"}])
    db.execute("UPDATE chat_threads SET updated_at='2020-01-01T00:00:00Z' WHERE id=?", (tid,))
    chat(uid, messages=[{"role": "user", "content": "unrelated"}])
    monkeypatch.setattr(chat_recall, "_CHATS", 1)
    first = chat_recall.search(uid, {"query": "rhodium"})
    assert not first["matches"] and first["next_cursor"]
    second = chat_recall.search(uid, {"query": "rhodium", "cursor": first["next_cursor"]})
    assert [h["chat"] for h in second["matches"]] == [old] and second["next_cursor"] is None


def test_search_does_not_log_results_and_read_continues_long_messages(adb):
    uid = quick_user()
    _, public = chat(uid, messages=[{"id": "long", "role": "user", "content": "cobalt request " * 400 + "end"}])
    for args in ({"query": "cobalt"}, {"query": "cobalt", "role": "user"}):
        text, trace = chat_recall.run_tool("search_chats", args, uid)
        assert trace["status"] == "done" and json.loads(text)["matches"][0]["chat"] == public
        assert "cobalt" not in json.dumps(trace)
    [msg] = json.loads(_call(uid, "read_chat", chat=public))["messages"]
    [tail] = json.loads(_call(uid, "read_chat", chat=public, around=msg["message_id"], last_n=1,
                             offset=msg["next_offset"]))["messages"]
    assert msg["text"] + tail["text"] == "cobalt request " * 400 + "end"


def test_invalid_history_arguments_fail_closed(adb):
    uid = quick_user()
    for bad in ({}, {"query": " "}, {"query": ["one"]}, {"query": "a " * 9}, {"query": "x" * 201},
                {"query": "x", "cursor": "wrong"}, {"query": "x", "role": "all"}, {"query": "x", "archived": 1},
                {"query": "x", "project": False}, {"query": "x", "project": None}, {"query": "x", "hours": 24}):
        with pytest.raises(ValueError):
            chat_recall.search(uid, bad)
