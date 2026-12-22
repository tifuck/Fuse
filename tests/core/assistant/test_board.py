"""board(): every signal that needs the user, in the documented order (asks,
failures, unread, the rest; newest first within each), the work in motion,
and nothing that is over or belongs to the assistant's own thread."""
from uuid import uuid4

from app import assistant, chat_questions, chat_store, chats, db, notices
from tests.core.features._support import make_host, make_project
from tests.core.helpers import quick_user

FUTURE = "2999-01-01T00:00:00Z"


def _thread(uid, title, **kw):
    view = chats.create_thread(uid, model="offline", title=title, **kw)
    return chats.resolve_thread_pk(uid, view["id"]), view["id"]


def _run(uid, tid, status, at, parent=None):
    rid = uuid4().hex
    db.execute(
        """INSERT INTO chat_runs (id, thread_id, user_id, status, request, message_id, message, created_at, updated_at,
           parent_run_id, root_run_id) VALUES (?,?,?,?,'{}',?,'{}',?,?,?,?)""",
        (rid, tid, uid, status, uuid4().hex, at, at, parent, parent or rid))
    return rid


def _ask(uid, tid, at, expires=FUTURE, status="pending"):
    ident = uuid4().hex
    db.execute(
        """INSERT INTO chat_permission_asks (id, user_id, thread_id, run_id, status, kind, tool, command, created_at,
           expires_at) VALUES (?,?,?,'r',?,'command','run_command','make deploy',?,?)""",
        (ident, uid, tid, status, at, expires))
    return ident


def _schedule(uid, name, status, at, enabled=1):
    public = uuid4().hex[:12]
    db.execute(
        """INSERT INTO chat_schedules (public_id, user_id, name, enabled, target, prompt, model, timezone, recur_kind,
           last_status, last_error, last_fire_at, created_at, updated_at)
           VALUES (?,?,?,?,'chat','p','offline','UTC','daily',?,'boom',?,?,?)""",
        (public, uid, name, enabled, status, at, at, at))
    return public


def _held(uid, tid, at):
    db.execute("INSERT INTO chat_queue (thread_id, id, user_id, body, held, updated_at) VALUES (?,?,?,'{}',1,?)",
               (tid, uuid4().hex, uid, at))


def test_each_signal_appears_in_board_order(adb):
    uid = quick_user()
    host = make_host(uid)
    project = make_project(uid, host)
    asked, asked_public = _thread(uid, "asks", kind="project", host_id=host, project_id=project)
    failed, _ = _thread(uid, "broke")
    unread, _ = _thread(uid, "done")
    held, _ = _thread(uid, "held")
    ask_id = _ask(uid, asked, "2026-11-01T00:00:00Z")
    run_id = _run(uid, failed, "failed", "2026-11-02T00:00:00Z")
    schedule = _schedule(uid, "nightly", "failed", "2026-11-01T00:00:00Z")
    db.execute("UPDATE chat_threads SET unread=1 WHERE id=?", (unread,))
    _held(uid, held, "2026-11-03T00:00:00Z")
    _held(uid, held, "2026-11-03T00:00:01Z")
    notice = notices.post(uid, "usage-limit", title="Limit reached", body="Try later")

    needs = assistant.board(uid)["needs"]

    assert [(i["kind"], i["title"]) for i in needs] == [
        ("ask", "asks"), ("failed", "broke"), ("schedule", "nightly"), ("unread", "done"),
        ("notice", "Limit reached"), ("held", "held")]
    ask = needs[0]
    assert ask == {"kind": "ask", "thread_id": asked, "public_id": asked_public,
                   "project": {"id": project, "name": "api"}, "title": "asks", "detail": "make deploy",
                   "at": "2026-11-01T00:00:00Z", "actions": ["allow", "deny", "open"], "ref": ask_id,
                   "ack": f"ask:{ask_id}"}
    assert needs[1]["ref"] == run_id and needs[1]["actions"] == ["dismiss", "open"] and needs[1]["detail"] == "Failed"
    assert needs[2]["ref"] == schedule and needs[2]["detail"] == "boom" and needs[2]["actions"] == ["dismiss"]
    assert needs[4]["ref"] == notice["id"] and needs[4]["thread_id"] is None and needs[4]["actions"] == ["dismiss"]
    assert needs[5]["detail"] == "2 queued messages on hold"


def test_signals_that_are_over_stay_off_the_board(adb):
    uid = quick_user()
    tid, _ = _thread(uid, "chat")
    _ask(uid, tid, "2026-11-01T00:00:00Z", expires="2000-01-01T00:00:00Z")
    _ask(uid, tid, "2026-11-01T00:00:00Z", status="allowed")
    _run(uid, tid, "failed", "2026-11-01T00:00:00Z")
    _run(uid, tid, "completed", "2026-11-02T00:00:00Z")  # a later turn replaced the failure
    _schedule(uid, "off", "failed", "2026-11-01T00:00:00Z", enabled=0)
    _schedule(uid, "fine", "ok", "2026-11-01T00:00:00Z")
    notices.post(uid, "gone", title="Old")
    notices.dismiss_key(uid, "gone")
    archived, _ = _thread(uid, "archived")
    db.execute("UPDATE chat_threads SET unread=1, archived=1 WHERE id=?", (archived,))
    own = assistant.ensure_thread(uid)
    db.execute("UPDATE chat_threads SET unread=1 WHERE id=?", (own,))
    _ask(uid, own, "2026-11-01T00:00:00Z")
    _run(uid, own, "running", "2026-11-01T00:00:00Z")

    assert assistant.board(uid) == {"needs": [], "moving": []}


def test_a_turn_started_in_the_same_second_replaces_a_failure(adb, monkeypatch):
    uid = quick_user()
    monkeypatch.setattr(db, "now", lambda: "2026-11-02T00:00:00Z")

    def turns(*statuses):
        tid, _ = _thread(uid, "-".join(statuses))
        ids = []
        for status in statuses:
            run = chat_store.start_turn(uid, tid, "go", chats.get_thread(uid, tid)["revision"], None)["run"]
            if status != "queued":
                chat_store.finish_run(run["id"], {"content": "", "error": "boom" if status == "failed" else ""}, status)
            ids.append(run["id"])
        return ids

    stale = [turns("failed", "completed")[0], turns("failed", "queued")[0]]
    failed = turns("completed", "failed")[1]
    again = turns("failed", "failed")
    stale.append(again[0])

    def refs():
        return {i["ref"] for i in assistant.board(uid)["needs"] if i["kind"] == "failed"}

    assert refs() == {failed, again[1]}
    for rid in stale:  # a late dismissal of a replaced failure leaves the newer turn alone
        assistant.acknowledge(uid, f"failed:{rid}")
    assert refs() == {failed, again[1]}
    assert not db.fetchone("SELECT 1 FROM attention_acks WHERE user_id=? AND ack LIKE 'resolved:%'", (uid,))


def test_moving_lists_runs_subagents_and_background_commands(adb):
    uid = quick_user()
    busy, _ = _thread(uid, "busy")
    children, _ = _thread(uid, "children")
    root = _run(uid, busy, "running", "2026-11-05T00:00:00Z")
    _run(uid, busy, "running", "2026-11-05T00:00:01Z", parent=root)
    _run(uid, busy, "queued", "2026-11-05T00:00:02Z", parent=root)
    finished = _run(uid, children, "completed", "2026-11-04T00:00:00Z")
    _run(uid, children, "running", "2026-11-04T00:00:01Z", parent=finished)
    db.execute(
        """INSERT INTO command_jobs (id, user_id, host_id, thread_id, command, background, timeout_ms, status,
           description, created_at) VALUES ('job1', ?, 1, ?, 'npm run dev', 1, 0, 'running', '', '2026-11-03T00:00:00Z')""",
        (uid, busy))

    moving = assistant.board(uid)["moving"]

    assert [(i["kind"], i["title"], i["detail"]) for i in moving] == [
        ("run", "busy", "Working, 2 subagents"), ("agents", "children", "1 subagent working"),
        ("command", "busy", "npm run dev")]
    assert moving[0]["ref"] == root and moving[2]["ref"] == "job1"


def _asked(uid, tid, at="2999-01-01T00:00:00Z"):
    message = {"id": "m1", "tools": [{"id": "t1", "name": "ask_user", "status": "done", "ends_turn": True,
                                      "question": "Fix the other two bugs?", "options": ["Fix them", "Leave them"]}]}
    with db.tx() as conn:
        chat_questions.settle(conn, uid, tid, message)
    db.execute("UPDATE chat_questions SET created_at=? WHERE thread_id=?", (at, tid))


def test_a_chat_question_waits_on_the_user_instead_of_finished(adb):
    uid = quick_user()
    tid, public = _thread(uid, "bugs")
    db.execute("UPDATE chat_threads SET unread=1 WHERE id=?", (tid,))
    _asked(uid, tid)
    stale, _ = _thread(uid, "old")
    _asked(uid, stale, "2000-01-01T00:00:00Z")

    needs = assistant.board(uid)["needs"]

    assert [(i["kind"], i["title"]) for i in needs] == [("question", "bugs")]
    assert needs[0]["detail"] == "Fix the other two bugs?" and needs[0]["options"] == ["Fix them", "Leave them"]
    assert needs[0]["actions"] == ["dismiss", "open"]
    assert chat_questions.dismiss(uid, public) is True
    assert [i["kind"] for i in assistant.board(uid)["needs"]] == ["unread"]


def test_only_a_turn_that_ended_on_ask_user_has_a_question():
    ask = {"name": "ask_user", "status": "done", "ends_turn": True, "question": "Go on?", "options": ["Yes", "No"]}
    assert chat_questions.question_of({"tools": [ask]}) == {"question": "Go on?", "options": ["Yes", "No"]}
    assert chat_questions.question_of({"tools": [{**ask, "ends_turn": False}]}) is None
    assert chat_questions.question_of({"tools": [ask, {"name": "read_file", "status": "done"}]}) is None
    # A call run_code made under it does not count as the last step.
    assert chat_questions.question_of({"tools": [ask, {"name": "read_file", "status": "done", "parent": "x"}]})
    assert chat_questions.question_of({"tools": []}) is None


def test_a_failure_shows_its_error_until_dismissed_and_later_hides_any_item_for_a_while(adb):
    uid = quick_user()
    failed, _ = _thread(uid, "broke")
    asked, _ = _thread(uid, "asks")
    run_id = _run(uid, failed, "failed", "2026-11-02T00:00:00Z")
    db.execute("UPDATE chat_runs SET message=? WHERE id=?",
               ('{"error": "Provider error 529: overloaded (token: notarealvalue)"}', run_id))
    ask_id = _ask(uid, asked, "2026-11-01T00:00:00Z")

    needs = assistant.board(uid)["needs"]
    assert needs[1]["detail"].startswith("Provider error 529: overloaded") and "notarealvalue" not in needs[1]["detail"]

    assistant.acknowledge(uid, f"ask:{ask_id}", later=True)
    assistant.acknowledge(uid, f"failed:{run_id}")
    assert assistant.board(uid)["needs"] == []
    db.execute("UPDATE attention_acks SET until='2000-01-01T00:00:00Z' WHERE ack=?", (f"ask:{ask_id}",))
    assert [i["kind"] for i in assistant.board(uid)["needs"]] == ["ask"]
    assistant.acknowledge(uid, f"failed:{run_id}", undo=True)
    assert [i["kind"] for i in assistant.board(uid)["needs"]] == ["ask", "failed"]
    # A new failure in the same chat is a new item.
    _run(uid, failed, "failed", "2026-11-03T00:00:00Z")
    assistant.acknowledge(uid, f"failed:{run_id}")
    assert [i["kind"] for i in assistant.board(uid)["needs"]] == ["ask", "failed"]


def test_only_failures_can_be_dismissed_for_good(adb):
    uid = quick_user()
    for bad in ("ask:x", "nope:x", "failed", None, "failed:" + "x" * 300):
        try:
            assistant.acknowledge(uid, bad)
        except assistant.AssistantError:
            continue
        raise AssertionError(bad)
    assistant.acknowledge(uid, "ask:x", later=True)
