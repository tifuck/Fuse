"""Child-run admission and live-run messaging: results, follow-ups, steers."""
from __future__ import annotations

import logging
import json
import random
import re
import time
from uuid import uuid4

from . import db, chat_admission, chat_checkpoint, chat_images, chat_schema, chat_tx, chat_views, chat_run_state, run_inbox
from .chat_tx import _stored_request
from .config import settings
from .database_errors import is_lock_conflict

logger = logging.getLogger(__name__)

# Admission limits remain conservative until synchronized load tests verify
# bounded memory and latency at the proposed higher concurrency.
LIVE_TREE_CHILDREN = 32
# Buffer for results queued onto a generating run. Larger than the live-tree
# cap so finished children are not silently dropped while a long turn runs;
# anything past this still falls back to the wake path (wake_sent stays 0).
PENDING_CHILD_RESULTS = 64
# A subagent's own command and monitor results have no such path, so they may
# pass that buffer, up to this many.
PENDING_OWN_RESULTS = 256
PER_AGENT_PARENT = 32
PER_AGENT_NESTED = 8
LIVE_USER_RUNS = 128
LIVE_PROCESS_RUNS = settings.chat_live_runs
# Live root runs (one per chat turn) on the server.
LIVE_ROOT_RUNS = settings.chat_live_root_runs


class SpawnCapError(Exception):
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def _trim_results(conn, pending: list, is_child: bool) -> list | None:
    """Keep the queue to PENDING_CHILD_RESULTS, dropping the oldest entries that
    are also delivered another way: all of a root run's (wake_sent or delivered
    stays unset), only the child reports of a subagent's."""
    excess = len(pending) - PENDING_CHILD_RESULTS
    if excess <= 0:
        return pending
    if not is_child:
        return pending[excess:]
    ids = [str(item.get("id") or "") if isinstance(item, dict) else "" for item in pending]
    with db.snapshot_reads(conn):
        reports = {row["id"] for row in conn.execute(
            f"SELECT id FROM chat_runs WHERE id IN ({','.join('?' for _ in ids)})", ids).fetchall()}
    # The entry just queued (the last) stays: its caller is told it is queued.
    dropped = set([index for index, ident in enumerate(ids[:-1]) if ident in reports][:excess])
    kept = [item for index, item in enumerate(pending) if index not in dropped]
    if len(kept) > PENDING_OWN_RESULTS:
        return None  # Reject the new result rather than losing one already accepted.
    return kept


def queue_child_result(parent_run_id: str, envelope: str, child_id: str | None = None, *, notify: bool = True) -> bool:
    """If the parent is still generating, stash a result for the next parent round (OpenCode inject).

    Does not mark wake_sent; delivery is acknowledged by save_turn_progress
    once the envelope is durable in the parent transcript, so a parent that
    finishes first still wakes. notify=False is for a result the parent is
    receiving inline as a tool result (a join or foreground spawn): it must
    not cut short the parent's other waits as if something new arrived.

    False means the parent cannot take it (not live, unreadable, superseded, full).
    A database error raises: callers must not read it as "parent finished".
    """
    if not parent_run_id or not envelope:
        return False
    with chat_tx.transaction() as conn:
        row = conn.execute("SELECT id,status,request,parent_run_id FROM chat_runs WHERE id=?", (parent_run_id,)).fetchone()
        if row is None or row["status"] not in chat_tx.ACTIVE:
            return False
        # An inline tool result may have committed before its supervisor
        # could queue the automatic copy. Serialize with that checkpoint.
        if child_id and envelope.startswith(("<command_result ", "<monitor_result ")):
            job = conn.execute("SELECT delivered FROM command_jobs WHERE id=? AND run_id=?", (child_id, parent_run_id)).fetchone()
            if job and job["delivered"]:
                return True
        req = _stored_request(row["request"])
        if req is None:
            return False
        agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        pending = agent.get("pending_child_results")
        if not isinstance(pending, list):
            pending = []
        pending = [
            item for item in pending
            if not (isinstance(item, dict) and str(item.get("id") or "") == str(child_id or ""))
        ]
        child = conn.execute("SELECT request FROM chat_runs WHERE id=?", (child_id,)).fetchone() if child_id else None
        child_req = (_stored_request(child["request"]) or {}) if child else {}
        child_agent = child_req.get("agent") if isinstance(child_req.get("agent"), dict) else {}
        generation = str(child_agent.get("delivery_generation") or "")
        if generation and f"<task_generation>{generation}</task_generation>" not in envelope:
            return False  # A result from a superseded execution must not be queued.
        pending.append({"id": str(child_id or ""), "text": str(envelope), "generation": generation})
        kept = _trim_results(conn, pending, bool(row["parent_run_id"]))
        if kept is None:
            return False
        agent["pending_child_results"] = kept
        req["agent"] = agent
        conn.execute(
            "UPDATE chat_runs SET request=?,updated_at=? WHERE id=?",
            (chat_tx.dumps(req), db.now(), parent_run_id),
        )
    if notify:
        run_inbox.arrived(parent_run_id, str(child_id or ""))
    return True


def drop_pending_child_result(parent_run_id: str, child_id: str) -> None:
    """Remove a queued child result the parent already received another way."""
    if not parent_run_id or not child_id:
        return
    with chat_tx.transaction() as conn:
        row = conn.execute("SELECT id,request FROM chat_runs WHERE id=?", (parent_run_id,)).fetchone()
        if row is None:
            return
        try:
            req = json.loads(row["request"] or "{}")
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(req, dict):
            return
        agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        pending = agent.get("pending_child_results")
        if not isinstance(pending, list) or not pending:
            return
        kept = [
            item for item in pending
            if not (isinstance(item, dict) and str(item.get("id") or "") == str(child_id))
        ]
        if len(kept) == len(pending):
            return
        agent["pending_child_results"] = kept
        req["agent"] = agent
        conn.execute(
            "UPDATE chat_runs SET request=?,updated_at=? WHERE id=?",
            (chat_tx.dumps(req), db.now(), parent_run_id),
        )


def _provider_text(run_id: str) -> str:
    """The run's stored provider transcript, read only once a queue has
    entries to check against it: it can be megabytes, and the inbox peeks
    every queue at every tool boundary. A read after the request read can
    only be newer, which at worst shows an entry as already delivered."""
    row = db.fetchone("SELECT provider_messages FROM chat_runs WHERE id=?", (run_id,))
    return (row["provider_messages"] if row else "") or ""


def take_child_results(parent_run_id: str) -> list[str]:
    """Peek injected background-subagent results for the live parent turn.

    Non-destructive: an entry is only cleared (and its child marked
    wake-sent) by save_turn_progress, in the same transaction that persists
    the transcript containing the envelope — a crash between injection and
    persistence can no longer acknowledge a report that was never delivered.
    """
    if not parent_run_id:
        return []
    row = db.fetchone(f"SELECT id,status,{chat_checkpoint.request_column()} FROM chat_runs WHERE id=?", (parent_run_id,))
    if row is None or row["status"] not in chat_tx.ACTIVE:
        return []
    try:
        req = json.loads(chat_checkpoint.request_text(None, parent_run_id, row) or "{}")
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(req, dict):
        return []
    agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
    pending = agent.get("pending_child_results")
    if not isinstance(pending, list) or not pending:
        return []
    transcript = _provider_text(parent_run_id)
    ids = [str(item.get("id") or "") for item in pending if isinstance(item, dict) and item.get("id")]
    generations = {}
    if ids:
        # json_extract reads as JSON_VALUE (mysql_compat): the scalar, not each child's whole request.
        for child in db.fetchall(
            f"SELECT id,json_extract(request, '$.agent.delivery_generation') AS generation FROM chat_runs WHERE id IN ({','.join('?' for _ in ids)})",
            ids,
        ):
            generations[child["id"]] = str(child["generation"] or "")
    out = []
    for item in pending:
        if isinstance(item, dict):
            cid = str(item.get("id") or "")
            if cid in generations and str(item.get("generation") or "") != generations[cid]:
                continue
            text = str(item.get("text") or "").strip()
            if text and chat_tx._json_needle(text) not in transcript:
                out.append(text)
        else:
            text = str(item).strip()
            if text and chat_tx._json_needle(text) not in transcript:
                out.append(text)
    return out


def queue_followup(run_id: str, text: str, *, from_user: bool = False, expected=None, attachments=()) -> bool:
    """Queue a parent follow-up onto a live child (Grok send_subagent_message).
    from_user: the user typed it into the child's view (USER_TAG framing)."""
    if not run_id or not isinstance(text, str) or not (text.strip() or attachments) or len(text) > chat_schema.CONTENT_MAX:
        return False
    with chat_tx.transaction() as conn:
        row = conn.execute(
            "SELECT id,user_id,thread_id,status,cancel_requested,request,parent_run_id,root_run_id "
            "FROM chat_runs WHERE id=?" + db.for_update(conn), (run_id,),
        ).fetchone()
        if row is None or row["status"] not in chat_tx.ACTIVE:
            return False
        if row["cancel_requested"]:
            # Same contract as queue_steer: a stopping child never consumes a
            # queued follow-up, so accepting one would lie to the parent.
            return False
        req = _stored_request(row["request"])
        if req is None:
            return False
        agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        if expected is not None:
            # A stopped child can resume under the same id between review and enqueue.
            actual = (row["user_id"], row["thread_id"], row["parent_run_id"], row["root_run_id"], agent.get("delivery_generation"))
            if actual != expected:
                return False
        pending = agent.get("pending_followups")
        if not isinstance(pending, list):
            pending = []
        if len(pending) >= 8:
            # Reject instead of silently dropping the oldest follow-up.
            return False
        # A unique id marks delivery. Matching the text itself dropped any
        # follow-up whose words already appeared in the child's transcript
        # ("yes", a repeated "keep going") while telling the parent it was sent.
        files = chat_images.store_attachments(conn, row["thread_id"], row["user_id"], attachments)
        pending.append({"id": uuid4().hex[:12], "text": text, **({"user": True} if from_user else {}),
                        **({"attachments": files} if files else {})})
        agent["pending_followups"] = pending
        req["agent"] = agent
        conn.execute(
            "UPDATE chat_runs SET request=?,updated_at=? WHERE id=?",
            (chat_tx.dumps(req), db.now(), run_id),
        )
        # The subagent panel paints pending follow-ups from the run snapshot;
        # this event makes an open panel refetch the moment the tool returns.
        chat_tx.event(
            conn,
            row["user_id"],
            "agent.followup",
            row["thread_id"],
            {"run_id": run_id, "child_id": run_id, "status": row["status"]},
        )
    run_inbox.arrived(run_id, "followup")
    return True


def message_child(user_id: int, run_id: str, text, attachments=None) -> str:
    """Deliver a message the user typed into a subagent's view.

    A live child takes it at its next tool boundary (the follow-up queue,
    framed as the user's); a finished one continues its session with it.
    Returns "queued" or "continued"; the caller starts a continued run.
    """
    from . import chats

    text = chats._text(text if text is not None else "", "text", chats.CONTENT_MAX)
    attachments = chat_schema.parse_attachments(attachments, strict=True)
    if not text.strip() and not attachments:
        raise chats.ChatValidationError("text cannot be empty")
    sql = "SELECT id,status,parent_run_id,root_run_id FROM chat_runs WHERE id=? AND user_id=?"
    row = db.fetchone(sql, (run_id, user_id))
    if row is None or not row["parent_run_id"]:
        raise chats.ChatValidationError("subagent not found", 404)
    if row["status"] in chat_tx.ACTIVE:
        if queue_followup(run_id, text, from_user=True, attachments=attachments):
            return "queued"
        # Refused while live (stopping, queue full), or it just finished.
        row = db.fetchone(sql, (run_id, user_id))
        if row is None or row["status"] in chat_tx.ACTIVE:
            raise chats.ChatValidationError(
                "This subagent is stopping or has too many undelivered messages; try again shortly.", 409)
    item = {"id": uuid4().hex[:12], "text": text, "user": True, "attachments": attachments}
    if not continue_child_with_followups(run_id, [item], by_user=True):
        raise chats.ChatValidationError("This subagent could not be continued; reload and try again.", 409)
    return "continued"


def _save_child_model(conn, row, req):
    conn.execute("UPDATE chat_runs SET request=? WHERE id=?", (chat_tx.dumps(req), row["id"]))
    chat_tx.event(conn, row["user_id"], "agent.model", row["thread_id"],
                  {"run_id": row["id"], "child_id": row["id"]})


def queue_child_model(user_id, run_id, model, *, expected, generation, available):
    """A user selection belongs to one live leg, never to the parent or a later resume."""
    with chat_tx.transaction() as conn:
        row = conn.execute(
            "SELECT id,user_id,thread_id,status,cancel_requested,request FROM chat_runs "
            "WHERE id=? AND user_id=? AND parent_run_id IS NOT NULL" + db.for_update(conn), (run_id, user_id),
        ).fetchone()
        if not row:
            raise chat_schema.ChatValidationError("Subagent not found", 404)
        req = _stored_request(row["request"])
        agent = (req or {}).get("agent")
        if row["status"] not in chat_tx.ACTIVE or row["cancel_requested"]:
            raise chat_schema.ChatValidationError("This subagent is no longer running.", 409)
        if not isinstance(agent, dict) or generation != agent.get("delivery_generation", ""):
            raise chat_schema.ChatValidationError("This subagent restarted. Choose the model again.", 409)
        selected = agent.get("next_model") or req.get("model")
        if selected == model:
            return
        if selected != expected:
            raise chat_schema.ChatValidationError("The subagent model changed. Choose again.", 409)
        if model == req.get("model"):
            agent.pop("next_model", None)
        elif model in available:
            agent["next_model"] = model
        else:
            raise chat_schema.ChatValidationError("This model is unavailable. Choose another model.", 422)
        _save_child_model(conn, row, req)


def _apply_child_model(run_id):
    # Re-read under lock: the user may have replaced or withdrawn the pick.
    with chat_tx.transaction() as conn:
        row = conn.execute(
            "SELECT id,user_id,thread_id,status,cancel_requested,request FROM chat_runs "
            "WHERE id=? AND parent_run_id IS NOT NULL" + db.for_update(conn), (run_id,),
        ).fetchone()
        if (not row or row["status"] not in chat_tx.ACTIVE or row["cancel_requested"]
                or chat_checkpoint._leg_disowned(run_id)):
            return None
        req = _stored_request(row["request"])
        agent = (req or {}).get("agent") or {}
        model = agent.pop("next_model", None)
        if model:
            req["model"] = model
            req.pop("reasoning_effort", None)
            agent.pop("meter", None)
            _save_child_model(conn, row, req)
        return model


def take_followups(run_id: str) -> list[str]:
    items, _ = child_inbox(run_id)
    return [chat_views.followup_text(item) for item in items]


def child_inbox(run_id: str, *, starting_round=False) -> tuple[list, str | None]:
    """Peek queued follow-ups. Delivery is acknowledged by save_turn_progress
    once the follow-up text is durable in provider_messages — same crash
    contract as take_child_results. Terminal queues remain durable until the
    continuation or unconsumed report commits."""
    if not run_id:
        return [], None
    row = db.fetchone(f"SELECT id,status,{chat_checkpoint.request_column()} FROM chat_runs WHERE id=?", (run_id,))
    req = _stored_request(chat_checkpoint.request_text(None, run_id, row)) if row else None
    agent = (req or {}).get("agent")
    if not isinstance(agent, dict):
        return [], None
    model = _apply_child_model(run_id) if starting_round and agent.get("next_model") else None
    pending = agent.get("pending_followups")
    if not isinstance(pending, list) or not pending:
        return [], model
    transcript = _provider_text(run_id)
    leftover = [item for item in pending if chat_views.followup_text(item) and not chat_views._followup_delivered(item, transcript)]
    if any(isinstance(item, dict) and item.get("user") and not item.get("taken") for item in leftover):
        leftover = _claim_followups(run_id, transcript)
    return leftover, model


def _claim_followups(run_id: str, transcript: str) -> list:
    """The undelivered follow-ups, the user's marked taken under the row lock:
    cancel_followup cannot withdraw one the child is about to read."""
    with chat_tx.transaction() as conn:
        row = conn.execute("SELECT request FROM chat_runs WHERE id=?" + db.for_update(conn), (run_id,)).fetchone()
        req = _stored_request(row["request"]) if row else None
        agent = req.get("agent") if req and isinstance(req.get("agent"), dict) else {}
        pending = agent.get("pending_followups")
        if not isinstance(pending, list):
            return []
        leftover = [item for item in pending if chat_views.followup_text(item) and not chat_views._followup_delivered(item, transcript)]
        for item in leftover:
            if isinstance(item, dict) and item.get("user"):
                item["taken"] = True
        conn.execute("UPDATE chat_runs SET request=?,updated_at=? WHERE id=?", (chat_tx.dumps(req), db.now(), run_id))
    return leftover


def cancel_followup(user_id: int, run_id: str, followup_id: str) -> None:
    """Withdraw a message the user typed into a subagent's view, before the
    subagent reads it."""
    from . import chats

    with chat_tx.transaction() as conn:
        row = conn.execute("SELECT status,thread_id,parent_run_id,request FROM chat_runs WHERE id=? AND user_id=?" + db.for_update(conn),
                           (run_id, user_id)).fetchone()
        if row is None or not row["parent_run_id"]:
            raise chats.ChatValidationError("subagent not found", 404)
        req = _stored_request(row["request"])
        agent = req.get("agent") if req and isinstance(req.get("agent"), dict) else {}
        pending = agent.get("pending_followups")
        item = next((item for item in pending if isinstance(item, dict) and item.get("user") and item.get("id") == followup_id),
                    None) if isinstance(pending, list) else None
        if item is None or item.get("taken"):
            raise chats.ChatValidationError("This message was already delivered or removed.", 409)
        pending.remove(item)
        conn.execute("UPDATE chat_runs SET request=?,updated_at=? WHERE id=?", (chat_tx.dumps(req), db.now(), run_id))
        chat_tx.event(conn, user_id, "agent.followup", row["thread_id"],
                      {"run_id": run_id, "child_id": run_id, "status": row["status"]})


def continue_child_with_followups(run_id: str, followups: list, *, by_user: bool = False) -> bool:
    from . import chats
    from .chat_recovery import _check_resume_admission

    # Requeued, it generates again. Over capacity a worker reports the
    # follow-ups instead; a user gets the actual admission failure.
    target = db.fetchone("SELECT user_id,thread_id FROM chat_runs WHERE id=?", (run_id,))
    if not target or chat_admission.in_progress(target["user_id"], run_id):
        return False
    with (chat_admission.threads.thread(target["thread_id"]),
          chat_admission.reserve(target["user_id"], run_id, child=True) as refusal):
        # An ancestor may have moved to another root since the first read.
        row = db.fetchone("SELECT id,user_id,parent_run_id,root_run_id FROM chat_runs WHERE id=?", (run_id,))
        if row is None or not row["parent_run_id"]:
            return False
        try:
            _check_resume_admission(row, row["user_id"], True, refusal)
        except chats.ChatValidationError:
            if by_user:
                raise
            return False
        return _continue_child_with_followups(run_id, followups, by_user=by_user)


def _continue_child_with_followups(run_id: str, followups: list, *, by_user: bool = False) -> bool:
    """Seamlessly continue a just-completed child that still has queued parent follow-ups.

    Same mechanism as the runtime's live drain (chat_runtime take_followups):
    the follow-ups become one new user message on the sealed provider
    transcript and the SAME run id is re-queued, so the child keeps working
    instead of reporting 'unconsumed follow-up' to the parent. The run row is
    terminal when called (post-finish); the durable queue is consumed in the
    same transaction that commits the continuation.

    by_user: the user messaged a finished child from its view. Any terminal
    child continues, and the user's intent lifts a thread Stop like a resume.
    """
    texts = [chat_views.followup_text(t) for t in (followups or []) if chat_views.followup_text(t)]
    if not texts:
        return False
    with chat_tx.transaction() as conn:
        row = conn.execute(
            """SELECT id,status,cancel_requested,user_id,thread_id,parent_run_id,request,provider_messages,
                      message,message_id,display_legs FROM chat_runs WHERE id=?""", (run_id,)
        ).fetchone()
        if (
            row is None
            or row["status"] not in (chat_tx.TERMINAL if by_user else ("completed",))
            or (row["cancel_requested"] and not by_user)
            or not row["parent_run_id"]
        ):
            return False
        req = _stored_request(row["request"])
        if req is None:
            return False
        agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        if not by_user and chat_run_state.automatic_stop_guard(
            conn, row["user_id"], row["thread_id"], parent_run_id=row["parent_run_id"],
            resumed_at=str(agent.get("user_resumed_at") or ""),
        ):
            return False
        pending = agent.get("pending_followups")
        undelivered = []
        if isinstance(pending, list):
            undelivered = [t for t in pending
                           if chat_views.followup_text(t) and not chat_views._followup_delivered(t, row["provider_messages"] or "")]
            if by_user:
                # Still queued when the child finished: they ride along.
                texts = [*(chat_views.followup_text(t) for t in undelivered), *texts]
            elif not undelivered:
                # The queued follow-ups were already delivered into the sealed
                # transcript (or the queue is gone): nothing to continue with.
                return False
        messages = None
        raw_pm = row["provider_messages"] or ""
        if raw_pm:
            try:
                parsed = json.loads(raw_pm)
            except (json.JSONDecodeError, TypeError, ValueError):
                parsed = None
            if isinstance(parsed, list) and parsed:
                messages = [m for m in parsed if isinstance(m, dict)]
        if not messages:
            seed = req.get("messages")
            if isinstance(seed, list) and seed:
                messages = [m for m in seed if isinstance(m, dict)]
        if not messages:
            return False
        from . import chats

        try:
            finished_message = json.loads(row["message"] or "{}")
        except (json.JSONDecodeError, TypeError):
            finished_message = {}
        # The continuation starts a fresh message and display seed: this
        # leg's view is frozen first.
        display_legs = chat_views.freeze_child_display({
            "id": row["id"], "message_id": row["message_id"], "status": row["status"], "request": req,
            "message": finished_message if isinstance(finished_message, dict) else {},
            "provider_messages": row["provider_messages"], "display_legs": row["display_legs"]})
        # A user can reopen a finished child long after its last report
        # (including earlier carried reports) was acknowledged.
        if agent.get("wake_sent"):
            agent.pop("carried_report", None)
        else:
            prior = chat_views.child_writeup({"id": row["id"], "status": row["status"],
                                   "message": finished_message if isinstance(finished_message, dict) else {},
                                   "request": req}, conn)
            if prior:
                agent["carried_report"] = prior
        # The continuation starts a fresh message; bank this leg's work time.
        agent["work_ms_before"] = chat_run_state.row_work_ms(row)
        agent["prior_counts"] = chat_run_state.prior_agent_counts(agent, finished_message)
        sealed = chat_run_state.seal_provider_messages(messages)
        from .chat_generation import inbox

        sealed = [*sealed, inbox.followup_message(texts, chat_views.followup_files([*undelivered, *followups]))]
        req["messages"] = sealed
        req["display_seed"] = sealed[-1:]
        req["display_seed_users"] = _seed_users(sealed)
        agent["pending_followups"] = []
        agent["unconsumed_followups"] = []
        agent.pop("followup_marks", None)
        agent["background"] = True
        agent["followup_continuation"] = True
        if by_user:
            agent["user_resumed_at"] = chat_run_state.intent_time(conn, row["user_id"], row["thread_id"])
        # The sealed provider transcript (tool calls and results) replays as-is;
        # a fresh spawn's seed was sanitized, but this one must not be.
        agent["skip_sanitize"] = True
        agent["delivery_generation"] = uuid4().hex
        agent["wake_sent"] = False
        agent["wake_attempts"] = 0
        req["agent"] = agent
        req = chat_images.store_request(conn, row["thread_id"], row["user_id"], req)
        sealed = req["messages"]
        assistant = chats.parse_messages(
            [{
                "id": row["message_id"],
                "role": "assistant",
                "content": "",
                "tools": [],
                "segments": [],
                "model": req.get("model") or "",
            }],
            strict=True,
        )[0]
        updated = conn.execute(
            f"""UPDATE chat_runs SET status='queued', request=?, message=?, activity=NULL, {db.set_provider_sql(conn)},
               display_legs=?, cancel_requested=0, cancel_requested_at='', updated_at=? WHERE id=? AND status=?""",
            (chat_tx.dumps(req), chat_tx.dumps(assistant), chat_tx.dumps(sealed), chat_tx.dumps(display_legs),
             db.now(), run_id, row["status"]),
        )
        if updated.rowcount == 0:
            return False
        chat_tx.event(
            conn,
            row["user_id"],
            "agent.resumed",
            row["thread_id"],
            {
                "run_id": row["id"],
                "message_id": row["message_id"],
                "status": "queued",
                "child_id": row["id"],
                "parent_run_id": row["parent_run_id"],
                "reason": "followup",
            },
        )
        chat_tx.thread_event(conn, row["user_id"], row["thread_id"])
    return True


def _seed_users(seed: list) -> int:
    """User rows of a new leg's provider seed its display seed stands for:
    those after the latest handoff, as the child's view counts them."""
    cut = chat_views.handoff_display_cut(seed) or 0
    return sum(1 for m in seed[cut:] if isinstance(m, dict) and m.get("role") == "user")


def flag_unconsumed_followups(run_id: str, followups: list) -> None:
    """Mark a terminal child with follow-ups it never consumed, so the wake
    envelope reports them (the parent may continue it with task_id)."""
    texts = [chat_views.followup_text(t) for t in (followups or []) if chat_views.followup_text(t)]
    if not texts:
        return
    from . import chats

    note = (
        "Unconsumed parent follow-up" + ("s" if len(texts) > 1 else "")
        + ":\n" + "\n\n".join(texts)
    )
    with chat_tx.transaction() as conn:
        row = conn.execute(
            "SELECT id,user_id,thread_id,message_id,message,request,status FROM chat_runs WHERE id=?",
            (run_id,),
        ).fetchone()
        if row is None or row["status"] not in chat_tx.TERMINAL:
            return
        message = _stored_request(row["message"])
        if message is None:
            logger.warning("Child %s message is unreadable; unconsumed follow-ups not recorded", run_id)
            return
        segments = message.get("segments") if isinstance(message.get("segments"), list) else []
        segments = [*segments, {"type": "content", "text": "\n\n" + note}]
        message["segments"] = segments
        message["content"] = ((str(message.get("content") or "").strip() + "\n\n" + note).strip())[: chats.ASSISTANT_CONTENT_MAX]
        req = _stored_request(row["request"])
        if req is None:
            return
        agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        agent["background"] = True
        # Stopped/failed writeups ignore message content; keep the list where
        # child_writeup reports it for every terminal status.
        agent["unconsumed_followups"] = texts[:8]
        agent["pending_followups"] = []
        req["agent"] = agent
        conn.execute(
            "UPDATE chat_runs SET message=?,request=?,updated_at=? WHERE id=?",
            (chat_tx.dumps(message), chat_tx.dumps(req), db.now(), run_id),
        )
        chat_tx.event(
            conn,
            row["user_id"],
            "agent.progress",
            row["thread_id"],
            {"run_id": row["id"], "message_id": row["message_id"], "message": message},
        )


def settle_abandoned_followups(run_id: str) -> None:
    """Report follow-ups an abandoned child never consumed.

    Only the abandon paths call this (abort/reap/force-terminal): no live
    finalizer will run for them, so the queue would otherwise sit unread
    forever while the parent was told "delivered". child_writeup prints
    agent.unconsumed_followups, and forcing background/wake_sent hands that
    report to the wake sweep.
    """
    try:
        with chat_tx.transaction() as conn:
            _settle_child_followups(conn, run_id)
    except Exception:
        logger.exception("Failed to settle follow-ups for abandoned run %s", run_id)


def _in_transcript(conn, needles) -> tuple[str, tuple]:
    """SELECT columns d0, d1, ... (and their args) telling whether the stored
    provider transcript holds each needle, without reading it. Base and tail
    apart, as followup_display_deliveries: no marker straddles the split."""
    split = db.provider_split(conn)
    columns, args = [], []
    for index, needle in enumerate(needles):
        if split:
            columns.append(f"(INSTR(provider_base,?) OR INSTR(provider_tail,?)) AS d{index}")
            args += [needle, needle]
        else:
            columns.append(f"INSTR(provider_messages,?) AS d{index}")
            args.append(needle)
    return ",".join(columns), tuple(args)


def _settle_child_followups(conn, run_id: str) -> None:
    row = conn.execute(
        "SELECT id,parent_run_id,status,request FROM chat_runs WHERE id=?",
        (run_id,),
    ).fetchone()
    if row is None or not row["parent_run_id"] or row["status"] not in chat_tx.TERMINAL:
        return
    try:
        req = json.loads(row["request"] or "{}")
    except (json.JSONDecodeError, TypeError):
        return
    if not isinstance(req, dict):
        return
    agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
    pending = agent.get("pending_followups")
    if not isinstance(pending, list) or not pending:
        return
    queued = [item for item in pending if chat_views.followup_text(item)]
    delivered = set()
    if queued:
        columns, args = _in_transcript(conn, [chat_views._followup_needle(item) for item in queued])
        found = conn.execute(f"SELECT {columns} FROM chat_runs WHERE id=?", (*args, run_id)).fetchone()
        delivered = {index for index in range(len(queued)) if found is not None and found[f"d{index}"]}
    texts = [chat_views.followup_text(item) for index, item in enumerate(queued) if index not in delivered]
    reported = [str(t) for t in (agent.get("unconsumed_followups") or []) if str(t).strip()]
    for text in texts:
        if text not in reported:
            reported.append(text)
    agent["unconsumed_followups"] = reported[:8]
    agent["pending_followups"] = []
    agent["background"] = True
    agent["wake_sent"] = False
    req["agent"] = agent
    conn.execute(
        "UPDATE chat_runs SET request=?,updated_at=? WHERE id=?",
        (chat_tx.dumps(req), db.now(), run_id),
    )


STEER_FRAME_HEAD = "[Fuse] Message from the user, delivered while you were working"


def steer_envelope(steer_id: str, text: str) -> str:
    """Provider-visible framing for one mid-turn user steer (idempotent by id)."""
    return (
        f"{STEER_FRAME_HEAD} (steer:{steer_id}).\n\n"
        f"{text}\n\n"
        "This is the user's latest instruction: it may adjust, redirect, or end the "
        "current work. Weigh it against everything above and continue accordingly."
    )


def steer_message(item):
    from . import chats

    return {"role": "user", "content": chats.model_content(
        steer_envelope(item.get("id") or "", item.get("text") or ""), item.get("attachments") or []
    )}


def queue_steer(run_id: str, steer_id: str, text: str) -> bool:
    """Stage a user steer for the live run's next tool boundary.

    Per-id dedupe: a retried steer POST (same command_id/steer id) never stacks
    a second copy — neither against the pending list nor against an envelope
    already delivered into the provider transcript. Overflow is rejected so an
    instruction can never be silently dropped.
    """
    if not run_id or not steer_id or not str(text or "").strip():
        return False
    with chat_tx.transaction() as conn:
        columns, args = _in_transcript(conn, [chat_tx._json_needle(f"(steer:{steer_id})")])
        row = conn.execute(
            f"SELECT id,status,request,cancel_requested,{columns} FROM chat_runs WHERE id=?", (*args, run_id)
        ).fetchone()
        if row is None or row["status"] not in chat_tx.ACTIVE or row["cancel_requested"]:
            return False
        req = _stored_request(row["request"])
        if req is None:
            return False
        agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        if agent.get("steer_closed"):
            return False
        pending = agent.get("pending_steers")
        if not isinstance(pending, list):
            pending = []
        if any(isinstance(item, dict) and item.get("id") == steer_id for item in pending):
            return True
        if row["d0"]:
            # Already delivered in an earlier round; idempotent no-op.
            return True
        from . import chats as chats_mod

        if len(pending) >= 8:
            raise chats_mod.ChatValidationError(
                "too many pending messages for this turn; wait for one to be delivered", 429
            )
        pending.append({"id": str(steer_id), "text": str(text)[: chats_mod.CONTENT_MAX]})
        agent["pending_steers"] = pending
        req["agent"] = agent
        conn.execute(
            "UPDATE chat_runs SET request=?,updated_at=? WHERE id=?",
            (chat_tx.dumps(req), db.now(), run_id),
        )
    run_inbox.arrived(run_id, f"steer:{steer_id}")
    return True


def take_steers(run_id: str) -> list[dict]:
    """Peek staged steers for injection at the next tool boundary.

    Non-destructive: entries are cleared by save_turn_progress in the same
    transaction that persists the injected envelope, closing the crash window
    between consumption and durable delivery.
    """
    if not run_id:
        return []
    row = db.fetchone(f"SELECT id,status,{chat_checkpoint.request_column()} FROM chat_runs WHERE id=?", (run_id,))
    if row is None or row["status"] not in chat_tx.ACTIVE:
        return []
    try:
        req = json.loads(chat_checkpoint.request_text(None, run_id, row) or "{}")
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(req, dict):
        return []
    agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
    pending = agent.get("pending_steers")
    if not isinstance(pending, list) or not pending:
        return []
    transcript = _provider_text(run_id)
    out = []
    for item in pending:
        if isinstance(item, dict) and (str(item.get("text") or "").strip() or item.get("attachments")):
            if chat_tx._json_needle(f"(steer:{item.get('id')})") not in transcript:
                out.append({"id": str(item.get("id") or ""), "text": str(item.get("text") or ""),
                            **({"attachments": item["attachments"]} if item.get("attachments") else {})})
    return out


def close_steer_window(run_id):
    """Close acceptance atomically with the final pending-message check."""
    with chat_tx.transaction() as conn:
        row = conn.execute("SELECT request,status FROM chat_runs WHERE id=?", (run_id,)).fetchone()
        if row is None or row["status"] not in chat_tx.ACTIVE:
            return True
        request = _stored_request(row["request"])
        if request is None:
            return True  # take_steers reads nothing from an unreadable row
        agent = request.get("agent") if isinstance(request.get("agent"), dict) else {}
        if agent.get("pending_steers"):
            return False
        agent["steer_closed"] = True
        request["agent"] = agent
        conn.execute("UPDATE chat_runs SET request=? WHERE id=?", (chat_tx.dumps(request), run_id))
        return True


def steer_display_deliveries(run_id):
    """Unsealed deliveries, including recovery after persistence but before flush."""
    row = db.fetchone(f"SELECT {chat_checkpoint.request_column()} FROM chat_runs WHERE id=?", (run_id,))
    if row is None:
        return []
    request = _stored_request(chat_checkpoint.request_text(None, run_id, row)) or {}
    agent = request.get("agent") if isinstance(request.get("agent"), dict) else {}
    awaiting = [part["steer_id"] for part in agent.get("display_parts") or []
                if isinstance(part, dict) and part.get("awaiting_delivery") and part.get("steer_id")]
    if not awaiting:
        return []  # checked every round: skip the transcript read
    transcript = _provider_text(run_id)
    return [ident for ident in awaiting if chat_tx._json_needle(f"(steer:{ident})") in transcript]


def seal_steer_display(run_id, steer_ids):
    """Called by the worker after flushing pre-delivery output, before new tokens."""
    ids = list(dict.fromkeys(steer_ids))
    with chat_tx.transaction() as conn:
        columns, args = _in_transcript(conn, [chat_tx._json_needle(f"(steer:{ident})") for ident in ids])
        row = conn.execute(f"SELECT request,status{',' + columns if columns else ''} FROM chat_runs WHERE id=?",
                           (*args, run_id)).fetchone()
        if row is None or row["status"] not in chat_tx.ACTIVE:
            return
        request = _stored_request(row["request"])
        if request is None:
            logger.warning("Run %s request is unreadable; steer display not sealed", run_id)
            return
        delivered = {ident for index, ident in enumerate(ids) if row[f"d{index}"]}
        agent = request.get("agent") if isinstance(request.get("agent"), dict) else {}
        end = None
        for part in agent.get("display_parts") or []:
            if not isinstance(part, dict):
                continue
            if part.get("steer_id") in delivered:
                part["awaiting_delivery"] = False
                end = part["end"]
        conn.execute("UPDATE chat_runs SET request=? WHERE id=?", (chat_tx.dumps(request), run_id))
        return end


def mark_followup_display(run_id, followup_ids, message):
    """Record where in the live leg delivered parent follow-ups landed.

    Called by the worker after flushing pre-delivery output, before new tokens."""
    if not followup_ids:
        return
    with chat_tx.transaction() as conn:
        row = conn.execute("SELECT request,status,user_id,thread_id FROM chat_runs WHERE id=?", (run_id,)).fetchone()
        if row is None or row["status"] not in chat_tx.ACTIVE:
            return
        request = _stored_request(row["request"])
        if request is None:
            logger.warning("Run %s request is unreadable; follow-up display not marked", run_id)
            return
        agent = request.get("agent") if isinstance(request.get("agent"), dict) else {}
        request["agent"] = agent
        marked = {
            ident
            for part in agent.get("followup_marks") or []
            if isinstance(part, dict)
            for ident in part.get("ids") or []
        }
        ids = [str(item) for item in followup_ids if str(item) not in marked]
        if not ids:
            return
        agent.setdefault("followup_marks", []).append(
            {"ids": ids, "end": chat_views._display_mark(message)})
        conn.execute("UPDATE chat_runs SET request=? WHERE id=?", (chat_tx.dumps(request), run_id))
        # Progress patches do not refresh history rows or the live-leg split.
        chat_tx.event(
            conn,
            row["user_id"],
            "agent.followup",
            row["thread_id"],
            {"run_id": run_id, "child_id": run_id, "status": row["status"]},
        )


def followup_display_deliveries(run_id: str) -> list[str]:
    """Follow-up envelopes durable in provider_messages but not yet covered by
    a display mark — the recovery twin of steer_display_deliveries: a crash or
    a lost followup.delivered frame between envelope persistence and the mark
    write would otherwise leave that leg permanently in the old render order."""
    if not run_id:
        return []
    # Checked every round of every subagent: read the transcript only when it
    # holds a follow-up envelope at all.
    # Base and tail apart, not their virtual concat: the split falls between
    # JSON rows, so a marker never straddles it.
    envelopes = ("(INSTR(provider_base,'(followup:') OR INSTR(provider_tail,'(followup:'))" if db.provider_split()
                 else "INSTR(provider_messages,'(followup:')")
    row = db.fetchone(f"SELECT {chat_checkpoint.request_column()},{envelopes} AS envelopes FROM chat_runs WHERE id=?", (run_id,))
    if row is None or not row["envelopes"]:
        return []
    try:
        req = json.loads(chat_checkpoint.request_text(None, run_id, row) or "{}")
    except (json.JSONDecodeError, TypeError):
        req = {}
    if not isinstance(req, dict):
        req = {}
    agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
    marked = {
        ident
        for part in agent.get("followup_marks") or []
        if isinstance(part, dict)
        for ident in part.get("ids") or []
    }
    seed = req.get("display_seed") if isinstance(req.get("display_seed"), list) else []
    # User rows already covered by the seed belong to earlier legs, whose
    # marks were cleared on requeue; only current-leg envelopes recover.
    skip_users = req["display_seed_users"] if isinstance(req.get("display_seed_users"), int) else sum(
        1 for m in seed if isinstance(m, dict) and m.get("role") == "user")
    raw_pm = _provider_text(run_id)
    transcript = []
    if isinstance(raw_pm, str) and raw_pm.strip():
        try:
            parsed = json.loads(raw_pm)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, list):
            transcript = parsed[chat_views.handoff_display_cut(parsed) or 0:]
    ids: list[str] = []
    for item in transcript:
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        if skip_users:
            skip_users -= 1
            continue
        text = chat_views._provider_text(item.get("content"))
        if not text.lstrip().startswith((chat_views.FOLLOWUP_FRAME_HEAD, chat_views.USER_FRAME_HEAD)):
            continue
        ids.extend(re.findall(r"\(followup:([0-9a-f]{1,32})\)", text))
    return [ident for ident in ids if ident not in marked]


def refund_spawn(parent_run_id: str) -> None:
    """Roll back spawns_used when a child row was created but its worker never
    started, so failed starts cannot burn the per-agent spawn cap."""
    if not parent_run_id:
        return
    with chat_tx.transaction() as conn:
        row = conn.execute("SELECT id,request FROM chat_runs WHERE id=?", (parent_run_id,)).fetchone()
        if row is None:
            return
        try:
            req = json.loads(row["request"] or "{}")
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(req, dict):
            return
        agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        used = int(agent.get("spawns_used") or 0)
        if used <= 0:
            return
        agent["spawns_used"] = used - 1
        req["agent"] = agent
        conn.execute("UPDATE chat_runs SET request=? WHERE id=?", (chat_tx.dumps(req), parent_run_id))


def live_work_line(user_id: int, thread_id, run_id: str = "") -> str:
    """A compaction handoff's line on the subagents and background commands the
    agent still has running ("" when none): the summary may lose them, and the
    model would start them again. run_id: the subagent's, "" for the main agent."""
    from . import command_jobs

    if not thread_id:
        return ""
    items = [f'subagent {row["id"]} "{row["description"]}"' for row in chat_run_state.list_thread_agents(user_id, thread_id)
             if row["status"] in chat_tx.ACTIVE and (row["parent_run_id"] == run_id if run_id else row["depth"] <= 1)]
    items += [f'{"monitor" if job.get("kind") == "monitor" else "command"} {job["id"]} "{job.get("description") or job["command"]}"'
              for job in command_jobs.list_thread_jobs(user_id, int(thread_id)) if (job["agent_run_id"] or "") == run_id]
    if not items:
        return ""
    return ("- Background work you started is still running: " + "; ".join(" ".join(item.split()) for item in items)
            + ". Each result is delivered to you when it finishes: do not start this work again or poll for it. When nothing "
            "else is left to do, say what you are waiting for and end your turn.")


def mark_child_background(run_id: str) -> None:
    """Promote a foreground child to background after the parent await budget."""
    if not run_id:
        return
    with chat_tx.transaction() as conn:
        row = conn.execute("SELECT request FROM chat_runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            return
        try:
            req = json.loads(row["request"] or "{}")
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(req, dict):
            return
        agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        agent["background"] = True
        req["agent"] = agent
        conn.execute("UPDATE chat_runs SET request=?,updated_at=? WHERE id=?", (chat_tx.dumps(req), db.now(), run_id))


def mark_child_background_if_pending(run_id: str) -> bool:
    """Promote a terminal child to background only when it still has undelivered
    follow-ups, so the wake path reports them instead of dropping them."""
    if not run_id:
        return False
    with chat_tx.transaction() as conn:
        row = conn.execute("SELECT request FROM chat_runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            return False
        try:
            req = json.loads(row["request"] or "{}")
        except (json.JSONDecodeError, TypeError):
            return False
        if not isinstance(req, dict):
            return False
        agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        pending = agent.get("pending_followups")
        if not isinstance(pending, list) or not any(chat_views.followup_text(t) for t in pending):
            return False
        agent["background"] = True
        req["agent"] = agent
        conn.execute("UPDATE chat_runs SET request=?,updated_at=? WHERE id=?", (chat_tx.dumps(req), db.now(), run_id))
        return True


def purge_orphan_subagents(conn, user_id: int, thread_id: int, kept_messages, *, rows=None):
    """Delete subagent runs whose spawn evidence was rewound/edited away.

    A child run survives only if a kept message still references it via a
    spawn trace, or if its parent chain reaches such a child. Root runs whose
    assistant message is gone go with their whole tree. A missing trace is
    evidence only when the message could have held it: a reply at the trace
    cap dropped the traces after it, so its children stay. Runs still active
    or owing the thread a report, and the parent chain above them, are never
    deleted. A compacted reply dropped the traces before its compaction, so
    its children stay too. Returns deleted ids.
    """
    kept_msg_ids = {
        str(m.get("id"))
        for m in (kept_messages or [])
        if isinstance(m, dict) and m.get("id")
    }
    kept_children = {
        str(t.get("child_id"))
        for m in (kept_messages or [])
        if isinstance(m, dict)
        for t in (m.get("tools") or [])
        if isinstance(t, dict) and t.get("name") == "spawn_subagent" and t.get("child_id")
    }
    capped_msg_ids = {
        str(m.get("id"))
        for m in (kept_messages or [])
        if isinstance(m, dict) and m.get("id") and (
            len(m.get("tools") or []) >= chat_schema.TOOL_TRACE_MAX
            or any(isinstance(p, dict) and p.get("type") == "marker" and p.get("kind") == "compaction"
                   for p in m.get("segments") or [])
        )
    }
    # wake_pending (generated): a finished background child whose report is
    # not delivered yet.
    if rows is None:
        rows = conn.execute(
            "SELECT id, parent_run_id, message_id, status, wake_pending FROM chat_runs WHERE user_id=? AND thread_id=?",
            (user_id, thread_id),
        ).fetchall()
    by_id = {r["id"]: r for r in rows}
    roots = [r for r in rows if not r["parent_run_id"]]
    children = [r for r in rows if r["parent_run_id"]]
    by_parent: dict[str, list] = {}
    for item in children:
        by_parent.setdefault(item["parent_run_id"], []).append(item)
    doomed = {r["id"] for r in roots if r["message_id"] not in kept_msg_ids}
    capped_roots = {r["id"] for r in roots if r["message_id"] in capped_msg_ids}
    keep = {r["id"] for r in children if r["id"] in kept_children or r["parent_run_id"] in capped_roots}
    frontier = list(keep)
    while frontier:
        current = frontier.pop()
        for child in by_parent.get(current, []):
            if child["id"] not in keep:
                keep.add(child["id"])
                frontier.append(child["id"])
    doomed.update(r["id"] for r in children if r["id"] not in keep)
    if not doomed:
        return []
    # Never delete a run a worker may still own (callers already block
    # message replacement while any thread run is active, but keep the
    # invariant local) or a report the thread has not received, nor any run
    # above one: deleting a parent takes its children with it.
    protected = set()
    for r in rows:
        current = r if r["status"] in chat_tx.ACTIVE or r["wake_pending"] else None
        while current is not None and current["id"] not in protected:
            protected.add(current["id"])
            current = by_id.get(current["parent_run_id"]) if current["parent_run_id"] else None
    doomed -= protected
    if not doomed:
        return []
    removed_children = {r["id"] for r in children if r["id"] in doomed}
    if removed_children:
        from . import command_jobs

        command_jobs.purge_child_jobs(conn, user_id, thread_id, removed_children)
    placeholders = ",".join("?" * len(doomed))
    conn.execute(
        f"DELETE FROM chat_runs WHERE user_id=? AND id IN ({placeholders})",
        (user_id, *doomed),
    )
    return sorted(doomed)


def resolve_child_run(user_id, token: str, *, thread_id=None, parent_run_id: str | None = None):
    """Resolve a subagent id from a uuid, prefix, description, or spawn tool-call id.
    The run comes without its provider transcript."""
    raw = str(token or "").strip()
    if not raw:
        return None
    if thread_id is None and parent_run_id:
        parent = chat_views.get_run(user_id, parent_run_id, transcript=False)
        if parent:
            thread_id = parent.get("thread_id")
    pk = thread_id
    if pk is not None:
        try:
            from . import chats

            resolved = chats.resolve_thread_pk(user_id, pk)
            if resolved is not None:
                pk = resolved
        except Exception:
            pass
    hit = chat_views.get_run(user_id, raw, transcript=False)
    if hit and hit.get("parent_run_id"):
        if pk is None or int(hit.get("thread_id") or 0) == int(pk):
            return hit
        return None
    if pk is None:
        return None
    if len(raw) >= 8:
        matches = db.fetchall(
            "SELECT id FROM chat_runs WHERE user_id=? AND thread_id=? AND parent_run_id IS NOT NULL"
            " AND LEFT(id, ?) = ? LIMIT 2", (user_id, pk, len(raw), raw),
        )
        if len(matches) > 1:
            raise ValueError("Ambiguous subagent id prefix; use a longer prefix or the full id.")
        if matches:
            return chat_views.get_run(user_id, matches[0]["id"], transcript=False)
    rows = db.fetchall(
        """SELECT id, CASE WHEN json_valid(request) THEN json_extract(request, '$.agent.description') END AS description
           FROM chat_runs WHERE user_id=? AND thread_id=? AND parent_run_id IS NOT NULL
           ORDER BY created_at DESC, id DESC""",
        (user_id, pk),
    )
    needle = raw.lower()
    # Description fallback must be an exact, unique match: substring matching
    # resolves vague tokens (kill/get_output) to an arbitrary recent child.
    exact = []
    for row in rows:
        desc = str(row["description"] or "").strip().lower()
        if desc and desc == needle:
            exact.append(row)
    if len(exact) == 1:
        return chat_views.get_run(user_id, exact[0]["id"], transcript=False)
    if parent_run_id:
        parent = chat_views.get_run(user_id, parent_run_id, transcript=False)
        tools = ((parent or {}).get("message") or {}).get("tools") if parent else None
        for tool in tools or []:
            if not isinstance(tool, dict) or tool.get("name") != "spawn_subagent":
                continue
            if str(tool.get("id") or "") != raw:
                continue
            cid = str(tool.get("child_id") or "")
            if cid:
                hit = chat_views.get_run(user_id, cid, transcript=False)
                if hit:
                    return hit
    return None


_child_admission_lock = chat_admission._budget_lock
ADMISSION_ATTEMPTS = 3


def _same_host_id(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        return int(a) == int(b)
    except (TypeError, ValueError):
        return False


def _child_host(host_id, resume_host_id, parent_agent: dict):
    if host_id is not None:
        return host_id
    if resume_host_id is not None:
        return resume_host_id
    return parent_agent.get("bound_host_id")


def _child_cwd(cwd: str, host_id, resume_host_id, resume_cwd: str, parent_agent: dict) -> str:
    """A folder only means something on its own host: fall back to the resumed
    session's or the parent's cwd only when the child runs on that host."""
    if cwd:
        return cwd
    effective = _child_host(host_id, resume_host_id, parent_agent)
    if resume_cwd and _same_host_id(effective, resume_host_id):
        return resume_cwd
    if _same_host_id(effective, parent_agent.get("bound_host_id")):
        return str(parent_agent.get("bound_cwd") or "")
    return ""


def start_child_run(**kwargs):
    for attempt in range(1, ADMISSION_ATTEMPTS + 1):
        try:
            return _start_child_run(**kwargs)
        except Exception as exc:
            # The parent's row lock and the new run's insert can lose a
            # deadlock to a concurrent run write (1213) or time out a lock
            # wait (1205). The whole admission rolled back, so run it
            # again rather than failing the spawn as "Tool failed."
            if attempt == ADMISSION_ATTEMPTS or not is_lock_conflict(exc):
                raise
            logger.warning("Subagent admission hit lock contention; retrying (attempt %d)", attempt)
            time.sleep(random.uniform(0.02, 0.1) * attempt)


def _move_descendants(conn, user_id, thread_id, run_id, root, depth):
    """Finished descendants may be continued from their panels later.
    Keep the indexed cancellation tree and their saved sessions together."""
    frontier = [run_id]
    seen = {run_id}
    while frontier:
        depth += 1
        rows = conn.execute(
            f"SELECT id,status,request FROM chat_runs WHERE parent_run_id IN ({','.join('?' for _ in frontier)})"
            " AND user_id=? AND thread_id=?", (*frontier, user_id, thread_id),
        ).fetchall()
        frontier = []
        for row in rows:
            if row["id"] in seen:
                raise SpawnCapError("Cannot reparent a cyclic subagent tree.")
            seen.add(row["id"])
            if row["status"] in chat_tx.ACTIVE:
                raise SpawnCapError("Cannot reparent a subagent while its descendants are active.")
            req = _stored_request(row["request"])
            if req is None or not isinstance(req.get("agent"), dict):
                raise SpawnCapError("Cannot reparent a subagent with unreadable descendants.")
            req["agent"].update(root_run_id=root, depth=depth)
            conn.execute("UPDATE chat_runs SET root_run_id=?,agent_depth=?,request=? WHERE id=?",
                         (root, depth, chat_tx.dumps(req), row["id"]))
            frontier.append(row["id"])


def _start_child_run(
    *,
    user_id: int,
    thread_id: int,
    parent_run_id: str,
    prompt: str,
    description: str,
    subagent_type: str = "",
    host_id=None,
    cwd: str = "",
    model: str = "",
    depth: int = 1,
    remaining_seconds: float = chat_run_state.DEFAULT_REMAINING_SECONDS,
    resume_from_id: str | None = None,
    permission_mode: str = "project",
    max_completions: int = 0,
    allow_nested_spawn: bool = False,
    background: bool = False,
    auto: bool = False,
    scheduled: bool = False,
):
    from . import chats
    from .agent_catalog import default_loaded_for_child, sanitize_loaded
    from .chat_tools import with_code_setting

    prompt = chats._text(prompt, "prompt", chats.CONTENT_MAX)
    description = chats._legacy_text(description, 200) or "subagent"
    kind = subagent_type if subagent_type in ("general-purpose", "explore", "plan") else "general-purpose"
    thread_id = chats.resolve_thread_pk(user_id, thread_id)
    if thread_id is None:
        raise SpawnCapError("chat not found")
    child_id = str(resume_from_id or uuid4())
    if resume_from_id and chat_admission.in_progress(user_id, child_id):
        raise SpawnCapError("resume_from is already being continued.")
    with (chat_admission.threads.thread(thread_id), chat_admission.reserve(user_id, child_id, child=True) as refusal,
          chat_tx.transaction() as conn):
        parent = conn.execute(
            """SELECT id,status,thread_id,cancel_requested,root_run_id,agent_depth,request
               FROM chat_runs WHERE id=? AND user_id=?""",
            (parent_run_id, user_id),
        ).fetchone()
        if parent is None or parent["status"] not in chat_tx.ACTIVE:
            raise SpawnCapError("parent run is not active")
        if parent["thread_id"] != thread_id or parent["cancel_requested"]:
            raise SpawnCapError("parent run is not active in this session")
        root = parent["root_run_id"] or parent["id"]
        effective_max = 3 if allow_nested_spawn else 1
        n_live_tree = conn.execute(
            """SELECT COUNT(*) FROM chat_runs
               WHERE root_run_id=? AND id != ? AND status IN ('queued','running')""",
            (root, root),
        ).fetchone()[0]
        if n_live_tree >= LIVE_TREE_CHILDREN:
            raise SpawnCapError(f"tree already has {LIVE_TREE_CHILDREN} live children.")
        if refusal:
            raise SpawnCapError(refusal.detail)
        parent_depth = int(parent["agent_depth"] or 0)
        depth = parent_depth + 1
        if parent_depth >= effective_max:
            raise SpawnCapError("max depth reached.")
        if depth > effective_max:
            raise SpawnCapError("max depth reached.")
        if not allow_nested_spawn and parent_depth >= 1:
            raise SpawnCapError("nested spawn is off; only the parent may spawn.")
        req = _stored_request(parent["request"])
        if req is None:
            raise SpawnCapError("parent run state is unreadable.")
        agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        if not resume_from_id:
            used = int(agent.get("spawns_used") or 0)
            cap = PER_AGENT_PARENT if parent_depth == 0 else PER_AGENT_NESTED
            if used >= cap:
                raise SpawnCapError(f"this agent already spawned {cap} children.")
            agent["spawns_used"] = used + 1
        req["agent"] = agent
        conn.execute("UPDATE chat_runs SET request=? WHERE id=?", (chat_tx.dumps(req), parent["id"]))
        resume_messages = None
        resume_loaded: list[str] = []
        resume_host_id = None
        resume_cwd = ""
        retype = False
        if resume_from_id:
            source = conn.execute(
                """SELECT id,status,thread_id,parent_run_id,root_run_id,agent_depth,request,provider_messages,loaded_tools
                   FROM chat_runs WHERE id=? AND user_id=?""",
                (resume_from_id, user_id),
            ).fetchone()
            if source is None or source["status"] not in chat_tx.TERMINAL:
                raise SpawnCapError("resume_from is not a completed child in this session.")
            if source["parent_run_id"] is None:
                raise SpawnCapError("resume_from must be a child run.")
            ancestor = conn.execute(
                """WITH RECURSIVE ancestors(id, parent_run_id) AS (
                       SELECT id, parent_run_id FROM chat_runs WHERE id=?
                       UNION
                       SELECT r.id, r.parent_run_id FROM chat_runs r JOIN ancestors a ON r.id=a.parent_run_id
                   ) SELECT 1 FROM ancestors WHERE id=?""",
                (parent_run_id, source["id"]),
            ).fetchone()
            if ancestor:
                raise SpawnCapError("resume_from cannot be an ancestor of the parent.")
            if parent_depth >= 1:
                # A subagent continues only its own descendants, not a sibling.
                below = conn.execute(
                    """WITH RECURSIVE ancestors(id, parent_run_id) AS (
                           SELECT id, parent_run_id FROM chat_runs WHERE id=?
                           UNION
                           SELECT r.id, r.parent_run_id FROM chat_runs r JOIN ancestors a ON r.id=a.parent_run_id
                       ) SELECT 1 FROM ancestors WHERE id=? AND id<>?""",
                    (source["id"], parent_run_id, source["id"]),
                ).fetchone()
                if not below:
                    raise SpawnCapError("resume_from is not a descendant of this subagent.")
            if int(source["thread_id"] or 0) != int(thread_id):
                raise SpawnCapError("resume_from is not a completed child in this session.")
            if (source["parent_run_id"] != parent_run_id or source["root_run_id"] != root
                    or int(source["agent_depth"] or 0) != depth):
                _move_descendants(conn, user_id, thread_id, source["id"], root, depth)
            raw_pm = source["provider_messages"]
            if not raw_pm:
                try:
                    src_req = json.loads(source["request"] or "{}")
                except (json.JSONDecodeError, TypeError):
                    src_req = {}
                seed_msgs = src_req.get("messages") if isinstance(src_req, dict) else None
                if isinstance(seed_msgs, list) and seed_msgs:
                    raw_pm = json.dumps(seed_msgs)
            if not raw_pm:
                raise SpawnCapError("resume_from has no stored transcript.")
            try:
                resume_messages = json.loads(raw_pm)
            except (json.JSONDecodeError, TypeError):
                raise SpawnCapError("resume_from has no stored transcript.") from None
            if not isinstance(resume_messages, list) or not resume_messages:
                raise SpawnCapError("resume_from has no stored transcript.")
            resume_messages = [m for m in resume_messages if isinstance(m, dict)]
            if not resume_messages:
                raise SpawnCapError("resume_from has no stored transcript.")
            # Parity with restart recovery: an unanswered tool call from the
            # prior life must be sealed before the continuation runs.
            resume_messages = chat_run_state.seal_provider_messages(resume_messages)
            try:
                src_req = json.loads(source["request"] or "{}")
            except (json.JSONDecodeError, TypeError):
                src_req = {}
            src_agent = src_req.get("agent") if isinstance(src_req, dict) and isinstance(src_req.get("agent"), dict) else {}
            src_kind = str(src_agent.get("subagent_type") or "")
            parent_kind = str(agent.get("subagent_type") or "")
            if parent_kind in ("explore", "plan") and src_kind != parent_kind:
                raise SpawnCapError("Restricted subagents cannot resume an agent of a different type.")
            if parent_kind not in ("explore", "plan") and subagent_type in ("general-purpose", "explore", "plan"):
                # An unrestricted parent may re-type the session on resume
                # (e.g. promote its explore auditor to apply the fixes).
                kind = subagent_type
            elif src_kind in ("general-purpose", "explore", "plan"):
                kind = src_kind
            retype = bool(resume_from_id) and kind != src_kind
            raw_loaded = source["loaded_tools"] if "loaded_tools" in source.keys() else None
            if raw_loaded:
                try:
                    resume_loaded = json.loads(raw_loaded)
                except (json.JSONDecodeError, TypeError):
                    resume_loaded = []
            if not resume_loaded:
                resume_loaded = src_agent.get("loaded_tools") if isinstance(src_agent.get("loaded_tools"), list) else []
            if src_agent.get("bound_host_id") is not None:
                resume_host_id = src_agent.get("bound_host_id")
            resume_cwd = str(src_agent.get("bound_cwd") or "")
        # Lock the thread only after the runs. Joining it to the parent read
        # would take it before the child, opposite to a concurrent follow-up.
        thread = conn.execute("SELECT tools FROM chat_threads WHERE id=? AND user_id=?" + db.for_update(conn),
                              (thread_id, user_id)).fetchone()
        if thread is None:
            raise SpawnCapError("chat not found")
        if resume_messages:
            # OpenCode task_id: continue the prior transcript AND see the new prompt.
            seed = [*resume_messages, {"role": "user", "content": prompt}]
        else:
            seed = [{"role": "user", "content": prompt}]
        # Stored three times below (messages, display_seed, provider_messages).
        seed = chat_images.store(conn, thread_id, user_id, seed)
        if retype:
            # The persisted toolset belongs to the old kind; seed the new kind's
            # defaults instead of carrying a restricted (or unrestricted) set over.
            loaded = default_loaded_for_child(kind)
        else:
            loaded = sanitize_loaded(resume_loaded) if resume_loaded else default_loaded_for_child(kind)
        parent_agent = agent
        child_model = model or req.get("model") or ""
        # Freeze the chat's current code setting with the new leg, not the parent's older one.
        # Recovery and queued follow-ups reuse this request alongside its frozen tool schemas.
        child_tools = with_code_setting(req.get("tools") or [], chats.parse_thread_tools(thread["tools"]))
        # A subagent on its parent's model thinks as hard as its parent (the
        # user's picked effort). Another model keeps its provider default: the
        # parent's level may not exist there.
        effort = chats.parse_reasoning_effort(req.get("reasoning_effort")) if child_model == (req.get("model") or "") else None
        ts = db.now()
        if resume_from_id and resume_messages:
            # Same session id (OpenCode). Do not mint a new descendant row.
            source_row = conn.execute("SELECT id,message_id,request,message,display_legs FROM chat_runs WHERE id=?", (child_id,)).fetchone()
            message_id = source_row["message_id"] if source_row else str(uuid4())
            try:
                source_message = json.loads(source_row["message"] or "{}") if source_row else {}
            except (json.JSONDecodeError, TypeError):
                source_message = {}
            # The new leg's view starts at its prompt; the old one is frozen.
            display_legs = chat_views.freeze_child_display({
                "id": child_id, "message_id": message_id, "status": source["status"], "request": src_req,
                "message": source_message if isinstance(source_message, dict) else {},
                "provider_messages": source["provider_messages"],
                "display_legs": source_row["display_legs"] if source_row else None})
            src_followups = src_agent.get("pending_followups") if isinstance(src_agent.get("pending_followups"), list) else []
            undelivered = [item for item in src_followups if chat_views.followup_text(item)
                           and not chat_views._followup_delivered(item, source["provider_messages"] or "")]
            assistant = chats.parse_messages(
                [{"id": message_id, "role": "assistant", "content": "", "tools": [], "segments": [], "model": child_model}],
                strict=True,
            )[0]
            child_request = {
                "model": child_model,
                **({"reasoning_effort": effort} if effort else {}),
                "run_id": child_id,
                "messages": seed,
                "display_seed": seed[-1:],
                "display_seed_users": _seed_users(seed),
                "tools": child_tools,
                "thread_id": thread_id,
                "thread_context": req.get("thread_context") or "",
                "instructions": req.get("instructions") or "",
                "profile": req.get("profile") or "",
                "artifacts": req.get("artifacts", True),
                "code_mode": req.get("code_mode") or "only",
                "prompt_snapshot": src_req.get("prompt_snapshot") if not retype else None,
                "agent": {
                    "coding": True,
                    "project_session": True,
                    "depth": depth,
                    "parent_run_id": parent_run_id,
                    "root_run_id": root,
                    "run_id": child_id,
                    "bound_host_id": _child_host(host_id, resume_host_id, parent_agent),
                    "bound_cwd": _child_cwd(cwd, host_id, resume_host_id, resume_cwd, parent_agent),
                    "permission_mode": permission_mode,
                    "allow_nested_spawn": allow_nested_spawn,
                    "loaded_tools": loaded,
                    "remaining_seconds": max(30, float(remaining_seconds)),
                    "max_completions": max_completions,
                    "spawns_used": 0,
                    "skip_sanitize": True,
                    "subagent_type": kind,
                    "description": description,
                    "background": bool(background),
                    "wake_sent": False,
                    "wake_attempts": 0,
                    "delivery_generation": uuid4().hex,
                    "auto": bool(auto),
                    "scheduled": bool(scheduled),
                    # The fresh message restarts elapsedMs; earlier legs'
                    # active time carries over (idle time between them never).
                    "work_ms_before": chat_run_state.row_work_ms(source_row),
                    "prior_counts": chat_run_state.prior_agent_counts(src_agent, source_message),
                    # The generation marks this as the previous reading until boot.
                    **({"meter": src_agent["meter"]} if src_req.get("model") == child_model and src_agent.get("meter") else {}),
                    **({"pending_child_results": src_agent["pending_child_results"]}
                       if isinstance(src_agent.get("pending_child_results"), list) and src_agent["pending_child_results"] else {}),
                    **({"pending_followups": undelivered} if undelivered else {}),
                    # A completed leg's report was delivered (or the parent's
                    # resume supersedes it); an unfinished leg's still leads.
                    **({"carried_report": src_agent["carried_report"]}
                       if source["status"] != "completed" and src_agent.get("carried_report") else {}),
                },
            }
            # created_at is kept so the session keeps its identity and list
            # ordering; the runtime budget is per-leg (worker timeout + stall
            # reaper), never derived from it. A deliberate parent-driven
            # continuation is a fresh leg for crash recovery, so the
            # auto-resume budget resets.
            conn.execute(
                f"""UPDATE chat_runs SET status='queued', request=?, message=?, activity=NULL, cancel_requested=0,
                   {db.set_provider_sql(conn)}, loaded_tools=?, display_legs=?, parent_run_id=?, root_run_id=?, agent_depth=?,
                   resume_count=0, cancel_requested_at='', updated_at=? WHERE id=? AND user_id=?""",
                (
                    chat_tx.dumps(child_request),
                    chat_tx.dumps(assistant),
                    chat_tx.dumps(seed),
                    chat_tx.dumps(loaded),
                    chat_tx.dumps(display_legs),
                    parent_run_id,
                    root,
                    depth,
                    ts,
                    child_id,
                    user_id,
                ),
            )
            chat_tx.event(
                conn,
                user_id,
                "agent.started",
                thread_id,
                {
                    "run_id": child_id,
                    "message_id": message_id,
                    "parent_run_id": parent_run_id,
                    "root_run_id": root,
                    "status": "queued",
                    "description": description,
                    "subagent_type": kind,
                    "resumed": True,
                    "child_id": child_id,
                },
            )
            chat_tx.thread_event(conn, user_id, thread_id)
            return chat_views.run_view(conn.execute(f"SELECT {chat_views.RUN_COLUMNS} FROM chat_runs WHERE id=?", (child_id,)).fetchone())
        message_id = str(uuid4())
        assistant = chats.parse_messages(
            [{"id": message_id, "role": "assistant", "content": "", "tools": [], "segments": [],
              "model": child_model}],
            strict=True,
        )[0]
        child_request = {
            "model": child_model,
            **({"reasoning_effort": effort} if effort else {}),
            "run_id": child_id,
            "messages": seed,
            "display_seed": seed,
            "tools": child_tools,
            "thread_id": thread_id,
            "thread_context": req.get("thread_context") or "",
            "instructions": req.get("instructions") or "",
            "profile": req.get("profile") or "",
            "artifacts": req.get("artifacts", True),
            "code_mode": req.get("code_mode") or "only",
            "agent": {
                "coding": True,
                "project_session": True,
                "depth": depth,
                "parent_run_id": parent_run_id,
                "root_run_id": root,
                "run_id": child_id,
                "bound_host_id": _child_host(host_id, None, parent_agent),
                "bound_cwd": _child_cwd(cwd, host_id, None, "", parent_agent),
                "permission_mode": permission_mode,
                "allow_nested_spawn": allow_nested_spawn,
                "loaded_tools": loaded,
                "remaining_seconds": max(30, float(remaining_seconds)),
                "max_completions": max_completions,
                "spawns_used": 0,
                "skip_sanitize": bool(resume_messages),
                "subagent_type": kind,
                "description": description,
                "background": bool(background),
                "auto": bool(auto),
                "scheduled": bool(scheduled),
            },
        }
        conn.execute(
            """INSERT INTO chat_runs(
                   id, thread_id, user_id, status, request, message_id, message,
                   created_at, updated_at, parent_run_id, root_run_id, agent_depth, loaded_tools)
               VALUES (?,?,?,'queued',?,?,?,?,?,?,?,?,?)""",
            (
                child_id,
                thread_id,
                user_id,
                chat_tx.dumps(child_request),
                message_id,
                chat_tx.dumps(assistant),
                ts,
                ts,
                parent_run_id,
                root,
                depth,
                chat_tx.dumps(loaded),
            ),
        )
        chat_tx.event(
            conn,
            user_id,
            "agent.started",
            thread_id,
            {
                    "run_id": child_id,
                    "message_id": message_id,
                    "parent_run_id": parent_run_id,
                    "root_run_id": root,
                    "status": "queued",
                    "description": description,
                    "subagent_type": kind,
                    "child_id": child_id,
                },
        )
        chat_tx.thread_event(conn, user_id, thread_id)
        return chat_views.run_view(conn.execute(f"SELECT {chat_views.RUN_COLUMNS} FROM chat_runs WHERE id=?", (child_id,)).fetchone())
