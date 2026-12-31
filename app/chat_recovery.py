"""Run recovery: abandon dead workers, resume interrupted runs after a restart or Continue."""
from __future__ import annotations

import json
import logging
import threading
from contextlib import nullcontext
from uuid import uuid4

from . import db, chat_admission, chat_images, chat_schema, chat_tx, chat_views, chat_checkpoint, chat_snapshots
from .chat_run_state import (
    DEFAULT_REMAINING_SECONDS,
    INTERRUPT_NOTICE,
    KEEP_JOBS,
    MAX_RESUME_ATTEMPTS,
    RESUME_NOTICE,
    STOP_NOTICE,
    USER_RESUME_NOTICE,
    USER_STOP_TOOL_NOTICE,
    _append_notice,
    _apply_parent_stop,
    _provider_messages,
    finish_run,
    intent_time,
    prior_agent_counts,
    seal_provider_messages,
    stop_token,
)

logger = logging.getLogger(__name__)


def _interrupt_abandoned(row, notice=INTERRUPT_NOTICE):
    _finalize_abandoned(row, "interrupted", notice)


def abort_active(run_id, status="cancelled", notice=None, message=None, folded=None, *, expected_stop=None):
    """Force an active run into a terminal status. Never raises to the caller.
    message and folded: the worker's in-memory reply and pending compaction
    folds, newer than the row's last flush."""
    if status not in chat_tx.TERMINAL:
        status = "interrupted"
    from . import chat_runs

    try:
        # Lock while taking ownership: a stale grace deadline must never
        # disown a resumed worker or cancel its jobs. The terminal write
        # checks the same Stop again in its own transaction.
        with chat_tx.transaction() as conn:
            row = conn.execute(f"SELECT {chat_views.RUN_COLUMNS} FROM chat_runs WHERE id=?", (run_id,)).fetchone()
            if row is None or row["status"] not in chat_tx.ACTIVE:
                return False
            if expected_stop is not None and stop_token(row) != expected_stop:
                return False
            chat_runs.disown(run_id)
            try:
                if int(row["cancel_requested"] or 0) != KEEP_JOBS:
                    from . import workspace

                    workspace.cancel_run_jobs(run_id)
            except Exception:
                logger.exception("Failed to cancel workspace jobs for %s", run_id)
            chat_checkpoint._request_cache.pop(run_id, None)
        _finalize_abandoned(row, status, notice, message=message, folded=folded, expected_stop=expected_stop)
        return True
    except Exception:
        logger.exception("Failed to abort chat run %s", run_id)
        if expected_stop is None:
            chat_runs.disown(run_id)
        try:
            _force_terminal(run_id, status, message, expected_stop=expected_stop)
        except Exception:
            logger.exception("Failed to force-terminal chat run %s", run_id)
            # Still active: its worker's own finish is the only one left.
            chat_runs.disown(run_id, False)
        return False


def _finalize_abandoned(row, status, notice=None, message=None, folded=None, *, expected_stop=None):
    from . import chat_children
    if notice is None:
        notice = STOP_NOTICE if status == "cancelled" else INTERRUPT_NOTICE
    if not isinstance(message, dict):
        try:
            message = chat_snapshots.message(row) if row["message"] else {}
            if not isinstance(message, dict):
                message = {}
        except (json.JSONDecodeError, TypeError, ValueError):
            message = {}
    message["stopped"] = True
    _append_notice(message, notice)
    if status == "failed" and notice and not message.get("error"):
        from . import chats

        message["error"] = str(notice)[: chats.ERROR_MAX]
    _settle_tools(message, row["user_id"])
    try:
        finish_run(row["id"], message, status, folded, expected_stop=expected_stop)
        current = db.fetchone("SELECT status FROM chat_runs WHERE id=?", (row["id"],))
        if current is None or current["status"] not in chat_tx.ACTIVE:
            # Abandoned, not finalized: no worker will drain queued follow-ups.
            chat_children.settle_abandoned_followups(row["id"])
            return
        if current["status"] == "queued":
            # finish_run requeued the run for an accepted Send now; resume_queued
            # starts it, and forcing it terminal would strand that message.
            return
    except Exception:
        logger.exception("finish_run failed for %s; forcing terminal status", row["id"])
    _force_terminal(row["id"], status, message, expected_stop=expected_stop)


def _settle_tools(message, user_id, conn=None):
    """End the calls an abandoned reply still shows as running."""
    for tool in message.get("tools") or []:
        if not isinstance(tool, dict) or tool.get("status") not in ("running", "progress"):
            continue
        if tool.get("name") == "spawn_subagent" and tool.get("child_id"):
            child = conn_child_status(user_id, str(tool["child_id"]), conn)
            if child == "completed":
                tool["status"] = "done"
            elif child == "failed":
                tool["status"] = "error"
            else:
                tool["status"] = "interrupted"
            if child:
                tool["execution_status"] = child
        elif not _command_runs_on(tool, user_id):
            tool["status"] = "interrupted"
    _clear_cut_off_waits(message)


def _clear_cut_off_waits(message):
    """A wait cut off before it returned saw nothing: drop its placeholder."""
    for tool in message.get("tools") or []:
        if (isinstance(tool, dict) and tool.get("name") in ("get_subagent_output", "get_command_output")
                and tool.get("status") == "interrupted" and tool.get("preview") == "still running"):
            tool["preview"] = ""


def _command_runs_on(tool, user_id) -> bool:
    """A background command or monitor that did not end with the reply (or the
    process) that started it: its row stays running until its result."""
    from . import command_jobs

    return (tool.get("name") in ("run_terminal_command", "monitor") and bool(tool.get("child_id"))
            and command_jobs.is_running(user_id, str(tool["child_id"])))


def _force_terminal(run_id, status, message, *, expected_stop=None):
    from . import chat_children
    from . import chats

    if status not in chat_tx.TERMINAL:
        status = "interrupted"
    with chat_tx.transaction() as conn:
        row = conn.execute(f"SELECT {chat_views.RUN_COLUMNS} FROM chat_runs WHERE id=?", (run_id,)).fetchone()
        if row is None or row["status"] not in chat_tx.ACTIVE:
            return
        if expected_stop is not None:
            if stop_token(row) != expected_stop:
                return
            from . import chat_runs

            chat_runs.disown(run_id)
        if not isinstance(message, dict):
            message = _stored_message(row)
        payload = message if isinstance(message, dict) else {}
        _settle_tools(payload, row["user_id"], conn)
        try:
            stored = chat_views._message(payload, row["message_id"])
        except Exception:
            stored = {
                "id": row["message_id"],
                "role": "assistant",
                "content": chats._legacy_text(payload.get("content"), chats.ASSISTANT_CONTENT_MAX),
                "reasoning": chats._legacy_text(payload.get("reasoning"), chats.ASSISTANT_CONTENT_MAX),
                "error": chats._legacy_text(payload.get("error"), chats.ERROR_MAX),
                "stopped": True,
            }
        from .skill_proposals import settle_cards

        settle_cards(conn, row["user_id"], row["thread_id"], [stored])
        stored["stopped"] = True
        child = bool(row["parent_run_id"] if "parent_run_id" in row.keys() else None)
        try:
            request = chat_snapshots.request(row)
        except (json.JSONDecodeError, TypeError, ValueError):
            request = {}
        if child and isinstance(request, dict):
            _apply_parent_stop(request, stored)
            if isinstance(request.get("agent"), dict):
                request["agent"].pop("next_model", None)
        if not child and isinstance(request, dict):
            request.pop("messages", None)
            try:
                chat_views._advance_steer_display(request, stored)
            except Exception:
                logger.exception("Failed to place the undelivered steer of run %s", run_id)
        try:
            req_raw = chat_tx.dumps(request) if isinstance(request, dict) else row["request"]
        except Exception:
            req_raw = row["request"]
        try:
            msg_raw = chat_tx.dumps(stored)
        except Exception:
            try:
                stored = {**chat_views._message(_stored_message(row), row["message_id"]), "stopped": True}
                msg_raw = chat_tx.dumps(stored)
            except Exception:
                stored = {
                    "id": row["message_id"],
                    "role": "assistant",
                    "content": "",
                    "reasoning": "",
                    "error": "",
                    "stopped": True,
                }
                msg_raw = chat_tx.dumps(stored)
        conn.execute(
            "UPDATE chat_runs SET message=?,request=?,status=?,activity=NULL,message_delta=NULL,message_version=NULL,frozen_prompt=NULL,updated_at=? WHERE id=?",
            (msg_raw, req_raw, status, db.now(), run_id),
        )
        chat_checkpoint.clear_run_state(run_id)
        try:
            from .schedules import sync_run_status

            sync_run_status(
                conn, row["user_id"], run_id, status,
                str(stored.get("error") or "") if isinstance(stored, dict) else "",
            )
        except Exception:
            logger.exception("Schedule fire status sync failed for %s", run_id)
        agent = request.get("agent") if isinstance(request, dict) and isinstance(request.get("agent"), dict) else {}
        if agent.get("coding"):
            try:
                from .vault import unpin_run

                unpin_run(row["user_id"], run_id)
            except Exception:
                logger.exception("Failed to unpin vault for run %s", run_id)
        if child:
            # Thread before cursor (see finish_run): thread_event below locks
            # the thread row, which must not come after the event's cursor.
            chat_tx.lock_thread_id(conn, row["thread_id"], row["user_id"])
            # Same abandonment contract as _finalize_abandoned: queued parent
            # follow-ups must be reported, not stranded in the request blob.
            try:
                chat_children._settle_child_followups(conn, run_id)
            except Exception:
                logger.exception("Failed to settle follow-ups for run %s", run_id)
            chat_tx.event(
                conn,
                row["user_id"],
                "agent." + status,
                row["thread_id"],
                {
                    "run_id": run_id,
                    "message_id": row["message_id"],
                    "message": stored,
                    "status": status,
                    "parent_run_id": row["parent_run_id"],
                    "root_run_id": row["root_run_id"] if "root_run_id" in row.keys() else None,
                    "summary": (stored.get("error") or stored.get("content") or "")[:2000],
                    "child_id": run_id,
                },
            )
            chat_tx.thread_event(conn, row["user_id"], row["thread_id"])
            return
        display_request = request if isinstance(request, dict) else {}
        try:
            projected = chat_views.display_messages(display_request, stored, row["message_id"])
        except Exception:
            logger.exception("Failed to project the steered reply of run %s", run_id)
            projected = {row["message_id"]: stored}
        thread = chat_tx.lock_thread(conn, row["thread_id"], row["user_id"])
        revision = None
        if thread:
            try:
                messages = chat_schema.stored_messages(thread["messages"])
                if messages is None:
                    raise chats.ChatValidationError(chat_schema.UNREADABLE_TRANSCRIPT, 409)
                # As finish_run: a steer split the reply into its parts.
                messages = chat_views._project_thread_messages(messages, projected, display_request)
                # History first: if it fails, the transcript and revision stay
                # as they were instead of landing without their history.
                from . import chat_history
                run = row
                if request.get("history_replay"):
                    run = {**dict(row), "provider_messages": _provider_messages(conn, run_id)}
                chat_history.finalize(conn, run, request, messages, stored)
                change, values = chat_snapshots.thread_change(conn, thread, messages)
                conn.execute(
                    f"UPDATE chat_threads SET {change},revision=revision+1,updated_at=? WHERE id=?",
                    (*values, db.now(), row["thread_id"]),
                )
                revision = thread["revision"] + 1
            except Exception:
                logger.exception("Failed to merge aborted run %s into thread", run_id)
                revision = None
        chat_tx.event(
            conn,
            row["user_id"],
            "run." + status,
            row["thread_id"],
            {
                "run_id": run_id,
                "message_id": row["message_id"],
                "message": projected[row["message_id"]],
                "status": status,
                "revision": revision,
            },
        )
        if thread:
            chat_tx.thread_event(conn, row["user_id"], row["thread_id"])


def _stored_message(row):
    try:
        return chat_snapshots.message(row) if row["message"] else None
    except (json.JSONDecodeError, TypeError, ValueError):
        return None


def conn_child_status(user_id: int, child_id: str, conn=None):
    sql, args = "SELECT status FROM chat_runs WHERE user_id=? AND id=?", (user_id, child_id)
    row = conn.execute(sql, args).fetchone() if conn is not None else db.fetchone(sql, args)
    return row["status"] if row else None


RESUME_NOTE_HEAD = "[Fuse] Service restart note"


USER_RESUME_NOTE_HEAD = "[Fuse] Continue note"


def _resume_note(run_id: str, resume_count: int, by_user: bool = False) -> str:
    if by_user:
        # The user stopped this turn and then chose Continue: no restart
        # happened, so do not tell the model one did.
        return (
            f"{USER_RESUME_NOTE_HEAD} resume-note:{run_id}:{resume_count} — the user stopped this turn and has "
            "now asked you to continue it. The transcript above is your own prior work; tool results that "
            "begin \"Tool interrupted\" have an UNKNOWN outcome, so verify their effect "
            "before repeating them. Any text you were writing when the turn stopped is not shown above. "
            "Do not repeat completed steps; finish the current turn."
        )
    return (
        f"{RESUME_NOTE_HEAD} resume-note:{run_id}:{resume_count} — the service restarted mid-turn. "
        "Continue exactly where you left off: the transcript above is your own prior work, tool results "
        "that begin \"Tool interrupted\" stopped with an UNKNOWN outcome — the step may or "
        "may not have completed before the interruption, so verify its effect before repeating it — and "
        "any new user messages arrive after this one. The restart cleared which files you have read, so "
        "read a file again before you edit it. Do not repeat completed steps; finish the current turn."
    )


def _with_resume_note(messages: list[dict], run_id: str, resume_count: int, by_user: bool = False) -> list[dict]:
    """Append the continue-where-you-left-off chat message, idempotently.

    Two guards keep consecutive restarts from stacking notes:
    - per-generation sentinel `resume-note:{run}:{n}` must not already exist;
    - the transcript's final message must not itself be an unread resume note
      or steer (no model progress since the last injection → nothing to add).
    """
    from . import chat_children
    note = _resume_note(run_id, resume_count, by_user)
    sentinel = f"resume-note:{run_id}:{resume_count}"
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = str(msg.get("content") or "")
            if sentinel in content:
                return messages
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        content = str(msg.get("content") or "").strip()
        if not content and not msg.get("tool_calls"):
            continue
        if msg.get("role") == "user" and (content.startswith((RESUME_NOTE_HEAD, USER_RESUME_NOTE_HEAD, chat_children.STEER_FRAME_HEAD))):
            return messages
        break
    return [*messages, {"role": "user", "content": note}]


def _check_resume_history(conn, row, thread):
    """Validate the entire displayed turn while the thread is locked. Steers
    split the reply and add user rows after the turn's original anchor."""
    from . import chat_history, chats, context_compact

    durable = chat_schema.stored_messages(thread["messages"]) if thread else None
    if not durable or durable[-1].get("id") != row["message_id"]:
        raise chats.ChatValidationError("this run is no longer the latest turn; start a new turn instead", 409)
    checkpoint = (context_compact.parse_state(thread["compaction"])["checkpoints"] or [{}])[-1]
    # /compact needs an idle chat, so a manual handoff through this reply was
    # written after the run stopped. The run's transcript predates it, and the
    # compacted view starts below this reply.
    if checkpoint.get("trigger") == "manual" and checkpoint.get("display_through_id") == row["message_id"]:
        raise chats.ChatValidationError("the chat was compacted after this run stopped; send a new message to continue", 409)
    original = chat_snapshots.request(row)
    projected = chat_views.display_messages(original, chat_snapshots.message(row), row["message_id"])
    if chat_history.anchors([durable[-1]]) != chat_history.anchors([projected[row["message_id"]]]):
        raise chats.ChatValidationError("this reply was edited after the run; start a new turn instead", 409)
    anchor = original.get("history_start_anchor")
    if anchor is None:  # Legacy runs predate history replay.
        return
    changed = chats.ChatValidationError("history was edited after this run; start a new turn instead", 409)
    retained = None
    for part in (original.get("agent") or {}).get("display_parts") or []:
        if not part.get("hidden"):
            anchor.extend(chat_history.anchors([projected[part["id"]]]))
        if len(anchor) >= len(durable) - 1:
            raise changed
        steer = durable[len(anchor)]
        if steer["role"] != "user" or steer["id"] != part.get("user_message_id"):
            raise changed
        # The accepted command fingerprints the original text and files even
        # after delivery removed the steer from pending_steers.
        identity = ["steer", row["thread_id"], steer["content"]]
        if steer.get("attachments"):
            identity.append([{k: a[k] for k in ("name", "mime", "kind", "data")} for a in steer["attachments"]])
        try:
            _, receipt = chat_tx.command(conn, row["user_id"], part.get("steer_id"), identity)
        except chats.ChatValidationError:
            raise changed from None
        if receipt is None:
            # After receipt pruning, the finalized replay still anchors the
            # displayed steer, including its attachments.
            if retained is None:
                retained = chat_history._load(thread["retained_history"], {}).get("anchor") or []
            if len(anchor) >= len(retained):
                raise changed
            anchor.append(retained[len(anchor)])
        elif receipt.get("message_id") != steer["id"]:
            raise changed
        else:
            anchor.extend(chat_history.anchors([steer]))
    if chat_history.anchors(durable[:-1]) != anchor:
        raise changed


def _requeue_for_resume(row, messages, allowed=None, *, by_user=False, latest_root=False):
    """Requeue row with a resume note; True when it was requeued. latest_root
    (a user's Continue of a root run) refuses, in the requeue's transaction,
    when another root run is active or the run is no longer the latest turn."""
    from . import chats

    allowed = allowed or chat_tx.ACTIVE
    resume_count = int(row["resume_count"] if "resume_count" in row.keys() else 0) + 1
    if by_user:
        sealed = seal_provider_messages(messages, notice=USER_STOP_TOOL_NOTICE)
    else:
        sealed = seal_provider_messages(messages)
    sealed = _with_resume_note(sealed, row["id"], resume_count, by_user)
    req = chat_snapshots.request(row)
    req["messages"] = sealed
    if not row["parent_run_id"]:
        from . import memory as memory_mod

        unattended = bool(req.get("memory_unattended") or req.get("memory_readonly") or (req.get("agent") or {}).get("scheduled") or (req.get("agent") or {}).get("auto"))
        req["memory_mode"] = memory_mod.effective_mode(
            row["user_id"],
            row["thread_id"],
            frozen=req.get("memory_mode") or "off",
            unattended=unattended,
        )
    if row["parent_run_id"]:
        req.setdefault("display_seed", json.loads(row["request"]).get("messages") or [])
    req["run_id"] = row["id"]
    agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
    agent["skip_sanitize"] = True
    agent["resumed"] = True
    agent["resume_reason"] = "user" if by_user else "restart"
    # Recovery is a fresh leg: the worker gets the full runtime budget again
    # no matter how long ago the previous leg ran.
    agent["remaining_seconds"] = DEFAULT_REMAINING_SECONDS
    message = chat_snapshots.message(row)
    if row["parent_run_id"] if "parent_run_id" in row.keys() else None:
        # The parent can no longer await a restarted child synchronously, so
        # the result must reach it through the background paths: mid-run
        # injection (take_child_results) or a wake turn. A new execution owes
        # a new report: reset delivery state from any prior life of this run.
        agent["background"] = True
        agent["wake_sent"] = False
        agent["wake_attempts"] = 0
        agent["prior_counts"] = prior_agent_counts(agent, message)
        agent["delivery_generation"] = uuid4().hex
    agent.setdefault("allowed_urls", agent.get("allowed_urls") or [])
    raw_loaded = row["loaded_tools"] if "loaded_tools" in row.keys() else None
    if raw_loaded:
        try:
            loaded = json.loads(raw_loaded)
            if isinstance(loaded, list):
                agent["loaded_tools"] = [str(name)[:64] for name in loaded if isinstance(name, str)]
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    req["agent"] = agent
    # Live-only fields: the worker strips them before saving, but a Stop that
    # lands at the final commit stamps status on the stored message
    # (finish_run). Left in, the strict parse below refuses the message and
    # the resume silently leaves the run stopped.
    for key in ("status", "startedAt"):
        message.pop(key, None)
    # UI checkpoints are turn-local and own display-part offsets. Provider
    # snapshots include earlier turns and must never replace this text.
    message.setdefault("content", "")
    agent["usage_before"] = message.get("usage") or {}
    message.setdefault("reasoning", "")
    segments = message.get("segments")
    segment_content = "".join(
        part.get("text", "") for part in segments or []
        if isinstance(part, dict) and part.get("type") == "content"
    )
    if isinstance(segments, list) and segment_content.startswith(message["content"]):
        message["segments"] = chats.align_segments(segments, message["content"], message["reasoning"])
    elif not isinstance(segments, list) or segment_content != message["content"]:
        message["segments"] = [
            *([{"type": "reasoning", "text": message["reasoning"]}] if message["reasoning"] else []),
            *(
                {"type": "tool", "id": tool["id"]}
                for tool in message.get("tools") or []
                if isinstance(tool, dict) and tool.get("id")
            ),
            *([{"type": "content", "text": message["content"]}] if message["content"] else []),
        ]
    message["stopped"] = False
    message.pop("error", None)
    if (message.get("notice") or "").startswith(chat_views.PARENT_STOP):
        message["notice"] = message["notice"].partition("\n")[2]
    message["segments"].append({
        "type": "marker", "kind": "resume",
        "text": USER_RESUME_NOTICE if by_user else RESUME_NOTICE,
    })
    for tool in message.get("tools") or []:
        if isinstance(tool, dict) and tool.get("status") in ("running", "progress") and not _command_runs_on(tool, row["user_id"]):
            tool["status"] = "interrupted"
    _clear_cut_off_waits(message)
    try:
        message = chats.parse_messages(
            [{**message, "id": row["message_id"], "role": "assistant"}],
            strict=True,
        )[0]
    except Exception:
        _interrupt_abandoned(row)
        return False
    ts = db.now()
    with chat_tx.transaction() as conn:
        current = conn.execute("SELECT status,request,message,message_delta,cancel_requested,provider_messages,resume_count FROM chat_runs WHERE id=?",
                               (row["id"],)).fetchone()
        if current is None or current["status"] not in allowed:
            return False
        if any(current[key] != row[key] for key in ("status", "request", "message", "message_delta", "cancel_requested", "provider_messages", "resume_count")):
            # A concurrent acceptance/checkpoint/Stop (or Continue) wins over stale recovery.
            return False
        if by_user and row["parent_run_id"]:
            agent["user_resumed_at"] = intent_time(conn, row["user_id"], row["thread_id"])
        if latest_root:
            # A turn started after resume_run checked but before it entered
            # admission would collide with this requeue (chat_runs_active_parent).
            if conn.execute(
                "SELECT 1 FROM chat_runs WHERE thread_id=? AND id<>? AND status IN ('queued','running') AND parent_run_id IS NULL",
                (row["thread_id"], row["id"]),
            ).fetchone():
                raise chats.ChatValidationError("this chat already has an active run", 409)
            thread = chat_tx.lock_thread(conn, row["thread_id"], row["user_id"])
            _check_resume_history(conn, row, thread)
        from . import chat_history
        sealed = chat_history.upgrade_legacy_run(conn, row, req, sealed)
        req["messages"] = sealed
        req = chat_images.store_request(conn, row["thread_id"], row["user_id"], req)
        sealed = req["messages"]
        conn.execute(
            f"""UPDATE chat_runs SET status='queued', request=?, message=?, activity=NULL, message_delta=NULL,message_version=NULL,frozen_prompt=NULL, {db.set_provider_sql(conn)},
               cancel_requested=0, cancel_requested_at='', resume_count=?, updated_at=? WHERE id=?""",
            (chat_tx.dumps(req), chat_tx.dumps(message), chat_tx.dumps(sealed, sort_keys=False), resume_count, ts, row["id"]),
        )
        if by_user and agent.get("scheduled"):
            from . import schedules

            schedules.reopen_run(conn, row["user_id"], row["id"])
        chat_tx.event(
            conn,
            row["user_id"],
            "agent.resumed" if row["parent_run_id"] else "run.resumed",
            row["thread_id"],
            {
                "run_id": row["id"],
                "message_id": row["message_id"],
                "resume_count": resume_count,
                "status": "queued",
                **({"child_id": row["id"], "parent_run_id": row["parent_run_id"]} if row["parent_run_id"] else {}),
            },
        )
        chat_tx.event(
            conn,
            row["user_id"],
            "agent.progress" if row["parent_run_id"] else "run.progress",
            row["thread_id"],
            {"run_id": row["id"], "message_id": row["message_id"], "message": message},
        )
        if row["parent_run_id"]:
            chat_tx.thread_event(conn, row["user_id"], row["thread_id"])
    return True


BOOT_RESUME_BATCH = 8
_reap_resume_lock = threading.Lock()


def _check_resume_admission(row, user_id, is_child, refusal):
    """Thread admission excludes concurrent spawns, reparenting and resumes."""
    from . import chat_children, chats

    if refusal:
        raise refusal
    if is_child:
        root = row["root_run_id"] or row["parent_run_id"]
        live = db.fetchone("SELECT COUNT(*) FROM chat_runs WHERE root_run_id=? AND id<>? AND status IN ('queued','running')",
                           (root, root))[0]
        if live >= chat_children.LIVE_TREE_CHILDREN:
            raise chats.ChatValidationError(f"tree already has {chat_children.LIVE_TREE_CHILDREN} live children", 409)


def resume_run(user_id, run_id):
    """User-initiated resume of a terminal run from its durable transcript."""
    from . import chat_children
    from . import chats

    row = db.fetchone(f"SELECT {chat_views.RUN_COLUMNS},provider_messages FROM chat_runs WHERE id=? AND user_id=?", (run_id, user_id))
    if row is None:
        raise chats.ChatValidationError("run not found", 404)
    if row["status"] not in ("interrupted", "cancelled"):
        raise chats.ChatValidationError("only interrupted or stopped runs can be resumed", 409)
    resume_count = int(row["resume_count"] if "resume_count" in row.keys() else 0)
    if resume_count >= MAX_RESUME_ATTEMPTS:
        raise chats.ChatValidationError("this run already used its resume budget; start a new turn instead", 409)
    raw_pm = row["provider_messages"]
    messages = None
    if raw_pm:
        try:
            parsed = json.loads(raw_pm)
        except (json.JSONDecodeError, TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list) and parsed:
            messages = parsed
    if not messages:
        raise chats.ChatValidationError("run has no saved transcript to resume from", 409)
    is_child = bool(row["parent_run_id"]) if "parent_run_id" in row.keys() else False
    if not is_child:
        active_root = db.fetchone(
            "SELECT 1 FROM chat_runs WHERE thread_id=? AND status IN ('queued','running') AND parent_run_id IS NULL",
            (row["thread_id"],),
        )
        if active_root:
            raise chats.ChatValidationError("this chat already has an active run", 409)
    with (chat_admission.threads.thread(row["thread_id"]),
          chat_admission.reserve(user_id, run_id, child=is_child) as refusal):
        _check_resume_admission(row, user_id, is_child, refusal)
        if not _requeue_for_resume(row, messages, allowed=set(chat_tx.ACTIVE) | {"interrupted", "cancelled"}, by_user=True,
                                   latest_root=not is_child):
            raise chats.ChatValidationError("this run changed or was already resumed; reload the chat", 409)
    if not is_child:
        with chat_tx.transaction() as conn:
            thread = conn.execute("SELECT id,user_id,archived,kind,project_id FROM chat_threads WHERE id=? AND user_id=?",
                                  (row["thread_id"], user_id)).fetchone()
            if thread is not None and int(thread["archived"] or 0):
                chats.unarchive_on_activity(conn, thread, db.now())
                conn.execute("UPDATE chat_threads SET revision=revision+1 WHERE id=?", (thread["id"],))
                chat_tx.thread_event(conn, user_id, thread["id"])
    updated = chat_views.get_run(user_id, run_id)
    if is_child and updated is not None and updated["status"] in chat_tx.ACTIVE:
        # Tell a live parent the child is back; its real report still arrives
        # through the normal finish/wake path. The synthetic id keeps this
        # notice from clobbering (or being acknowledged as) the final result.
        try:
            parent_id = str(updated.get("parent_run_id") or "")
            if parent_id:
                agent = (updated.get("request") or {}).get("agent") if isinstance(updated.get("request"), dict) else {}
                # The generation makes each resume's notice distinct: receipts
                # match on the envelope text, so a second resume of the same
                # child would otherwise read as already delivered.
                generation = str((agent or {}).get("delivery_generation") or "")
                envelope = chat_views.render_task_output(
                    child_id=run_id,
                    state="running",
                    text=f"This subagent was resumed by the user (resume {int(updated.get('resume_count') or 0)}). "
                    "A fresh report will arrive when it finishes.",
                    description=str((agent or {}).get("description") or ""),
                    generation=generation,
                    context=chat_views.child_context_label(updated["request"]),
                )
                chat_children.queue_child_result(parent_id, envelope, child_id=f"resume-{run_id}-{generation[:8]}")
        except Exception:
            logger.exception("Failed to notify parent of child resume %s", run_id)
    return updated


def recover_one(row, allow_resume=True, capped=False):
    """Recover a single active run. Never raises to the caller.

    capped (the reaper): the resume drains the boot overflow, so it waits
    until generation has room for it (chat_runs.resume_room)."""
    try:
        if row["cancel_requested"]:
            abort_active(row["id"], "cancelled")
            return
        child = bool(row["parent_run_id"] if "parent_run_id" in row.keys() else None)
        if row["status"] == "queued":
            # Start-ready (a new turn, or a resume or continuation requeued
            # with its transcript): resume_queued launches it. Recovering it
            # added a restart note and spent a resume attempt.
            return
        raw_pm = row["provider_messages"]
        messages = None
        if raw_pm:
            try:
                parsed = json.loads(raw_pm)
            except (json.JSONDecodeError, TypeError, ValueError):
                parsed = None
            if isinstance(parsed, list) and parsed:
                messages = parsed
        if messages:
            # Children with a durable transcript resume exactly like root
            # runs; parity with the main agent's restart behavior.
            resume_count = int(row["resume_count"] if "resume_count" in row.keys() else 0)
            if resume_count >= MAX_RESUME_ATTEMPTS:
                # Crash/restart loop guard: bound how many times a single run
                # is re-driven automatically, then settle it as interrupted.
                _interrupt_abandoned(row)
                return
            if not allow_resume:
                # Boot batch cap: leave ACTIVE; the 60s reaper requeues the
                # overflow as generation capacity allows.
                return
            # These rows already count against admissions as running. Only
            # the worker slot needs checking, even in the first boot batch
            # (queued runs may have filled it). After boot two reapers can
            # race, so count and requeue under one lock.
            from . import chat_runs

            with _reap_resume_lock if capped else nullcontext():
                if chat_runs.resume_room() > 0:
                    _requeue_for_resume(row, messages)
            return
        _interrupt_abandoned(row)
        if child:
            try:
                agent = (json.loads(row["request"]) or {}).get("agent")
            except (json.JSONDecodeError, TypeError):
                agent = None
            if isinstance(agent, dict) and agent.get("background") and not agent.get("wake_sent"):
                try:
                    from . import chat_runs

                    chat_runs.schedule_wake(row["user_id"], row["thread_id"])
                except Exception:
                    logger.exception("Failed to schedule wake for interrupted child %s", row["id"])
    except Exception:
        logger.exception("Failed to recover chat run %s", row["id"] if row else "?")
        try:
            abort_active(row["id"], "interrupted")
        except Exception:
            logger.exception("Failed to abort chat run %s after recover error", row["id"] if row else "?")


def _active_run(run_id):
    row = db.fetchone(f"SELECT {chat_views.RUN_COLUMNS},provider_messages FROM chat_runs WHERE id=?", (run_id,))
    return row if row is not None and row["status"] in ("queued", "running") else None


def recover_runs():
    """Re-queue runs (root and child) that have a durable tool transcript; interrupt the rest.

    Never re-executes tools. An in-flight LLM stream with no saved tool round is
    interrupted so a provider call with an uncertain outcome is not repeated.
    Queued runs stay queued for resume_queued(). Only the
    BOOT_RESUME_BATCH oldest transcript runs requeue in the first pass so a
    restart storm cannot stampede generation; the reaper drains the rest up
    to the free generation capacity.
    """
    # (created_at, id) of the oldest resumable runs seen so far; they resume
    # once every page is read, every other run is recovered as it is seen.
    oldest = []
    last_id = ""
    while True:
        # Ids first (chat_runs_status_created serves the filter): selecting every column
        # made InnoDB read each run's transcript blobs (gigabytes, minutes on
        # a cold start) only to discard the inactive ones.
        ids = [row["id"] for row in db.fetchall(
            "SELECT id FROM chat_runs WHERE status IN ('queued','running') AND id>? ORDER BY id LIMIT 256", (last_id,))]
        if not ids:
            break
        last_id = ids[-1]
        for row in (_active_run(ident) for ident in ids):
            if row is None:
                continue
            if row["status"] == "queued" or not (row["provider_messages"]
                    and not row["cancel_requested"]
                    and int(row["resume_count"] if "resume_count" in row.keys() else 0) < MAX_RESUME_ATTEMPTS):
                recover_one(row, allow_resume=False)
                continue
            oldest.append((str(row["created_at"]), row["id"]))
            oldest.sort()
            if len(oldest) > BOOT_RESUME_BATCH:
                _, ident = oldest.pop()
                late = row if ident == row["id"] else _active_run(ident)
                if late is not None:
                    recover_one(late, allow_resume=False)
    for _, ident in oldest:
        row = _active_run(ident)
        if row is not None:
            recover_one(row, allow_resume=True)
    from . import permissions as permissions_mod

    permissions_mod.recover()
