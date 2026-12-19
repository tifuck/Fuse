"""The assistant thread's memory (docs/assistant.md › Memory): the archive of
its settled messages, the dated observation log that stands in for what left
the verbatim tail, the rolling window that keeps the thread's blob bounded,
and the search behind recall_conversation.

Nothing here runs on its own: finish_run settles a finished turn (archive,
trim, maybe a background fold), chat_history.build overlays the log on the
compaction state, and the assistant's recall tool reads the archive.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re

from . import chat_schema, context_meter, db
from .context_meter import estimate_text

logger = logging.getLogger(__name__)

TAIL_TOKENS_HIGH = 128_000
TAIL_TOKENS_LOW = 96_000
TAIL_ROWS_HIGH = 480
TAIL_ROWS_LOW = 320
TAIL_MIN_USERS = 4
TRIM_AT = 600
TRIM_TO = 400
MAX_FOLDS = 8
WRITE_TIMEOUT_S = 90
WRITE_MAX_TOKENS = 4096
RECALL_MAX = 20
RECALL_DEFAULT = 10
RECALL_CHARS = 3000


# --- archive ---

def archive_text(row: dict) -> str:
    """Exact display text plus attachment names, tool names and action receipts.
    Never copy raw tool output (including signed proposal payloads)."""
    text = row.get("content") or ""
    if row.get("role") == "user":
        names = [str(item.get("name") or item.get("kind") or "file") for item in row.get("attachments") or []
                 if isinstance(item, dict)]
        return text + (f"\n[attachments: {', '.join(names)}]" if names else "")
    from .assistant_actions import ACTIONS

    counts: dict[str, int] = {}
    actions = []
    for trace in row.get("tools") or []:
        if isinstance(trace, dict) and trace.get("name") and not trace.get("parent"):
            name = trace["name"]
            counts[name] = counts.get(name, 0) + 1
            if name == "run_code" and trace.get("status") == "done":
                try:
                    results = json.loads(trace.get("output") or "{}")
                except (ValueError, TypeError, RecursionError):
                    continue
                if isinstance(results, dict) and isinstance(results.get("receipts"), list):
                    actions.extend(" ".join(text.split())[:300] for text in results["receipts"] if isinstance(text, str))
            if name in ACTIONS:
                detail = trace.get("error") or trace.get("preview") or ""
                actions.append(f"{name} ({trace.get('status') or 'unknown'}): {' '.join(detail.split())[:300]}")
    if counts:
        line = ", ".join(name + (f" \u00d7{count}" if count > 1 else "") for name, count in counts.items())
        text = (text + "\n" if text else "") + f"[tools: {line}]"
    if actions:
        text += "\n[actions: " + "; ".join(actions[-5:]) + "]"
    return text


def _fold_text(text: str, role: str) -> str:
    """Keep action receipts ahead of the rolling strategy's reply clip."""
    if role == "assistant":
        body, marker, receipt = text.rpartition("\n[actions: ")
        if marker and receipt.endswith("]"):
            return marker.lstrip() + receipt + "\n" + body
    return text


def _archivable(row: dict) -> bool:
    return (row.get("role") in ("user", "assistant") and not row.get("auto") and bool(row.get("id"))
            and bool(archive_text(row).strip()))


def _stamps(rows: list[dict]) -> dict[str, str]:
    """created_at per row: a reply's endedAt, its user row's too, else now."""
    now, out, waiting = db.now(), {}, []
    for row in rows:
        if row.get("role") == "user":
            waiting.append(row["id"])
            continue
        at = str(row.get("endedAt") or "")[:19]
        at = at + "Z" if at else now
        for ident in [*waiting, row["id"]]:
            out[ident] = at
        waiting = []
    out.update({ident: now for ident in waiting})
    return out


def _by_id(conn, thread_id, ids, columns: str) -> dict[str, dict]:
    found = {}
    for start in range(0, len(ids), 400):
        batch = ids[start:start + 400]
        for row in conn.execute(f"SELECT message_id,{columns} FROM assistant_messages WHERE thread_id=? AND message_id IN ("
                                + ",".join("?" for _ in batch) + ")", (thread_id, *batch)).fetchall():
            found[row["message_id"]] = row
    return found


def _archive(conn, user_id, thread_id, rows: list[dict]) -> None:
    rows = [row for row in rows if _archivable(row)]
    if not rows:
        return
    stored = _by_id(conn, thread_id, [row["id"] for row in rows], "text")
    seq = conn.execute("SELECT COALESCE(MAX(seq),0) AS top FROM assistant_messages WHERE thread_id=?",
                       (thread_id,)).fetchone()["top"]
    stamps = _stamps(rows)
    for row in rows:
        text = archive_text(row)
        if row["id"] not in stored:
            seq += 1
            conn.execute("INSERT INTO assistant_messages(user_id,thread_id,message_id,seq,role,created_at,text) "
                         "VALUES(?,?,?,?,?,?,?)", (user_id, thread_id, row["id"], seq, row["role"], stamps[row["id"]], text))
        elif stored[row["id"]]["text"] != text:
            conn.execute("UPDATE assistant_messages SET text=? WHERE thread_id=? AND message_id=?",
                         (text, thread_id, row["id"]))


# --- window ---

def _tail_limits(thread, user_id) -> tuple[int, int]:
    """Use the window measured for this thread, including any override. Leave
    at least half for notes, instructions, the next request, tools and output."""
    from . import context_compact

    state = context_compact.parse_state(thread["compaction"])
    meter = state["meter"]
    model = thread["model"]
    window = state["window_override"] or (meter.get("limit") if meter.get("model") == model else None)
    if type(window) is not int or window <= 0:
        window = context_meter.window_for(model, user_id=user_id)
    high = min(TAIL_TOKENS_HIGH, window // 2)
    return high, min(TAIL_TOKENS_LOW, high * 3 // 4)


def row_tokens(row: dict) -> int:
    """About what a display row costs once replayed (its tool traces included)."""
    content = chat_schema.model_content(row.get("content"), row.get("attachments"))
    cost = context_meter.ROLE_OVERHEAD + context_meter.estimate_content(content)
    for trace in row.get("tools") or []:
        if isinstance(trace, dict):
            cost += 8 + estimate_text(max((str(trace.get(k) or "") for k in ("output", "preview", "summary")), key=len))
    return cost


def _over(rows: list[dict], tokens: int, count: int) -> bool:
    return len(rows) > count or sum(row_tokens(row) for row in rows) > tokens


def _index(messages: list[dict], ident) -> int | None:
    return next((i for i, msg in enumerate(messages) if ident and msg.get("id") == ident), None)


def fold_index(conn, thread_id, messages: list[dict], memory) -> int | None:
    """Index of the newest row the log covers: its fold point, else (an edit
    removed that row) the newest row archived at or before through_seq, else
    None."""
    if memory is None:
        return None
    found = _index(messages, memory["through_id"])
    if found is not None or not memory["through_seq"]:
        return found
    seqs = _by_id(conn, thread_id, [msg["id"] for msg in messages if msg.get("id")], "seq")
    covered = [i for i, msg in enumerate(messages)
               if msg.get("id") in seqs and seqs[msg["id"]]["seq"] <= memory["through_seq"]]
    return covered[-1] if covered else None


def _lock_memory(conn, user_id, thread_id):
    conn.execute("INSERT OR IGNORE INTO assistant_memory(thread_id,user_id,log,version,updated_at) VALUES(?,?,'',1,?)",
                 (thread_id, user_id, db.now()))
    return conn.execute("SELECT log,through_id,through_seq FROM assistant_memory WHERE thread_id=? AND user_id=?"
                        + db.for_update(conn), (thread_id, user_id)).fetchone()


def _with_receipts(notes: str, batch: list[dict]) -> str:
    """Keep recent action outcomes even if the writer returned only user quotes."""
    from . import context_compact as compact

    receipts = []
    for row in batch:
        if row["role"] == "assistant" and row["content"].startswith("[actions: "):
            line = compact._NOTES_TAG.sub("", row["content"][:2000].partition("\n")[0])
            if line not in notes:
                receipts.append(f"- {row['at'][:10]}: {line}")
    notes = "\n".join([notes, *receipts[-5:]])
    if len(notes) > compact.LOG_MAX_CHARS:
        notes = notes[-compact.LOG_MAX_CHARS:].partition("\n")[2]
    return notes


def _recover(conn, user_id, thread_id, seq, *, prior="", since=0):
    """Rebuild bounded notes from the archive without a model under the lock.
    Used for an invalidated log or when the writer has fallen behind trimming."""
    from . import context_compact as compact

    rows = conn.execute("SELECT message_id,role,created_at,CASE WHEN role='user' THEN substr(text,1,1000) "
                        "ELSE substr(text,-2000) END AS content FROM assistant_messages "
                        "WHERE thread_id=? AND user_id=? AND seq>? AND seq<=? ORDER BY seq DESC LIMIT 100",
                        (thread_id, user_id, since, seq)).fetchall()
    notes = prior
    if rows:
        batch = [{"role": r["role"], "content": _fold_text(r["content"], r["role"]), "at": r["created_at"]}
                 for r in reversed(rows)]
        notes = (prior + "\n" + compact.fallback_notes(batch, db.now()[:10])).strip()
        notes = _with_receipts(notes, batch)
    conn.execute("UPDATE assistant_memory SET log=?,through_id=?,through_seq=?,version=version+1,updated_at=? "
                 "WHERE thread_id=? AND user_id=?",
                 (notes, rows[0]["message_id"] if rows else "", seq, db.now(), thread_id, user_id))


def invalidate_edited(conn, user_id, thread_id, before: list[dict], after: list[dict]) -> None:
    """Reconcile a transcript edit under its thread lock, before rebuilding history."""
    first = 0
    for old, new in zip(before, after):
        if (old["id"] != new["id"] or old["role"] != new["role"] or old.get("auto") != new.get("auto")
                or archive_text(old) != archive_text(new)):
            break
        first += 1
    if first < len(before):
        # Fence a fold already being written, even the first (version 0).
        memory = _lock_memory(conn, user_id, thread_id)
        through = fold_index(conn, thread_id, before, memory)
        if through is not None and first <= through:
            # The old log may mention the edit. Rebuild only what precedes
            # the live window; everything inside it can replay verbatim.
            stored = _by_id(conn, thread_id, [row["id"] for row in before], "seq")
            start = min((item["seq"] for item in stored.values()), default=1)
            _recover(conn, user_id, thread_id, start - 1)
        else:
            conn.execute("UPDATE assistant_memory SET version=version+1,updated_at=? WHERE thread_id=? AND user_id=?",
                         (db.now(), thread_id, user_id))
        # Rebuild just the edited suffix in its new order. Trimmed rows that
        # precede the display window still belong to the archive.
        ids = [row["id"] for row in before[first:]]
        conn.execute("DELETE FROM assistant_messages WHERE thread_id=? AND user_id=? AND message_id IN ("
                     + ",".join("?" for _ in ids) + ")", (thread_id, user_id, *ids))
    if _by_id(conn, thread_id, [row["id"] for row in after[first:]], "seq"):
        raise chat_schema.ChatValidationError("Message id already belongs to older assistant history", 409)
    _archive(conn, user_id, thread_id, after[first:])


def trim_cut(messages: list[dict], through: int | None) -> int:
    """How many head rows a completed turn may drop: down to TRIM_TO once past
    TRIM_AT, at a user row, never past the fold point (so only folded,
    archived rows go)."""
    if through is None or len(messages) <= TRIM_AT:
        return 0
    cut = min(len(messages) - TRIM_TO, through)
    while cut > 0 and messages[cut].get("role") != "user":
        cut -= 1
    return cut


def fold_cut(rows: list[dict], tokens: int | None = None) -> int:
    """Oldest user row fitting both tail budgets, keeping the newest turns."""
    if tokens is None:
        tokens = TAIL_TOKENS_LOW
    users = [i for i, row in enumerate(rows) if row.get("role") == "user"]
    if len(users) <= TAIL_MIN_USERS:
        return 0
    limit = users[-TAIL_MIN_USERS]
    suffix = [0] * (len(rows) + 1)
    for i in range(len(rows) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + row_tokens(rows[i])
    for cut in users:
        if cut >= limit or (suffix[cut] <= tokens and len(rows) - cut <= TAIL_ROWS_LOW):
            return min(cut, limit)
    return limit


def settle(conn, user_id, thread_id, messages: list[dict], *, trim: bool) -> tuple[list[dict], int, bool]:
    """A finished turn of the assistant thread, inside finish_run's transaction
    (thread row locked): archive its rows, trim the blob when trim (completed
    turns only), and say whether a fold is due. Returns (messages, rows cut,
    fold due)."""
    memory = conn.execute("SELECT t.model,t.compaction,m.through_id,m.through_seq FROM chat_threads t "
                          "LEFT JOIN assistant_memory m ON m.thread_id=t.id AND m.user_id=t.user_id "
                          "WHERE t.id=? AND t.user_id=?", (thread_id, user_id)).fetchone()
    high, _ = _tail_limits(memory, user_id)
    through = fold_index(conn, thread_id, messages, memory)
    unfolded = messages[through + 1:] if through is not None else messages
    _archive(conn, user_id, thread_id, unfolded)
    cut = trim_cut(messages, through) if trim else 0
    if trim and not cut and len(messages) > TRIM_AT:
        # Don't let a stalled background writer run the thread into MSG_MAX.
        # The emergency checkpoint fences any fold still in flight.
        cut = trim_cut(messages, len(messages) - 1)
        if cut:
            memory = _lock_memory(conn, user_id, thread_id)
            stored = _by_id(conn, thread_id, [row["id"] for row in messages[:cut]], "seq")
            since = memory["through_seq"]
            seq = max([since, *(item["seq"] for item in stored.values())])
            if seq > since:
                _recover(conn, user_id, thread_id, seq, prior=memory["log"], since=since)
            unfolded = messages[cut:]
    return messages[cut:], cut, _over(unfolded, high, TAIL_ROWS_HIGH)


def shift_cutoffs(request: dict, cut: int) -> dict:
    """The run request with its display boundaries renumbered after a trim."""
    cutoffs = [{**item, "display": item["display"] - cut} for item in request.get("history_cutoffs") or []
               if isinstance(item, dict) and type(item.get("display")) is int and item["display"] - cut > 0]
    return {**request, "history_cutoffs": cutoffs}


# --- the log in the model request ---

def overlay(conn, user_id, thread_id, state: dict, messages: list[dict], kind=None) -> dict:
    """The compaction state an assistant thread with memory projects from: its
    log as the one checkpoint (chat_history.build). kind: the thread's, when
    the caller has it (saves a read on every other chat's turn)."""
    if thread_id is None or kind not in (None, "assistant"):
        return state
    if kind is None:
        thread = conn.execute("SELECT kind FROM chat_threads WHERE id=? AND user_id=?", (thread_id, user_id)).fetchone()
        if thread is None or thread["kind"] != "assistant":
            return state
    memory = conn.execute("SELECT log,through_id,through_seq,version FROM assistant_memory WHERE thread_id=? AND user_id=?",
                          (thread_id, user_id)).fetchone()
    if memory is None or not (memory["log"] or "").strip():
        return state
    checkpoint = {"id": f"memory-{memory['version']}", "summary": memory["log"], "strategy": "rolling",
                  "trigger": "auto", "provider": False}
    through = fold_index(conn, thread_id, messages, memory)
    if through is None:
        # Nothing the log covers is left: it precedes the whole blob.
        checkpoint["id"] += "-all"
    else:
        checkpoint["through_message_id"] = messages[through]["id"]
        if messages[through]["id"] != memory["through_id"]:
            # The fold point was edited away: the newest covered row stands in.
            checkpoint["id"] += "@" + messages[through]["id"]
    return {**state, "checkpoints": [checkpoint]}


def overlaid(state: dict) -> str:
    """The memory checkpoint id overlay put on state, or ''."""
    last = (state.get("checkpoints") or [{}])[-1]
    return str(last.get("id") or "") if last.get("strategy") == "rolling" else ""


def as_built(state: dict, info: dict | None) -> dict:
    """state stamped with the memory id a turn was built with (finalize), so
    its retained envelope names the log it actually sent."""
    ident = (info or {}).get("memory")
    if not ident:
        return state
    return {**state, "checkpoints": [{"id": ident, "summary": "-", "strategy": "rolling"}]}


# --- folding ---

def _plan(user_id, thread_id, *, continuing=False) -> dict | None:
    """The next fold of an assistant thread, or None when its tail is short."""
    from . import chats, context_compact as compact

    # Read the version first: an edit after this point must fail _save's version check.
    memory = db.fetchone("SELECT log,through_id,through_seq,version FROM assistant_memory WHERE thread_id=? AND user_id=?",
                         (thread_id, user_id))
    thread = db.fetchone("SELECT messages,model,compaction FROM chat_threads WHERE id=? AND user_id=? AND kind='assistant'",
                         (thread_id, user_id))
    if thread is None:
        return None
    messages = chats.parse_messages(thread["messages"])
    log, through_seq, version = (memory["log"], memory["through_seq"], memory["version"]) if memory else ("", 0, 0)
    with db.tx() as conn:
        through = fold_index(conn, thread_id, messages, memory)
    rows = messages[through + 1:] if through is not None else messages
    high, low = _tail_limits(thread, user_id)
    limits = (low, TAIL_ROWS_LOW) if continuing else (high, TAIL_ROWS_HIGH)
    if not _over(rows, *limits):
        return None
    span = rows[:fold_cut(rows, low)]
    with db.tx() as conn:
        archived = _by_id(conn, thread_id, [row["id"] for row in span], "seq,role,created_at,text")
    end = size = 0
    for index, row in enumerate(span):
        if row.get("role") == "user":
            end = index
        item = archived.get(row["id"])
        if item is None:
            if _archivable(row):
                break  # not settled yet: its turn stays in the tail
            continue
        if item["seq"] <= through_seq:
            continue
        # Budget RollingStrategy.fold's actual lines, including separators.
        # Its tail clip must never drop rows the new checkpoint would cover.
        role = item["role"]
        cap = compact._FOLD_USER_CHARS if role == "user" else compact._FOLD_REPLY_CHARS
        text = compact._clip_line(_fold_text(item["text"], role).strip(), cap)
        text = compact._CONVERSATION_CLOSE.sub(r"<\\/", text)
        size += (1 if size else 0) + len(f"[{item['created_at'][:16]}] {role}: {text}")
        if size > compact.FOLD_INPUT_CHARS:
            # Prefer whole exchanges. A single oversized exchange must still
            # make progress, without the strategy clipping an earlier row.
            end = end or index or 1
            break
    else:
        end = len(span)
    if not end:
        return None
    # Rows at or before through_seq are in the log already (an edit removed
    # the fold point, so the blob starts before it).
    picked = [archived[row["id"]] for row in span[:end]
              if row["id"] in archived and archived[row["id"]]["seq"] > through_seq]
    return {"log": log, "version": version, "through_id": span[end - 1]["id"],
            "through_seq": max([through_seq, *(item["seq"] for item in picked)]),
            "rows": [{"role": item["role"], "content": _fold_text(item["text"], item["role"]), "at": item["created_at"]}
                     for item in picked]}


def _save(user_id, thread_id, plan: dict, log: str) -> bool:
    """Write a fold unless another one landed since its plan was read."""
    args = (log, plan["through_id"], plan["through_seq"], db.now())
    with db.tx() as conn:
        if plan["version"]:
            cur = conn.execute("UPDATE assistant_memory SET log=?,through_id=?,through_seq=?,updated_at=?,version=version+1 "
                               "WHERE thread_id=? AND user_id=? AND version=?", (*args, thread_id, user_id, plan["version"]))
        else:
            if conn.execute("SELECT 1 FROM chat_threads WHERE id=? AND user_id=?" + db.for_update(conn),
                            (thread_id, user_id)).fetchone() is None:
                return False  # deleted meanwhile
            cur = conn.execute("INSERT OR IGNORE INTO assistant_memory(log,through_id,through_seq,updated_at,version,thread_id,user_id) "
                               "VALUES(?,?,?,?,1,?,?)", (*args, thread_id, user_id))
        return bool(cur.rowcount)


async def fold(user_id, thread_id, *, write=None) -> int:
    """Fold the thread's oldest unfolded rows into its log until the tail is
    short again (at most MAX_FOLDS calls). Returns how many folds landed."""
    from .context_compact import STRATEGIES

    if write is None:
        async def write(system, text):
            return await write_notes(user_id, system, text)
    done = 0
    for _ in range(MAX_FOLDS):
        plan = await asyncio.to_thread(_plan, user_id, thread_id, continuing=bool(done))
        if plan is None:
            break
        log = await STRATEGIES["rolling"].fold(plan["rows"], log=plan["log"], write=write)
        log = _with_receipts(log, plan["rows"])
        if not await asyncio.to_thread(_save, user_id, thread_id, plan, log):
            break
        done += 1
    return done


_fold_tasks: dict[int, asyncio.Task] = {}
_fold_again: set[int] = set()


def schedule_fold(user_id, thread_id) -> None:
    """Fold in the background, one task per thread (a request while one runs
    makes it look again). Safe from any thread: off the event loop it hops to
    the run supervisor's loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        from . import chat_runs

        loop = chat_runs._worker_loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(schedule_fold, user_id, thread_id)
        return
    key = int(thread_id)
    task = _fold_tasks.get(key)
    if task is not None and not task.done():
        _fold_again.add(key)
        return

    async def run():
        try:
            while True:
                _fold_again.discard(key)
                try:
                    await fold(int(user_id), key)
                except Exception:
                    logger.warning("Assistant memory fold failed for thread %s", key, exc_info=True)
                if key not in _fold_again:
                    break
        finally:
            _fold_tasks.pop(key, None)

    _fold_tasks[key] = loop.create_task(run(), name=f"assistant-fold-{key}")


async def write_notes(user_id: int, system: str, text: str, *, model: str = "") -> str:
    """One cheap model call: context_summarizer_model, else model (else the
    assistant's default model). '' when every candidate fails."""
    from . import accounts, assistant_brain
    from .config import settings

    owner = await asyncio.to_thread(accounts.get_user, user_id)
    if owner is None:
        return ""
    fallback = model or await asyncio.to_thread(assistant_brain.default_model, user_id)
    for candidate in dict.fromkeys(m for m in ((settings.context_summarizer_model or "").strip(), fallback) if m):
        try:
            async with asyncio.timeout(WRITE_TIMEOUT_S):
                raw = await _write_once(user_id, dict(owner), candidate, system, text)
        except TimeoutError:
            logger.warning("Assistant memory call timed out model=%s", candidate)
            continue
        if raw.strip():
            return raw
    return ""


async def _write_once(user_id, owner, model, system, text) -> str:
    from fastapi import HTTPException

    from . import api, chat_runs, chat_runtime

    body = {"model": model, "stream": False, "max_tokens": WRITE_MAX_TOKENS,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}]}
    try:
        _user, src, upstream, requested, result = await api.invoke_chat(
            chat_runs.internal_request(user_id), owner, body, cheap_reasoning=True)
    except HTTPException as exc:
        logger.warning("Assistant memory call refused model=%s status=%s", model[:100], exc.status_code)
        return ""
    except Exception:
        logger.exception("Assistant memory call failed")
        return ""
    if result.status != 200:
        await asyncio.to_thread(
            api._safe_record_usage, _user["id"], src.source_id, result.credential_id, upstream, result.usage,
            key_id=_user.get("key_id"), provider=src.type_id, requested_model=requested,
            request_status="failed", count_request=True)
        logger.warning("Assistant memory call failed upstream model=%s status=%s", requested[:100], result.status)
        return ""
    summary = None
    try:
        async with contextlib.aclosing(chat_runtime._consume_round(result, _user, src, upstream, requested)) as provider:
            async for kind, payload in provider:
                if kind == "done":
                    summary = payload
    except Exception:
        logger.exception("Assistant memory response failed")
        return ""
    if not summary or summary.get("error") or summary.get("calls"):
        return ""
    return str(summary.get("content") or "")


# --- recall ---

_WHEN = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?Z?)?")


def _when(value, name: str) -> str | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not _WHEN.fullmatch(text):
        raise ValueError(f"{name} must be a date (YYYY-MM-DD) or an ISO time")
    return text.replace(" ", "T").rstrip("Z")


def recall(user_id: int, *, query=None, before=None, after=None, limit=None) -> list[dict]:
    """Archived messages of the user's assistant thread, oldest first:
    matching query (FULLTEXT, else a substring), before (exclusive) and after
    (inclusive) a date or time; without a query the newest before before, or
    the oldest after after when only after is given. Raises ValueError."""
    try:
        limit = int(limit or RECALL_DEFAULT)
    except (TypeError, ValueError):
        limit = RECALL_DEFAULT
    limit = max(1, min(limit, RECALL_MAX))
    before, after = _when(before, "before"), _when(after, "after")
    where, args = ["user_id=%s"], [int(user_id)]
    if before:
        where.append("created_at<%s")
        args.append(before)
    if after:
        where.append("created_at>=%s")
        args.append(after)
    words = " ".join(str(query or "").split())[:300]
    sql = "SELECT seq,role,created_at,`text` FROM assistant_messages WHERE " + " AND ".join(where)
    with db.tx() as conn:
        if words:
            match = "MATCH(`text`) AGAINST(%s IN NATURAL LANGUAGE MODE)"
            rows = conn.native(f"{sql} AND {match} ORDER BY {match} DESC, seq DESC LIMIT {limit}",
                               (*args, words, words)).fetchall()
            if not rows:
                like = "%" + re.sub(r"([\\%_])", r"\\\1", words) + "%"
                rows = conn.native(f"{sql} AND `text` LIKE %s ORDER BY seq DESC LIMIT {limit}", (*args, like)).fetchall()
        else:
            order = "ASC" if after and not before else "DESC"
            rows = conn.native(f"{sql} ORDER BY created_at {order}, seq {order} LIMIT {limit}", tuple(args)).fetchall()
    return sorted((dict(row) for row in rows), key=lambda row: (row["created_at"], row["seq"]))


def recall_lines(rows: list[dict]) -> str:
    lines = []
    for row in rows:
        text = row["text"]
        if len(text) > RECALL_CHARS:
            text = text[:RECALL_CHARS] + f" [clipped, {len(row['text'])} chars total]"
        who = "user" if row["role"] == "user" else "you"
        lines.append(f"[{row['created_at'][:16].replace('T', ' ')}] {who}: {text}")
    return "\n".join(lines)
