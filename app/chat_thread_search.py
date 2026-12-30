"""Lazy, revision-keyed index of what a thread's messages actually say."""
from __future__ import annotations

import re

from . import db
from .push import _redact_secrets
from .chat_threads import _messages, _message_text, _clip, _SNIPPET_HEAD


# Bound the index even for pasted code or random data. NULL grams means
# always check the visible text, never a partially indexed document.
_MAX_GRAMS = 8192
_BATCH_BYTES = 2 * 1024 * 1024
_BATCH_ROWS = 64


def _token(gram: bytes) -> str:
    # Fixed-length ASCII tokens keep punctuation, stopwords and one-letter
    # queries searchable with InnoDB's ordinary full-text parser.
    return "g" + gram.hex().ljust(6, "z")


def _project(raw: str) -> tuple[str, bool]:
    lines = []
    lossless = True
    for msg in _messages(raw):
        if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant") or msg.get("auto"):
            continue
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        text = _message_text(msg)
        if text:
            lines.append(text)
        # Recall searches uncleaned Markdown and final reports, with Unicode
        # case matching. Only plain, identical projections can rule out hits.
        if lossless and (msg.get("segments") or not content.isascii() or text != _redact_secrets(content).strip()):
            lossless = False
    return "\n".join(lines).encode(errors="replace").decode(), lossless


def _grams(body: str) -> str | None:
    raw = body.lower().encode()
    grams = set()
    for start in range(0, len(raw), _SNIPPET_HEAD):
        # Find all overlapping grams using aligned slices; the extra two
        # bytes cover trigrams straddling a chunk boundary.
        chunk = raw[start:start + _SNIPPET_HEAD + 2].replace(b"\n", b" ")
        for size in (3, 2, 1):
            for offset in range(size):
                grams.update(re.findall(b"." * size, chunk[offset:]))
            if len(grams) > _MAX_GRAMS:
                return None
    return " ".join(_token(gram) for gram in grams if b" " not in gram)


def _query(word: str) -> str:
    # A few necessary grams bound the work even for very long words. The
    # exact substring check below also rejects grams in the wrong order.
    raw = word.encode()
    middle = max(0, (len(raw) - 3) // 2)
    grams = dict.fromkeys((raw[:3], raw[-3:], raw[middle:middle + 3]))
    return " ".join("+" + _token(gram) for gram in grams)


def _candidates(user_id, words):
    tests = ", ".join(f"MATCH(s.grams) AGAINST(%s IN BOOLEAN MODE) AS hit{i}" for i in range(len(words)))
    with db.tx() as conn:
        rows = conn.native(
            f"""SELECT t.id, t.revision, t.archived, t.title, p.name, h.alias,
                       s.thread_id IS NULL AS stale,
                       (s.grams IS NULL OR 7 NOT BETWEEN @@innodb_ft_min_token_size AND @@innodb_ft_max_token_size
                        OR @@innodb_ft_server_stopword_table IS NOT NULL
                        OR @@innodb_ft_user_stopword_table IS NOT NULL) AS unfiltered, {tests}
                FROM chat_threads t
                LEFT JOIN chat_thread_search s ON s.thread_id=t.id AND s.revision=t.revision
                LEFT JOIN user_hosts h ON h.id=t.host_id AND h.user_id=t.user_id
                LEFT JOIN user_projects p ON p.id=t.project_id AND p.user_id=t.user_id
                WHERE t.user_id=%s AND t.archived IN (0,1)
                ORDER BY t.updated_at DESC, t.id DESC""",
            (*map(_query, words), user_id),
        ).fetchall()
    ranked = []
    for row in rows:
        shown = " ".join(row[key] or "" for key in ("title", "name", "alias")).lower()
        needed = [word for word in words if word not in shown]
        if row["unfiltered"] or all(row[f"hit{i}"] for i, word in enumerate(words) if word in needed):
            row["needed"] = needed
            ranked.append(row)
    ranked.sort(key=lambda r: len(r["needed"]))
    return ranked


def _read(user_id, batch, *, sizes=False):
    # Keep the transcript entirely out of warm reads, even the sizing query.
    for stale in (False, True):
        ids = [row["id"] for row in batch if row["stale"] == stale]
        if not ids:
            continue
        source = "t.messages" if stale else "s.body"
        column = f"LENGTH({source}) AS n" if sizes else f"{source} AS body"
        join = "" if stale else "JOIN chat_thread_search s ON s.thread_id=t.id AND s.revision=t.revision"
        rows = db.fetchall(
            f"""SELECT t.id, t.revision, {column} FROM chat_threads t {join}
                WHERE t.user_id=? AND t.id IN ({','.join('?' * len(ids))})""",
            (user_id, *ids),
        )
        for row in rows:
            yield stale, row


def _batches(user_id, rows):
    by_id = {r["id"]: r["n"] for _, r in _read(user_id, rows, sizes=True)}
    batch, size = [], 0
    for row in rows:
        n = by_id.get(row["id"], 0)
        if batch and size + n > _BATCH_BYTES:
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += n
    if batch:
        yield batch


def _bodies(user_id, batch):
    bodies = {}
    pending = []
    for stale, row in _read(user_id, batch):
        body = row["body"]
        if stale:
            body, lossless = _project(body)
            grams = _grams(body)
            # Older entries lack the marker and must not prune recall searches.
            if lossless and grams is not None:
                grams = "recall1 " + grams
            pending.append((row["id"], row["revision"], body, grams))
        bodies[row["id"], row["revision"]] = body
    if pending:
        # Check the revision under the INSERT's lock, in a consistent order
        # across concurrent searches. Never resurrect deleted or edited text.
        with db.tx() as conn:
            for ident, revision, body, grams in sorted(pending):
                conn.native(
                    """INSERT INTO chat_thread_search(thread_id, revision, body, grams)
                        SELECT t.id, t.revision, %s, %s FROM chat_threads t
                        WHERE t.id=%s AND t.user_id=%s AND t.revision=%s
                        ON DUPLICATE KEY UPDATE revision=VALUES(revision), body=VALUES(body), grams=VALUES(grams)""",
                    (body, grams, ident, user_id, revision),
                )
    return bodies


def search(user_id, words, limit):
    """Rank metadata first. Refresh only as far as necessary to fill each
    list. Batches cap memory use, not the number of searchable threads."""
    ranked = _candidates(user_id, words)
    hits = {}
    counts = [0, 0]
    for start in range(0, len(ranked), _BATCH_ROWS):
        page = [r for r in ranked[start:start + _BATCH_ROWS] if counts[r["archived"]] < limit]
        if not page:
            continue
        for batch in _batches(user_id, page):
            batch = [r for r in batch if counts[r["archived"]] < limit]
            if not batch:
                continue
            bodies = _bodies(user_id, batch)
            for row in batch:
                key = (row["id"], row["revision"])
                if counts[row["archived"]] >= limit or key not in bodies:
                    continue
                body = bodies[key]
                if row["needed"]:
                    lower = body.lower()
                    if not all(w in lower for w in row["needed"]):
                        continue
                snippet = ""
                for text in body.split("\n"):
                    lower = text.lower()
                    for word in row["needed"] or words:
                        idx = lower.find(word)
                        if idx >= 0:
                            snippet = _clip(text, idx, word)
                            break
                    if snippet:
                        break
                hits[key] = snippet
                counts[row["archived"]] += 1
    return hits
