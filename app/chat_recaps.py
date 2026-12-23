"""Durable, display-only summaries of settled dashboard work episodes.

A recap generates once the episode settles (root turn terminal, no active
children, commands or undelivered reports) and stays quiet for IDLE_SECONDS,
when the conversation is long or the work took real time. Activity invalidates
a generation; automated wakes retain the initiating user message. Jobs survive
restarts, and leases plus a final generation check prevent late output from
being published.
None of this metadata enters model history.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from . import chat_questions, chat_store, chats, db

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
CONCURRENCY = 3
LEASE_SECONDS = 90
# Terminal events make pending work due immediately. This is the fallback for
# missed events and receipts that settle work without another terminal event.
SETTLE_RECHECK_SECONDS = 30
# After the session goes idle, wait this long with no new activity before
# spending a model call, so a quick follow-up doesn't discard the generation.
IDLE_SECONDS = 30
# Automatic recaps only for work worth summarizing: a long conversation, or
# an episode whose turns ran at least this long.
MIN_CONTEXT_CHARS = 4000
MIN_WORK_SECONDS = 60
# Recap source budget: the whole chat is summarized, weighted to the latest episode.
# With its <episode> tags and generate_next's "Recap:" line it stays within the
# 6,000-character metadata prompt, which would otherwise cut its middle.
SOURCE_CHARS = 5950
EARLIER_CHARS = 2000
MIN_EARLIER_CHARS = 900
EARLIER_MAX_MESSAGES = 12
_tasks: dict[int, asyncio.Task] = {}
_wake: asyncio.Event | None = None
_wake_loop: asyncio.AbstractEventLoop | None = None


def init_schema(conn):
    db._ensure_column(conn, "users", "chat_recaps", "INTEGER NOT NULL DEFAULT 1")
    db._ensure_column(conn, "users", "chat_suggestions", "INTEGER NOT NULL DEFAULT 0")
    db._ensure_column(conn, "chat_threads", "recap_epoch", "INTEGER NOT NULL DEFAULT 0")
    db._ensure_column(conn, "chat_threads", "recap_start_id", "TEXT NOT NULL DEFAULT ''")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS chat_recaps (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            thread_id INTEGER NOT NULL REFERENCES chat_threads(id) ON DELETE CASCADE,
            epoch INTEGER NOT NULL,
            episode_id TEXT NOT NULL DEFAULT '',
            anchor_id TEXT NOT NULL DEFAULT '',
            fingerprint TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'pending',
            manual INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            lease_token TEXT NOT NULL DEFAULT '',
            next_at TEXT NOT NULL DEFAULT '',
            quiet_since TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            UNIQUE(thread_id, epoch)
        );
        CREATE INDEX IF NOT EXISTS chat_recaps_pending ON chat_recaps(state, next_at);
    """)
    db._ensure_column(conn, "chat_recaps", "suggestions", "TEXT NOT NULL DEFAULT ''")


def later(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def kick():
    if _wake is not None and _wake_loop is not None:
        _wake_loop.call_soon_threadsafe(_wake.set)


def _ids(conn, where: str, args) -> list[int]:
    """Recap rows a writer is about to change, read without locks.

    Every writer updates recaps by primary key, re-checking its predicate:
    row first, index entries second, lowest id first. One UPDATE over a range
    could walk chat_recaps_pending(state,next_at) instead, which locks index
    entries before rows, and deadlocked (1213) against claim and finish, the
    run and command finalizers, and command launches."""
    return sorted(row["id"] for row in conn.execute(f"SELECT id FROM chat_recaps WHERE {where}", args).fetchall())


def activity(conn, user_id: int, thread_id: int, manual: bool = False):
    """Called in the same transaction as start/resume/edit, before publication."""
    conn.execute("UPDATE chat_threads SET recap_epoch=recap_epoch+1 WHERE id=? AND user_id=?", (thread_id, user_id))
    row = conn.execute("SELECT recap_epoch,recap_start_id,kind FROM chat_threads WHERE id=? AND user_id=?", (thread_id, user_id)).fetchone()
    if row is None:
        return
    live = "state IN ('pending','generating','ready')"
    for recap_id in _ids(conn, f"thread_id=? AND {live}", (thread_id,)):
        conn.execute(f"UPDATE chat_recaps SET state='stale',lease_token='' WHERE id=? AND {live}", (recap_id,))
    if not row["recap_start_id"]:
        return  # Legacy histories are never automatically backfilled.
    if row["kind"] == "assistant":
        return  # The assistant's own thread: the brief covers it, no recap call per episode.
    owner = conn.execute("SELECT chat_recaps,chat_suggestions FROM users WHERE id=?", (user_id,)).fetchone()
    if not manual and not (owner and (owner["chat_recaps"] or owner["chat_suggestions"])):
        return  # Nothing wants this episode: no row per turn for an account with both off.
    conn.execute("""INSERT INTO chat_recaps(user_id,thread_id,epoch,episode_id,state,next_at,updated_at)
                    VALUES(?,?,?,?,?,?,?)""",
                 (user_id, thread_id, row["recap_epoch"], row["recap_start_id"], "pending", db.now(), db.now()))


def compacted(conn, user_id: int, thread_id: int):
    """The handoff replaces this episode. Don't append an automatic recap of it."""
    live = "manual=0 AND state IN ('pending','generating')"
    for recap_id in _ids(conn, f"user_id=? AND thread_id=? AND {live}", (user_id, thread_id)):
        conn.execute(f"UPDATE chat_recaps SET state='skipped',lease_token='' WHERE id=? AND {live}", (recap_id,))


def disable(conn, user_id: int):
    live = "state IN ('pending','generating')"
    for recap_id in _ids(conn, f"user_id=? AND {live}", (user_id,)):
        conn.execute(f"UPDATE chat_recaps SET state='disabled',lease_token='',updated_at=? WHERE id=? AND {live}",
                     (db.now(), recap_id))


def terminal_activity(conn, user_id: int, thread_id: int):
    """Observe settlement anew after a root/child/command stops."""
    for recap_id in _ids(conn, "user_id=? AND thread_id=? AND state='pending'", (user_id, thread_id)):
        conn.execute("UPDATE chat_recaps SET quiet_since='',next_at=? WHERE id=? AND state='pending'", (db.now(), recap_id))
    kick()


def _settled(conn, user_id: int, thread_id: int) -> bool:
    # Snapshot reads, never run locks: finish_run asks this holding its own
    # run and the thread row, and locking another run here (a subagent
    # finishing into the same thread holds its run and waits for the thread
    # row) deadlocked.
    with db.snapshot_reads(conn):
        return _settled_now(conn, user_id, thread_id)


def _recap_ready(conn, user_id: int, thread_id: int) -> bool:
    from . import chat_runtime

    if chat_runtime.compacting(user_id, thread_id):
        return False
    return _settled(conn, user_id, thread_id)


def _settled_now(conn, user_id: int, thread_id: int) -> bool:
    if conn.execute("SELECT 1 FROM chat_runs WHERE user_id=? AND thread_id=? AND status IN ('queued','running') LIMIT 1",
                    (user_id, thread_id)).fetchone():
        return False
    # Completed children are not finished work until their parent has consumed
    # their report. An exhausted delivery is a terminal failure, not a wait.
    root = conn.execute("SELECT status FROM chat_runs WHERE thread_id=? AND parent_run_id IS NULL ORDER BY created_at DESC,updated_at DESC LIMIT 1",
                        (thread_id,)).fetchone()
    stopped = root and root["status"] == "cancelled"
    # wake_pending > 0 (generated, indexed): a finished background child whose
    # report is undelivered. No run is live here, so every child is finished.
    if not stopped and conn.execute("""SELECT 1 FROM chat_runs WHERE wake_pending > 0 AND user_id=? AND thread_id=?
                       AND COALESCE(json_extract(request,'$.agent.wake_attempts'),0)<2 LIMIT 1""",
                    (user_id, thread_id)).fetchone():
        return False
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='command_jobs'").fetchone():
        return True
    if conn.execute("""SELECT 1 FROM command_jobs WHERE user_id=? AND thread_id=?
                       AND status NOT IN ('completed','timed_out','cancelled','interrupted','lost') LIMIT 1""",
                    (user_id, thread_id)).fetchone():
        return False
    if not stopped and conn.execute("""SELECT 1 FROM command_jobs c WHERE c.user_id=? AND c.thread_id=? AND c.notify=1 AND c.delivered=0
                       AND NOT EXISTS(SELECT 1 FROM chat_runs r WHERE r.id=c.run_id AND r.parent_run_id IS NOT NULL) LIMIT 1""",
                    (user_id, thread_id)).fetchone():
        return False
    return True


def _earlier(messages: list[dict], budget: int) -> list[str]:
    """Condense everything before the latest episode: the original goal first, then the most recent turns."""
    turns = [(m, chats._message_plain_text(m.get("content"))) for m in messages]
    turns = [(m, t) for m, t in turns if t.strip()]
    if not turns:
        return []
    if len(turns) > EARLIER_MAX_MESSAGES:
        omitted = len(turns) - EARLIER_MAX_MESSAGES
        turns = [turns[0], *turns[-(EARLIER_MAX_MESSAGES - 1):]]
    else:
        omitted = 0
    limit = max(16, min(320, budget // len(turns) - 24))
    lines = []
    for index, (msg, text) in enumerate(turns):
        label = ("Background report" if msg.get("auto") else "Earlier request" if msg.get("role") == "user"
                 else "Earlier output")
        lines.append(f"{label}: {chats.clip_metadata_text(text, limit)}")
        if index == 0 and omitted:
            lines.append(f"[{omitted} messages between these are omitted]")
    return lines


_EPISODE_CLOSE = re.compile(r"</(?=\s*episode\b)", re.IGNORECASE)


def _clip_tail_lines(text: str, limit: int) -> str:
    """Keep whole trailing lines within limit so a trim never starts mid-line."""
    if len(text) <= limit:
        return text
    out = []
    used = 0
    for line in reversed(text.split("\n")):
        if used + len(line) + 1 > limit:
            break
        out.append(line)
        used += len(line) + 1
    if not out:
        return text.split("\n")[-1][-limit:]
    return "\n".join(reversed(out))


def episode(messages: list[dict], start_id: str = "") -> tuple[str, str]:
    """Cover the whole transcript, weighted to the latest episode: earlier turns are condensed, the
    latest request, follow-ups and outcomes keep most of the budget. No reasoning/log dumps."""
    start = next((i for i, m in enumerate(messages) if m.get("id") == start_id), None)
    if start is None:
        start = next((i for i in range(len(messages)-1, -1, -1)
                      if messages[i].get("role") == "user" and not messages[i].get("auto")), None)
    if start is None:
        return "", ""
    window = messages[start:]
    if not window or window[-1].get("role") != "assistant":
        return "", ""
    lines = []
    selected = [window[0], *window[max(1, len(window)-7):]]
    for index, msg in enumerate(selected):
        role = msg.get("role")
        label = ("Background report" if msg.get("auto") else "Request" if index == 0 and start == 0 else "Latest request" if index == 0
                 else "Follow-up request" if role == "user" else "Work output")
        limit = 1200 if msg is window[-1] else 650
        text = chats.clip_metadata_text(chats._message_plain_text(msg.get("content")), limit)
        if text:
            lines.append(f"{label}: {text}")
        if msg.get("error"):
            lines.append("Error: " + chats.clip_metadata_text(str(msg["error"]), 240))
        if msg.get("stopped"):
            lines.append("Status: interrupted; completion is not verified")
        for tool in (msg.get("tools") or [])[-4:]:
            detail = chats.clip_metadata_text(str(tool.get("error") or tool.get("summary") or tool.get("preview") or ""), 160)
            if detail:
                name = chats.clip_metadata_text(str(tool.get("name") or "result"), 40)
                status = chats.clip_metadata_text(str(tool.get("status") or "unknown"), 20)
                lines.append(f"Tool {name} ({status}): {detail}")
    latest = "\n".join(lines)
    # The latest work is never starved: it keeps at most
    # SOURCE_CHARS - MIN_EARLIER_CHARS of its tail (whole lines only, so a trim
    # never cuts a label or a JSON fragment in half), and the earlier context
    # takes the reserved rest, up to EARLIER_CHARS.
    latest = _clip_tail_lines(latest, SOURCE_CHARS - MIN_EARLIER_CHARS)
    earlier = "\n".join(_earlier(messages[:start], min(EARLIER_CHARS, SOURCE_CHARS - len(latest) - 150)))
    if earlier:
        body = "Earlier in the chat (background; condensed):\n" + earlier + "\n\nLatest work (the focus of the recap):\n" + latest
    else:
        body = latest
    # Chat text is untrusted: it cannot close the <episode> block.
    body = _EPISODE_CLOSE.sub(r"<\\/", body)
    return str(window[-1].get("id") or ""), "<episode>\n" + body[-SOURCE_CHARS:] + "\n</episode>"


def substantial(messages: list[dict], start_id: str = "") -> bool:
    """Long sessions earn an automatic recap: total text or total work time across every turn."""
    start = next((i for i, m in enumerate(messages) if m.get("id") == start_id), None)
    if start is None:
        start = next((i for i in range(len(messages)-1, -1, -1)
                      if messages[i].get("role") == "user" and not messages[i].get("auto")), None)
    if start is None:
        return False
    total = sum(len(chats._message_plain_text(m.get("content")).strip()) for m in messages)
    work_ms = sum(int(m.get("elapsedMs") or 0) for m in messages if m.get("role") == "assistant")
    return total >= MIN_CONTEXT_CHARS or work_ms >= MIN_WORK_SECONDS * 1000


def attach(conn, user_id: int, thread_id: int, view: dict) -> dict:
    anchors = {m.get("id") for m in view.get("messages", [])}
    rows = conn.execute("""SELECT anchor_id,text,suggestions FROM chat_recaps WHERE user_id=? AND thread_id=? AND state='ready'
                           ORDER BY epoch""", (user_id, thread_id)).fetchall()
    view["recaps"] = [{"anchor_id": r["anchor_id"], "text": r["text"], "next": json.loads(r["suggestions"] or "[]")}
                      for r in rows if r["anchor_id"] in anchors]
    return view


def request_manual(user_id: int, thread_id: int):
    with chat_store.transaction() as conn:
        row = conn.execute("SELECT messages,kind FROM chat_threads WHERE id=? AND user_id=?", (thread_id, user_id)).fetchone()
        if row is None:
            raise chats.ChatValidationError("Chat not found", 404)
        if row["kind"] == "assistant":
            raise chats.ChatValidationError("The assistant's thread has no recaps; its brief covers it", 400)
        if not _recap_ready(conn, user_id, thread_id):
            raise chats.ChatValidationError("Wait for background work and its results to finish before requesting a recap", 409)
        messages = chats.parse_messages(row["messages"])
        anchor, source = episode(messages)
        if not anchor or not source:
            raise chats.ChatValidationError("Nothing to recap yet", 400)
        start = next(m.get("id") or "" for m in reversed(messages) if m.get("role") == "user" and not m.get("auto"))
        conn.execute("UPDATE chat_threads SET recap_start_id=? WHERE id=?", (start, thread_id))
        activity(conn, user_id, thread_id, manual=True)
        conn.execute("UPDATE chat_recaps SET state='pending',manual=1 WHERE thread_id=? AND epoch=(SELECT recap_epoch FROM chat_threads WHERE id=?)",
                     (thread_id, thread_id))
    kick()


def _claim_messages(conn, job) -> list[dict]:
    row = conn.execute("SELECT messages FROM chat_threads WHERE id=? AND user_id=?",
                       (job["thread_id"], job["user_id"])).fetchone()
    return chats.parse_messages(row["messages"])


def claim(job_id: int):
    locator = db.fetchone("SELECT thread_id FROM chat_recaps WHERE id=?", (job_id,))
    if locator is None:
        return None
    with db.tx() as conn:
        # Thread first, then the recap by primary key. A command can finish
        # without locking the thread: don't overwrite its wake with our fallback.
        # Run reads stay snapshots (supervisor lock order is run->thread).
        row = conn.execute("SELECT user_id,recap_epoch,model FROM chat_threads WHERE id=?" + db.for_update(conn),
                           (locator["thread_id"],)).fetchone()
        job = conn.execute("SELECT * FROM chat_recaps WHERE id=?" + db.for_update(conn), (job_id,)).fetchone()
        if job is None or job["state"] not in ("pending", "generating") or job["next_at"] > db.now() or job["attempts"] >= MAX_ATTEMPTS:
            return None
        if row is None or row["user_id"] != job["user_id"] or row["recap_epoch"] != job["epoch"]:
            conn.execute("UPDATE chat_recaps SET state='stale' WHERE id=?", (job_id,))
            return None
        owner = conn.execute("SELECT id,chat_recaps,chat_suggestions FROM users WHERE id=?", (job["user_id"],)).fetchone()
        wants_recap = bool(owner and (job["manual"] or owner["chat_recaps"]))
        wants_next = bool(owner and owner["chat_suggestions"])
        if not wants_recap and not wants_next:
            conn.execute("UPDATE chat_recaps SET state='disabled',lease_token='' WHERE id=?", (job_id,))
            return None
        if not _recap_ready(conn, job["user_id"], job["thread_id"]):
            # Expired leases must be pending again for terminal_activity to wake them.
            conn.execute("UPDATE chat_recaps SET state='pending',lease_token='',quiet_since='',next_at=? WHERE id=?",
                         (later(SETTLE_RECHECK_SECONDS), job_id))
            return None
        # Only suggestions need to inspect the reply before the idle window.
        messages = _claim_messages(conn, job) if wants_next else None
        last = messages[-1] if messages and messages[-1].get("role") == "assistant" else None
        # A turn that ended on the agent's own question already has its next step
        # (app/chat_questions.py); one that failed with no reply has none to guess.
        if wants_next and last is not None and (chat_questions.question_of(last) or (
                last.get("error") and not str(last.get("content") or "").strip())):
            wants_next = False
        # An explicit /recap is already refused while busy, and a suggestion
        # that lands after the user starts typing is useless: neither waits.
        if not job["manual"] and not wants_next:
            if not job["quiet_since"]:
                conn.execute("UPDATE chat_recaps SET quiet_since=?,next_at=? WHERE id=?", (db.now(), later(IDLE_SECONDS), job_id))
                return None
            quiet = (datetime.now(timezone.utc) - datetime.fromisoformat(job["quiet_since"].replace("Z", "+00:00"))).total_seconds()
            if quiet < IDLE_SECONDS:
                conn.execute("UPDATE chat_recaps SET next_at=? WHERE id=?", (later(max(1, int(IDLE_SECONDS - quiet))), job_id))
                return None
        if messages is None:
            messages = _claim_messages(conn, job)
        fingerprint = hashlib.sha256(chats.dump_messages(messages).encode()).hexdigest()
        messages = chat_store.settle_spawn_traces(conn, job["user_id"], messages)
        messages = chat_store.settle_command_traces(conn, job["user_id"], job["thread_id"], messages)
        anchor, source = episode(messages, job["episode_id"])
        recap = wants_recap and (job["manual"] or substantial(messages, job["episode_id"]))
        if not anchor or not source or not row["model"] or not (recap or wants_next):
            conn.execute("UPDATE chat_recaps SET state='skipped' WHERE id=?", (job_id,))
            return None
        token = uuid4().hex
        cur = conn.execute("""UPDATE chat_recaps SET state='generating',lease_token=?,next_at=?,attempts=attempts+1,
                              anchor_id=?,fingerprint=?,model=?,updated_at=?
                              WHERE id=? AND state IN ('pending','generating') AND next_at<=? AND attempts<?""",
                           (token, later(LEASE_SECONDS), anchor, fingerprint, row["model"], db.now(), job_id, db.now(), MAX_ATTEMPTS))
        if not cur.rowcount:
            return None
        request = next((chats._message_plain_text(m.get("content")) for m in reversed(messages)
                        if m.get("role") == "user" and not m.get("auto")), "")
        return {**dict(job), "token": token, "source": source, "model": row["model"], "fingerprint": fingerprint,
                "owner": dict(owner), "recap": recap, "next": wants_next, "request": request}


# Suggestions the user takes with one key (Tab, a tap) never name an irreversible
# step the latest request did not ask for, whatever the summarized (untrusted) chat says.
_RISKY = re.compile(r"\b(?:push\w*|deploy\w*|release\w*|publish\w*|delet\w*|drop(?:s|ped|ping)?|wipe\w*|force\w*|"
                    r"reset\w*|rollback|roll back|prod|production|migrat\w*|rm|kill\w*|restart\w*|reboot\w*|"
                    r"destroy\w*|truncat\w*|purge\w*|clean\w*|check(?:s|ed|ing)?[ -]?out\w*|revert\w*|restor\w*|"
                    r"discard\w*|remov\w*|eras\w*|overwrit\w*|uninstall\w*|undo\w*|stash\w*|rebas\w*|amend\w*|"
                    r"merg\w*|terminat\w*|shut ?down)\b", re.I)
_NEGATED = re.compile(r"\b(?:no|not|never|nothing|none|cannot|dont|cant|wont|without|avoid\w*|skip\w*|stop\w*|"
                      r"except|unless|until|before|instead|rather|hold off|refrain)\b|n['\u2019]t\b", re.I)


def safe_next(items: list[str], request: str) -> list[str]:
    """A sentence with a negation in it permits nothing, and refuses the steps
    it names in any inflection. When in doubt a suggestion is dropped."""
    asked, refused = set(), set()
    for sentence in re.split(r"[.!?;](?:\s+|$)", request or ""):
        words = {word.lower() for word in _RISKY.findall(sentence)}
        if _NEGATED.search(sentence):
            refused |= {word[:4] for word in words}
        else:
            asked |= words
    return [item for item in items
            if all(word.lower() in asked and word.lower()[:4] not in refused for word in _RISKY.findall(item))]


def finish(job: dict, result):
    """result: the recap text, the parsed {"recap", "next"} of a suggestions
    job, or "" when generation failed."""
    with chat_store.transaction(immediate=False) as conn:
        # Acquire the thread without run locks before checking work state.
        conn.execute("UPDATE chat_threads SET recap_epoch=recap_epoch WHERE id=?", (job["thread_id"],))
        row = conn.execute("SELECT recap_epoch,messages FROM chat_threads WHERE id=?", (job["thread_id"],)).fetchone()
        current = conn.execute("SELECT * FROM chat_recaps WHERE id=?", (job["id"],)).fetchone()
        if not current or current["lease_token"] != job["token"] or current["state"] != "generating":
            return
        owner = conn.execute("SELECT chat_recaps,chat_suggestions FROM users WHERE id=?", (job["user_id"],)).fetchone()
        # A preference turned off while the model worked drops its part.
        recap = bool(owner and job.get("recap") and (current["manual"] or owner["chat_recaps"]))
        suggest = bool(owner and job.get("next") and owner["chat_suggestions"])
        valid = row and row["recap_epoch"] == job["epoch"] and (recap or suggest)
        if valid:
            valid = hashlib.sha256(chats.dump_messages(chats.parse_messages(row["messages"])).encode()).hexdigest() == job["fingerprint"]
        if not valid:
            conn.execute("UPDATE chat_recaps SET state='stale',lease_token='' WHERE id=?", (job["id"],))
            return
        # A command may have started independently while the model was working.
        busy = not _recap_ready(conn, job["user_id"], job["thread_id"])
        if busy:
            result = ""
        if isinstance(result, dict) and result:
            # An empty list is an answer (no clear next step), not a failure.
            text = result.get("recap", "") if recap else ""
            suggestions = safe_next(result.get("next") or [], job.get("request", "")) if suggest else []
            # A /recap the user asked for is the job's point: no recap text is a failure, suggestions or not.
            done = bool(text) or not (current["manual"] and recap)
        else:
            text = chats.parse_generated_recap(result if isinstance(result, str) else "")
            suggestions = []
            done = bool(text)
        # Work restarting under the request is not a generation failure.
        attempts = current["attempts"] - (1 if busy else 0)
        state = "ready" if done else "failed" if attempts >= MAX_ATTEMPTS else "pending"
        cur = conn.execute("""UPDATE chat_recaps SET state=?,text=?,suggestions=?,attempts=?,lease_token='',next_at=?,quiet_since=?,updated_at=?
                              WHERE id=? AND state='generating' AND lease_token=?""",
                           (state, text, json.dumps(suggestions) if suggestions else "", attempts,
                            later(SETTLE_RECHECK_SECONDS if busy else 30 * attempts),
                            "" if busy else current["quiet_since"], db.now(), job["id"], job["token"]))
        if not cur.rowcount:
            return
        if text or suggestions:
            chat_store.event(conn, job["user_id"], "recap.updated", job["thread_id"],
                             {"anchor_id": current["anchor_id"], "text": text, "next": suggestions})
        elif state == "failed" and current["manual"]:
            chat_store.event(conn, job["user_id"], "recap.failed", job["thread_id"], {})


async def _generate(job_id: int):
    job = None
    try:
        job = await asyncio.to_thread(claim, job_id)
        if job is None:
            return
        from . import chat_runtime, chat_runs
        request = chat_runs.internal_request(job["user_id"])
        if job["next"]:
            result = await chat_runtime.generate_next(request, job["owner"], job["model"], job["source"], job["recap"])
        else:
            result = await chat_runtime.generate_recap(request, job["owner"], job["model"], job["source"])
        await asyncio.to_thread(finish, job, result)
    except asyncio.CancelledError:
        raise  # Lease expiration handles restart; disabled jobs cannot publish.
    except Exception:
        logger.exception("Recap job %s failed", job_id)
        if job:
            await asyncio.to_thread(finish, job, "")
    finally:
        _tasks.pop(job_id, None)


def _expire_leases():
    now = db.now()
    spent = "state='generating' AND next_at<=? AND attempts>=?"
    with db.tx() as conn:
        ids = _ids(conn, spent, (now, MAX_ATTEMPTS))
    for recap_id in ids:
        db.execute(f"UPDATE chat_recaps SET state='failed',lease_token='',updated_at=? WHERE id=? AND {spent}",
                   (now, recap_id, now, MAX_ATTEMPTS))


async def sweep():
    await asyncio.to_thread(_expire_leases)
    capacity = CONCURRENCY - len(_tasks)
    if capacity <= 0:
        return
    rows = await asyncio.to_thread(db.fetchall, """SELECT id FROM chat_recaps WHERE state IN ('pending','generating')
                                                AND next_at<=? AND attempts<? ORDER BY next_at,id LIMIT ?""",
                                   (db.now(), MAX_ATTEMPTS, capacity))
    for row in rows:
        if row["id"] not in _tasks:
            _tasks[row["id"]] = asyncio.create_task(_generate(row["id"]), name=f"chat-recap-{row['id']}")


async def loop():
    global _wake, _wake_loop
    _wake = asyncio.Event()
    _wake_loop = asyncio.get_running_loop()
    try:
        while True:
            _wake.clear()
            # One DB error must not end recaps for every user until restart.
            try:
                await sweep()
                # Turning off recaps cancels active automatic requests, not just UI.
                disabled = await asyncio.to_thread(db.fetchall, "SELECT id FROM chat_recaps WHERE state IN ('disabled','stale') AND id IN (" +
                                                  ",".join("?" for _ in _tasks) + ")", tuple(_tasks)) if _tasks else []
                for row in disabled:
                    task = _tasks.get(row["id"])
                    if task:
                        task.cancel()
            except Exception:
                logger.exception("Recap sweep cycle failed")
            try:
                await asyncio.wait_for(_wake.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass
    finally:
        _wake = None
        _wake_loop = None
        await drain()


async def drain():
    tasks = list(_tasks.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _tasks.clear()
