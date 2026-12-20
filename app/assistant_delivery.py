"""Assistant returns. Receipts bind turns; no transcript or result is copied to the ledger."""
from __future__ import annotations

import json

from . import assistant, assistant_brain, chat_queue, chat_tx, chat_views, command_jobs, db, secret_guard
from .push import _redact_secrets

_LIMIT = 20
_WAKE_LIMIT = 128
_BASE = ("id", "delivery", "title", "at", "schedule", "last_check_at", "next_check_at", "enabled", "paused")
_SCOPE = """LEFT JOIN user_projects p ON p.user_id=t.user_id AND p.id=t.project_id
            WHERE t.user_id=? AND t.kind<>'assistant'
              AND (p.id IS NOT NULL OR (t.project_id IS NULL AND t.kind='chat'))"""


def _safe(masks, text, limit):
    if masks.broken or not isinstance(text, str):
        return ""
    text = _redact_secrets(secret_guard.mask_text(masks, text)).strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _unavailable(base):
    return {**{k: base[k] for k in ("id", "delivery", "at") if k in base},
            "title": "Delegated work", "status": "unavailable"}


def _card(row, settings, base, masks):
    if not row or not row["public_id"] or not assistant_brain.reaches(assistant_brain.level_for(settings, row["project_id"]), "read"):
        return None
    return {**{k: base[k] for k in _BASE if k in base},
            "title": _safe(masks, base.get("title"), 120) or "Delegated work", "chat": row["public_id"]}


def _chain(conn, uid, tid, run_id, created_at):
    # Admission order, including multiple wakes in the same second. A user's
    # next turn in this chat is never evidence of a return.
    wakes = conn.execute(
        """SELECT JSON_VALUE(c.result,'$.run_id') AS id, JSON_QUERY(c.result,'$.wake_roots') AS sources
           FROM chat_commands c LEFT JOIN chat_runs w ON w.id=JSON_VALUE(c.result,'$.run_id') AND w.user_id=c.user_id
           WHERE c.user_id=? AND c.command_id LIKE 'wake-%' AND JSON_VALUE(c.result,'$.thread_id')=?
             AND JSON_QUERY(c.result,'$.wake_roots') IS NOT NULL AND (w.id IS NULL OR w.created_at>=?)
           ORDER BY c.rowid DESC LIMIT ?""", (uid, tid, created_at, _WAKE_LIMIT + 1)).fetchall()
    if len(wakes) > _WAKE_LIMIT:
        return []  # A truncated chain cannot establish which turn finished the work.
    roots = [run_id]
    for row in reversed(wakes):
        if any(source in roots for source in json.loads(row["sources"])):
            roots.append(row["id"])
    return roots


def _background(conn, uid, tid, roots):
    marks = ",".join("?" * len(roots))
    children = conn.execute(
        f"""SELECT status, wake_pending FROM chat_runs WHERE user_id=? AND thread_id=?
            AND root_run_id IN ({marks}) AND parent_run_id IS NOT NULL
            AND (status IN ('queued','running') OR wake_pending>0) ORDER BY wake_pending DESC LIMIT 1""",
        (uid, tid, *roots)).fetchone()
    if children:
        if children["wake_pending"] == 2:
            return "cancelled" if children["status"] == "cancelled" else "failed"
        return "waiting"
    jobs = conn.execute(
        f"""SELECT 1 FROM command_jobs j JOIN chat_runs r ON r.id=j.run_id AND r.user_id=j.user_id AND r.thread_id=j.thread_id
            WHERE j.user_id=? AND j.thread_id=? AND r.root_run_id IN ({marks})
              AND ((j.notify=1 AND j.delivered=0) OR j.status NOT IN ({','.join('?' * len(command_jobs.TERMINAL))})) LIMIT 1""",
        (uid, tid, *roots, *command_jobs.TERMINAL)).fetchone()
    return "waiting" if jobs else None


def _reply(conn, uid, tid, message_id):
    # Read only the still-visible bubble. The aggregate run includes prose
    # before a steer and can survive an Undo until the next turn starts.
    row = conn.native(
        """SELECT LEFT(JSON_REMOVE(JSON_EXTRACT(messages,
                  REPLACE(JSON_UNQUOTE(JSON_SEARCH(messages,'one',%s,NULL,'$[*].id')),'.id','')),
                  '$.tools','$.reasoning','$.permissions','$.attachments'),262144) AS reply
           FROM chat_threads WHERE user_id=%s AND id=%s""", (message_id, uid, tid)).fetchone()
    message = chat_tx._stored_request(row["reply"]) if row else None
    if message and message.get("role") == "assistant" and message.get("id") == message_id:
        return message
    return None


_HEAD = """r.id AS run_id,r.status,r.message_id,r.cancel_requested,
           CASE WHEN r.status='completed' THEN JSON_LENGTH(r.request,'$.agent.pending_steers') END AS pending,
           EXISTS(SELECT 1 FROM chat_questions q WHERE q.user_id=r.user_id AND q.thread_id=r.thread_id
                  AND q.message_id=r.message_id) AS asked"""


def _run(conn, uid, settings, run_id, base, masks, thread_id=None):
    if not isinstance(run_id, str) or not run_id:
        return _unavailable(base)
    target = conn.execute(
        f"""SELECT t.id,t.public_id,t.project_id,r.created_at,{_HEAD} FROM chat_runs r
            JOIN chat_threads t ON t.id=r.thread_id AND t.user_id=r.user_id {_SCOPE}
            AND r.id=? AND r.parent_run_id IS NULL AND r.agent_depth=0""", (uid, run_id)).fetchone()
    card = _card(target, settings, base, masks)
    if not card or (thread_id is not None and target["id"] != thread_id):
        return _unavailable(base)
    tid = target["id"]
    detached = card["delivery"] == "detached"
    roots = [run_id]
    runs = {run_id: target}
    if target["status"] == "completed" and not target["cancel_requested"]:
        roots = _chain(conn, uid, tid, run_id, target["created_at"])
        if not roots:
            return _unavailable(base)
        if len(roots) > 1:
            rows = conn.execute(
                f"""SELECT {_HEAD} FROM chat_runs r WHERE r.user_id=? AND r.thread_id=? AND r.parent_run_id IS NULL
                    AND r.id IN ({','.join('?' * (len(roots) - 1))})""", (uid, tid, *roots[1:])).fetchall()
            runs.update((r["run_id"], r) for r in rows)
    for ident in roots:
        run = runs.get(ident)
        if not run:
            return _unavailable(base)
        if not detached:
            card["run_id"] = ident
        card["status"] = "cancelled" if run["cancel_requested"] else run["status"]
        if card["status"] != "completed":
            return card
        if run["pending"]:
            return {**card, "status": "interrupted"}
    background = _background(conn, uid, tid, roots)
    if background:
        return {**card, "status": background}
    if detached:
        return card
    if run["asked"]:
        return {**card, "status": "waiting", "detail": "Waiting for an answer in the chat."}
    message = _reply(conn, uid, tid, run["message_id"])
    if not message:
        return _unavailable(base)
    if message.get("stopped") or message.get("error"):
        return {**card, "status": "cancelled" if message.get("stopped") else "failed"}
    text = _safe(masks, chat_views.final_report_text(message), 4000)
    if text:
        card["result"] = text
    return card


def run_item(uid, settings, run_id, base) -> dict:
    """Project one server-bound root, retaining the caller's schedule fields."""
    masks = secret_guard.map_for(uid)
    with db.tx() as conn:
        conn.execute("BEGIN")
        return _run(conn, int(uid), settings, run_id, base, masks)


def _item(conn, uid, settings, ident, meta, masks):
    base = {"id": ident, "delivery": meta.get("delivery", "await"), "title": meta.get("title"), "at": meta.get("at")}
    if base["delivery"] not in ("await", "background", "detached"):
        return _unavailable({**base, "delivery": "detached"})
    if "run_id" in meta:
        return _run(conn, uid, settings, meta["run_id"], base, masks)
    item = "as-" + ident
    receipt = conn.execute("SELECT result FROM chat_commands WHERE user_id=? AND command_id=?",
                           (uid, chat_queue.command_id(item))).fetchone()
    if receipt:
        turn = chat_tx._stored_request(receipt["result"])
        if not isinstance(turn, dict) or type(turn.get("thread_id")) is not int:
            return _unavailable(base)
        if not turn.get("cancelled"):
            return _run(conn, uid, settings, turn.get("run_id"), base, masks, turn["thread_id"])
        row = conn.execute(f"SELECT t.public_id,t.project_id FROM chat_threads t {_SCOPE} AND t.id=?",
                           (uid, turn["thread_id"])).fetchone()
        status = "cancelled"
    else:
        queued = conn.execute(
            f"""SELECT t.public_id,t.project_id,q.held FROM chat_queue q
                JOIN chat_threads t ON t.id=q.thread_id AND t.user_id=q.user_id {_SCOPE} AND q.id=? LIMIT 2""",
            (uid, item)).fetchall()
        if len(queued) != 1:
            return _unavailable(base)
        row = queued[0]
        status = "held" if row["held"] else "queued"
    card = _card(row, settings, base, masks)
    return {**card, "status": status} if card else _unavailable(base)


_CLAIMS = """FROM chat_commands c JOIN assistant_profiles p ON p.user_id=c.user_id
             JOIN chat_threads a ON a.id=p.thread_id AND a.user_id=p.user_id AND a.kind='assistant'
             WHERE c.command_id LIKE 'assistant-action:%'
               AND JSON_VALUE(c.result,'$.delegation.assistant_thread')=p.thread_id"""
SUMMARY_COMMAND = "assistant-summary:"
SUMMARY_MARKER = "[Fuse: automatic handoff update, not a user message.]"
_PENDING = _CLAIMS + f"""
    AND JSON_VALUE(c.result,'$.delegation.delivery')='await'
    AND JSON_VALUE(c.result,'$.delegation.summarize') IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM chat_commands s WHERE s.user_id=c.user_id
                    AND s.command_id=CONCAT('{SUMMARY_COMMAND}',SUBSTRING_INDEX(c.command_id,':',-1)))
    AND NOT EXISTS (SELECT 1 FROM chat_runs r WHERE r.active_parent_thread=a.id)"""


def _opted(ident, meta):
    return (ident.startswith("ap_") and meta.get("delivery") == "await"
            and meta.get("summarize") is True and "schedule" not in meta)


def _ready(card):
    return card["status"] == "completed" and bool(card.get("result"))


def _project(conn, uid, settings, ident, meta, masks):
    card = _item(conn, uid, settings, ident, meta, masks)
    if not _opted(ident, meta):
        return card
    row = conn.execute(
        """SELECT r.status,r.message_id,r.cancel_requested,JSON_QUERY(r.request,'$.agent.display_parts[0]') AS part
           FROM chat_commands s LEFT JOIN chat_runs r ON r.user_id=s.user_id AND r.thread_id=?
             AND r.id=JSON_VALUE(s.result,'$.run_id') AND JSON_VALUE(r.request,'$.agent.wake_receipts.assistant_summary')=?
           WHERE s.user_id=? AND s.command_id=?""", (meta["assistant_thread"], ident, uid, SUMMARY_COMMAND + ident)).fetchone()
    card.update(summarize=True, summary_status="failed")
    if not row:
        if _ready(card) or card["status"] in ("queued", "held", "running", "waiting"):
            card["summary_status"] = "pending"
        return card
    # A real user steer splits off the summary above the new question. The
    # run's message_id now belongs to the user's reply, not to this handoff.
    part = chat_tx._stored_request(row["part"])
    if part and not part.get("hidden"):
        card.update(summary_status="completed", summary_message_id=part["id"])
    elif row["status"] in chat_tx.ACTIVE and not row["cancel_requested"]:
        card.update(summary_status="running", summary_message_id=row["message_id"])
    elif not part and row["status"] == "completed" and not row["cancel_requested"]:
        card.update(summary_status="completed", summary_message_id=row["message_id"])
    return card


def items(uid, settings) -> list[dict]:
    """Newest claims for the current assistant conversation, including partial dispatches."""
    uid = int(uid)
    masks = secret_guard.map_for(uid)
    with db.tx() as conn:
        conn.execute("BEGIN")
        rows = conn.execute(
            f"""SELECT c.command_id, JSON_QUERY(c.result,'$.delegation') AS meta {_CLAIMS} AND c.user_id=?
                ORDER BY JSON_VALUE(c.result,'$.delegation.at') DESC,c.rowid DESC LIMIT ?""", (uid, _LIMIT)).fetchall()
        return [_project(conn, uid, settings, row["command_id"].partition(":")[2], json.loads(row["meta"]), masks)
                for row in rows]


def summary_id(request):
    agent = request.get("agent")
    if isinstance(agent, dict) and agent.get("wake") and isinstance(agent.get("wake_receipts"), dict):
        return agent["wake_receipts"].get("assistant_summary")
    return None


def pending_users():
    return [row["user_id"] for row in db.fetchall("SELECT DISTINCT c.user_id " + _PENDING)]


def fail_summary(uid, ident):
    """A permanent refusal competes for the same command as turn admission."""
    key = SUMMARY_COMMAND + ident
    with chat_tx.transaction() as conn:
        fingerprint, previous = chat_tx.command(conn, uid, key, ["summary-refused", ident])
        if previous is None:
            chat_tx.remember(conn, uid, key, fingerprint, {"failed": True})
            chat_tx._board_changed(uid)


def next_summary(uid):
    """Oldest ready report, independent of the UI page. An unfinished
    dispatch can already have a durable downstream turn; a claim alone is not one."""
    rows = db.fetchall(f"""SELECT c.command_id,c.result,p.settings,a.id,a.revision,a.model
                          {_PENDING} AND c.user_id=? ORDER BY c.rowid""", (uid,))
    if not rows:
        return None
    masks = secret_guard.map_for(uid)
    for row in rows:
        ident = row["command_id"].partition(":")[2]
        claim = json.loads(row["result"])
        meta = claim["delegation"]
        if not _opted(ident, meta):
            continue
        with db.tx() as conn:
            conn.execute("BEGIN")
            card = _item(conn, uid, assistant._settings(row["settings"]), ident, meta, masks)
        if _ready(card):
            # Leave a configured model to start_turn's locked read. A model
            # change in Settings does not bump the transcript revision.
            fallback = None if row["model"] else assistant_brain.default_model(uid)
            return ident, row["id"], row["revision"], fallback
        if card["status"] in chat_tx.TERMINAL or (card["status"] == "unavailable" and not claim.get("pending")):
            fail_summary(uid, ident)
    return None


def summary_text(uid, text):
    # The provider consumer restores protected values for ordinary chats.
    return _safe(secret_guard.map_for(uid), text, 4000)


def summary_report(uid, thread_id, run_id, ident):
    """Recheck both ends of a server wake, including after a queued restart."""
    masks = secret_guard.map_for(uid)
    with db.tx() as conn:
        conn.execute("BEGIN")
        row = conn.execute(
            f"""SELECT JSON_QUERY(c.result,'$.delegation') AS meta,p.settings {_CLAIMS}
                AND c.user_id=? AND a.id=? AND c.command_id=?
                AND EXISTS (SELECT 1 FROM chat_commands s JOIN chat_runs r ON r.id=JSON_VALUE(s.result,'$.run_id')
                            WHERE s.user_id=c.user_id AND s.command_id=? AND r.user_id=c.user_id AND r.thread_id=a.id
                              AND r.id=? AND r.status IN ('queued','running') AND r.cancel_requested=0)""",
            (uid, thread_id, "assistant-action:" + ident, SUMMARY_COMMAND + ident, run_id)).fetchone()
        if row:
            meta = json.loads(row["meta"])
            if _opted(ident, meta):
                card = _item(conn, uid, assistant._settings(row["settings"]), ident, meta, masks)
                if _ready(card):
                    return {"subject": card["title"], "report": card["result"]}
    return None
