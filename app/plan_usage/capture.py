"""Quota history: each successful usage read of an account becomes a row in
`quota_readings`, written in the transaction that stores the read
(accounts.update_extra). A read that changes nothing is skipped unless the
last row is an hour old, so an idle account costs a row an hour at most.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from . import catalog
from .windows import detected_plan, normalize

logger = logging.getLogger(__name__)

HEARTBEAT = 3600
SAME_RESET = 120
_types: dict[int, str] = {}


def _reading(before: dict, after: dict) -> dict | None:
    """The usage read `after` adds over `before`, or None: a new
    billing.fetched_at (stamped only on a successful read), or a new error-free
    plan_usage read (API-key plans)."""
    new, old = after.get("billing"), before.get("billing")
    if isinstance(new, dict) and new.get("fetched_at") and not new.get("last_error") and not new.get("windows_stale"):
        if not isinstance(old, dict) or old.get("fetched_at") != new.get("fetched_at"):
            return new
    new, old = after.get("plan_usage"), before.get("plan_usage")
    if isinstance(new, dict) and new.get("checked_at") and not new.get("last_error"):
        if not isinstance(old, dict) or old.get("checked_at") != new.get("checked_at"):
            return new
    return None


def _same(old: list, new: list) -> bool:
    if len(old) != len(new):
        return False
    by_key = {w.get("k"): w for w in old if isinstance(w, dict)}
    for win in new:
        prev = by_key.get(win["k"])
        if prev is None or abs((prev.get("pct") or 0) - win["pct"]) > 0.001:
            return False
        if (prev.get("reset") is None) != (win["reset"] is None):
            return False
        if win["reset"] is not None and abs(prev["reset"] - win["reset"]) > SAME_RESET:
            return False
    return True


def _age(taken_at: str) -> float:
    try:
        when = datetime.strptime(taken_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return float("inf")
    return (datetime.now(timezone.utc) - when).total_seconds()


def _provider(conn, source_id: int) -> str:
    if source_id not in _types:
        row = conn.execute("SELECT type FROM sources WHERE id=?", (source_id,)).fetchone()
        _types[source_id] = str(row["type"]) if row else ""
    return _types[source_id]


def capture(conn, row, before: dict, after: dict) -> None:
    """Record the read update_extra is storing, in its transaction. `row` is
    the locked credential (id, source_id, pool_invokes). Never raises: a
    failure here must not lose the read itself."""
    try:
        _capture(conn, row, before, after)
    except Exception:
        logger.warning("Quota reading for credential %s not recorded", row["id"], exc_info=True)


def _capture(conn, row, before: dict, after: dict) -> None:
    from .. import db
    from ..sources import pool_pick

    reading = _reading(before, after)
    if reading is None:
        return
    windows = normalize(reading)
    plan = detected_plan(reading)
    if not windows and not plan:
        return
    cred_id = int(row["id"])
    busy = 1 if pool_pick.in_flight(cred_id) else 0
    last = conn.execute(
        "SELECT taken_at, plan, windows FROM quota_readings WHERE credential_id=? ORDER BY taken_at DESC, id DESC LIMIT 1",
        (cred_id,),
    ).fetchone()
    if last and not busy and last["plan"] == plan and _age(last["taken_at"]) < HEARTBEAT:
        try:
            if _same(json.loads(last["windows"] or "[]"), windows):
                return
        except ValueError:
            pass
    provider = _provider(conn, int(row["source_id"]))
    now = db.now()
    conn.execute(
        "INSERT INTO quota_readings (credential_id, provider, taken_at, plan, invokes, busy, windows) VALUES (?,?,?,?,?,?,?)",
        (cred_id, provider, now, plan, int(row["pool_invokes"] or 0), busy, json.dumps(windows, separators=(",", ":"))),
    )
    catalog.note_plan(conn, cred_id, provider, plan, now)
