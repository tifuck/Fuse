"""Attention is separate from conversation history and from permission approval."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from . import assistant, assistant_brain, chat_tx, db, notices

OWN = ("assistant-question", "assistant-error")
DISMISSABLE = ("question", "followup", "failed", "schedule", *OWN)


def _save(conn, uid, ack, until=None):
    conn.execute("INSERT INTO attention_acks(user_id,ack,until,created_at) VALUES(?,?,?,?) "
                 "ON CONFLICT(user_id,ack) DO UPDATE SET until=excluded.until,created_at=excluded.created_at",
                 (uid, ack, until, db.now()))


def changed(conn, uid, ack):
    payload = {"ack": ack}
    thread_id = None
    if ack.startswith("question:"):
        tid, _, message = ack.removeprefix("question:").partition("@")
        thread_id, payload["message_id"] = int(tid), message
    chat_tx.event(conn, uid, "assistant.dismissed", thread_id, payload)
    chat_tx.after_commit(lambda: assistant_brain.clear_brief(uid))
    chat_tx._board_changed(uid)


def _own(conn, uid, kind, message_id):
    row = conn.execute(
        """SELECT r.id,r.status,r.thread_id,JSON_SEARCH(r.message,'one','ask_user',NULL,'$.tools[*].name') AS asked
           FROM assistant_profiles p JOIN chat_runs r ON r.thread_id=p.thread_id AND r.user_id=p.user_id
           WHERE p.user_id=? AND r.message_id=? AND r.parent_run_id IS NULL""", (uid, message_id)).fetchone()
    if not row or not (row["asked"] if kind == "assistant-question" else row["status"] in ("failed", "interrupted")):
        raise assistant.AssistantError("This assistant item is no longer available", 409)
    return row


def _clear_unread(conn, uid, tid):
    if conn.execute("UPDATE chat_threads SET unread=0 WHERE user_id=? AND id=? AND unread=1", (uid, tid)).rowcount:
        chat_tx.thread_event(conn, uid, tid, watermark=False)


def failure(conn, uid, rid, *, from_notice=False, undo=False):
    row = conn.execute("SELECT r.thread_id,r.message_id,t.kind,t.revision FROM chat_runs r "
                       "JOIN chat_threads t ON t.id=r.thread_id AND t.user_id=r.user_id "
                       "WHERE r.id=? AND r.user_id=? AND r.parent_run_id IS NULL AND r.status IN ('failed','interrupted') "
                       "AND NOT EXISTS (SELECT 1 FROM chat_runs n WHERE n.thread_id=t.id AND n.parent_run_id IS NULL "
                       "AND n.created_at>r.created_at)", (rid, uid)).fetchone()
    if not row:
        return
    tid = row["thread_id"]
    marker = f"resolved:{tid}@{row['revision']}"
    if undo:
        conn.execute("DELETE FROM attention_acks WHERE user_id=? AND ack=?", (uid, marker))
        return
    _save(conn, uid, marker)
    _save(conn, uid, "failed:" + rid)
    if row["kind"] == "assistant":
        _save(conn, uid, "assistant-error:" + row["message_id"])
    _clear_unread(conn, uid, tid)
    if from_notice:
        changed(conn, uid, "failed:" + rid)
    else:
        # A late click must not clear a newer limit notice for the same chat.
        notice = conn.execute("SELECT id,data FROM user_notices WHERE user_id=? AND notice_key=? AND dismissed_at IS NULL"
                              + db.for_update(conn), (uid, f"usage-limit:{tid}")).fetchone()
        if notice and json.loads(notice["data"]).get("items", [])[-1:] == [rid]:
            notices._dismiss(conn, uid, "id=?", notice["id"])


def acknowledge(uid, ack, *, later=False, undo=False):
    kind, _, key = ack.partition(":")
    with chat_tx.transaction() as conn:
        if later or undo:
            now = datetime.now(timezone.utc)
            conn.execute("DELETE FROM attention_acks WHERE user_id=? AND (ack=? OR until<?)", (uid, ack, db.now()))
            if not undo:
                until = (now + timedelta(seconds=assistant.LATER_S)).strftime("%Y-%m-%dT%H:%M:%SZ")
                _save(conn, uid, ack, until)
            elif kind == "failed":
                failure(conn, uid, key, undo=True)
            chat_tx._board_changed(uid)
            return
        if kind in ("question", "followup"):
            tid, _, version = key.partition("@")
            if not tid.isascii() or not tid.isdigit() or len(tid) > 18 or not version:
                raise assistant.AssistantError("Invalid attention item")
            thread = conn.execute("SELECT revision,updated_at FROM chat_threads WHERE id=? AND user_id=? AND kind<>'assistant'"
                                  + db.for_update(conn), (int(tid), uid)).fetchone()
            if not thread:
                raise assistant.AssistantError("Chat not found", 404)
            if kind == "question":
                removed = conn.execute("DELETE FROM chat_questions WHERE user_id=? AND thread_id=? AND message_id=?",
                                       (uid, int(tid), version)).rowcount
                if not removed:
                    raise assistant.AssistantError("This question is no longer pending", 409)
            elif thread["updated_at"] != version:
                raise assistant.AssistantError("The chat changed; refresh its follow-up", 409)
            _save(conn, uid, f"resolved:{tid}@{thread['revision']}")
            _clear_unread(conn, uid, int(tid))
        elif kind == "failed":
            failure(conn, uid, key)
        elif kind in OWN:
            row = _own(conn, uid, kind, key)
            if kind == "assistant-error":
                failure(conn, uid, row["id"])
        _save(conn, uid, ack)
        changed(conn, uid, ack)


def dismiss_question(uid, public_id):
    row = db.fetchone("SELECT q.thread_id,q.message_id FROM chat_questions q JOIN chat_threads t ON t.id=q.thread_id "
                      "WHERE q.user_id=? AND t.user_id=? AND t.public_id=?", (uid, uid, public_id))
    if not row:
        return False
    try:
        acknowledge(uid, f"question:{row['thread_id']}@{row['message_id']}")
    except assistant.AssistantError:
        return False
    return True


def own_receipts(uid):
    rows = db.fetchall("SELECT ack FROM attention_acks WHERE user_id=? AND until IS NULL "
                       "AND (ack LIKE 'assistant-question:%' OR ack LIKE 'assistant-error:%' "
                       "OR ack LIKE 'declined:%' OR ack LIKE 'question:%')", (uid,))
    return {row["ack"].removeprefix("declined:"): {"state": "dismissed", "text": "Dismissed"} for row in rows}


def previous_item(uid):
    """Only the last settled assistant message can still be awaiting an answer."""
    row = db.fetchone(
        """SELECT r.message_id,r.status,p.name,
                  JSON_VALUE(r.message,'$.tools[last].name') AS tool,
                  LEFT(JSON_VALUE(r.message,'$.tools[last].output'), 1200) AS output
           FROM assistant_profiles p JOIN chat_runs r ON r.id=(
               SELECT n.id FROM chat_runs n WHERE n.thread_id=p.thread_id AND n.user_id=p.user_id
                 AND n.parent_run_id IS NULL AND n.status NOT IN ('queued','running')
               ORDER BY n.created_at DESC,n.updated_at DESC LIMIT 1)
           WHERE p.user_id=?""", (uid,))
    if not row:
        return None
    if row["status"] in ("failed", "interrupted"):
        kind = "assistant-error"
    elif row["tool"] == "ask_user":
        try:
            card = json.loads(row["output"] or "{}")
        except ValueError:
            return None
        if not isinstance(card, dict) or not card.get("question") or card.get("source_ack"):
            return None  # A mirrored question belongs to the source chat's board item.
        kind = "assistant-question"
    else:
        return None
    ack = kind + ":" + row["message_id"]
    if db.fetchone("SELECT 1 FROM attention_acks WHERE user_id=? AND ack=?", (uid, ack)):
        return None
    detail = card["question"] if kind == "assistant-question" else "Previous assistant error"
    return {"kind": kind, "title": row["name"], "detail": detail, "ack": ack}


def recent(uid, settings):
    """Small decision receipts for the next turn, never a synthetic user reply."""
    rows = db.fetchall(
        """SELECT c.command_id,JSON_VALUE(c.result,'$.action') AS action
           FROM chat_commands c JOIN assistant_profiles p ON p.user_id=c.user_id
           WHERE c.user_id=? AND c.command_id LIKE 'assistant-action:ap_%'
             AND JSON_VALUE(c.result,'$.state')='dismissed'
             AND JSON_VALUE(c.result,'$.assistant_thread')=p.thread_id
           ORDER BY c.rowid DESC LIMIT 5""", (uid,))
    lines = [f"Declined proposal: {r['action']} ({r['command_id'].partition(':')[2]}). Not executed."
             for r in rows]
    dismissed = db.fetchall(
        """SELECT a.ack FROM attention_acks a JOIN assistant_profiles p ON p.user_id=a.user_id
           JOIN chat_runs r ON r.thread_id=p.thread_id AND r.user_id=p.user_id
                AND r.message_id=SUBSTRING_INDEX(a.ack,':',-1)
           WHERE a.user_id=? AND a.until IS NULL AND (a.ack LIKE 'assistant-question:%' OR a.ack LIKE 'assistant-error:%')
           ORDER BY a.created_at DESC LIMIT 3""", (uid,))
    if dismissed:
        lines.append("Earlier assistant questions or errors were dismissed, not answered. Do not prompt for them again.")
    if assistant_brain.reaches(assistant_brain.top_level(settings), "see"):
        rows = db.fetchall(
            """SELECT t.public_id,t.project_id FROM attention_acks a JOIN chat_threads t
                 ON t.id=CAST(SUBSTRING_INDEX(SUBSTRING(a.ack,10),'@',1) AS UNSIGNED) AND t.user_id=a.user_id
               WHERE a.user_id=? AND a.ack LIKE 'resolved:%' AND t.kind<>'assistant'
                 AND a.ack=CONCAT('resolved:',t.id,'@',t.revision) ORDER BY a.created_at DESC LIMIT 5""", (uid,))
        cleared = [r["public_id"] for r in rows if assistant_brain.reaches(
            assistant_brain.level_for(settings, r["project_id"]), "see")]
        if cleared:
            lines.append("Already acknowledged in these chats; do not flag the same items: " + ", ".join(cleared))
    if not lines:
        return ""
    return "\nRecent decisions (not new requests; do not retry or re-propose):\n" + "\n".join(lines)


def check(uid, settings, args):
    from .assistant_actions import ActionError

    key = args.get("ack")
    if not isinstance(key, str) or key.partition(":")[0] not in DISMISSABLE:
        raise ActionError("use the exact dismiss key on a pending question, follow-up or error from list_work")
    if key.partition(":")[0] in OWN:
        item = previous_item(uid)
        if item and item["ack"] != key:
            item = None
    else:
        board = assistant_brain.visible_board(uid, settings)
        item = next((i for i in board["needs"] if i.get("ack") == key), None)
    if not item:
        raise ActionError("that item is not pending; refresh list_work, never send a message instead")
    pid = (item.get("project") or {}).get("id")
    level = assistant_brain.level_for(settings, pid)
    if not assistant_brain.reaches(level, "suggest"):
        raise ActionError("acknowledging this item needs Suggest or Act reach")
    label = {"failed": "error", "assistant-error": "error", "schedule": "schedule error",
             "followup": "follow-up"}.get(item["kind"], "question")
    out = {"ack": key, "kind": item["kind"], "detail": item["detail"]}
    if item.get("public_id"):
        out["chat"] = item["public_id"]
    return {"args": out, "level": level, "summary": f"Dismiss {label} in “{item['title']}”"}
