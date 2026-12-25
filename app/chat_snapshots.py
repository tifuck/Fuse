"""Storage of live snapshots. Requeue and finalization fold both parts back
into ordinary messages and requests in the same transaction as the status change.
"""
from __future__ import annotations

import hashlib
import json

from . import chat_tx


# A base is a full checkpoint, never another delta. Cache only the lengths and
# fingerprints of its appendable fields, not a second copy of every live run.
_bases: dict[str, tuple[str, int, dict, tuple | None]] = {}
_MIN_BASE = 64 * 1024
_FIELDS = ("content", "reasoning", "tools", "segments")


def thread_change(conn, locked, messages):
    """SET fragment and bindings for a thread locked by this transaction.

    Send only the changed tail of a large display snapshot. Keep the column
    readable by older servers; InnoDB still materializes the resulting LONGTEXT.
    Compare serialized bytes, not message IDs: edits and normalization can
    change an earlier row without changing its ID.
    """
    raw = locked["messages"]
    text = chat_tx.dumps(messages)
    if (isinstance(raw, str) and len(raw) >= _MIN_BASE and len(text) >= _MIN_BASE
            and hasattr(conn, "packet_limit") and len(text) < conn.packet_limit()):
        # Typically an append (replace ']') or replacement of the final
        # assistant placeholder. A larger edit can use a full write.
        for trim in (1, 4096):
            keep = len(raw) - trim
            if keep < len(text) and text.startswith(raw[:keep]):
                return "messages=CONCAT(LEFT(messages,?),?)", (keep, text[keep:])
    return "messages=?", (text,)


def _prefix(value):
    return hashlib.sha256(chat_tx.dumps(value).encode("ascii")).digest()


def forget(run_id):
    _bases.pop(run_id, None)


def message_changes(row, message, text):
    """A bounded suffix for a growing reply; rebase on edits or cache misses."""
    digest = hashlib.md5(text.encode("ascii")).hexdigest()
    if digest == (row["message_version"] or row["message_digest"]):
        return {}
    ident = row["id"]
    base = _bases.get(ident)
    if base and base[0] == row["message_digest"] and len(text) >= _MIN_BASE:
        lengths, tail = {}, dict(message)
        for key, (n, signature) in base[2].items():
            value = message.get(key)
            if isinstance(value, (str, list)) and len(value) >= n and _prefix(value[:n]) == signature:
                lengths[key] = n
                tail[key] = value[n:]
        # A long text answer is stored twice: as content/reasoning and in
        # the trailing display segment. Keep only its new text in both places.
        if base[3] and tail.get("segments"):
            index, n, signature = base[3]
            part = tail["segments"][0]
            value = part.get("text")
            if (lengths.get("segments", 0) == index and isinstance(value, str)
                    and len(value) >= n and _prefix(value[:n]) == signature):
                lengths["segment_text"] = n
                tail["segments"] = [{**part, "text": value[n:]}, *tail["segments"][1:]]
        if lengths:
            patch = chat_tx.dumps([lengths, tail])
            if len(patch) <= max(16 * 1024, base[1] // 8) and len(patch) < len(text) // 2:
                return {"message_delta": patch, "message_version": digest}

    if len(text) >= _MIN_BASE:
        fields = {}
        for key in _FIELDS:
            value = message.get(key)
            if not value or not isinstance(value, (str, list)):
                continue
            # The trailing segment grows with the next token; an unfinished
            # tool can still be replaced by its completion.
            n = len(value)
            if key == "segments" or (key == "tools" and value[-1].get("status") in ("running", "progress", "queued")):
                n -= 1
            if n:
                fields[key] = (n, _prefix(value[:n]))
        segments = message.get("segments") or []
        last = segments[-1].get("text") if segments else None
        segment = (len(segments) - 1, len(last), _prefix(last)) if isinstance(last, str) and last else None
        _bases[ident] = digest, len(text), fields, segment
    else:
        forget(ident)
    changes = {"message": text}
    if row["message_version"]:
        changes.update(message_delta=None, message_version=None)
    return changes


def message(row):
    base = json.loads(row["message"] or "{}")
    if not row.get("message_delta"):
        return base
    lengths, tail = json.loads(row["message_delta"])
    prefix = lengths.pop("segment_text", 0)
    if prefix:
        tail["segments"][0]["text"] = base["segments"][-1]["text"][:prefix] + tail["segments"][0]["text"]
    for key, n in lengths.items():
        tail[key] = base[key][:n] + tail[key]
    return tail


def save_prompt(request, text, changes):
    """Keep a digest in the guarded request, so a changed prompt also
    invalidates an in-flight checkpoint without resending the prompt on every
    counter or meter update."""
    digest = hashlib.sha256(text.encode("ascii")).hexdigest()
    request.pop("prompt_snapshot", None)
    if request.get("_frozen_prompt") != digest:
        changes["frozen_prompt"] = text
        request["_frozen_prompt"] = digest


def request(row):
    data = json.loads(row["request"])
    if isinstance(data, dict) and data.pop("_frozen_prompt", None):
        data["prompt_snapshot"] = json.loads(row["frozen_prompt"])
    return data


def consolidate(run_id):
    """Leave a graceful shutdown resumable by the previous release too."""
    with chat_tx.transaction() as conn:
        row = conn.execute("SELECT request,frozen_prompt,message,message_delta FROM chat_runs "
                           "WHERE id=? AND status='running' AND (message_delta IS NOT NULL OR frozen_prompt IS NOT NULL)",
                           (run_id,)).fetchone()
        if row:
            conn.execute("UPDATE chat_runs SET request=?,message=?,message_delta=NULL,message_version=NULL,"
                         "frozen_prompt=NULL WHERE id=?",
                         (chat_tx.dumps(request(row)), chat_tx.dumps(message(row)), run_id))
