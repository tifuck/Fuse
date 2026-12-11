"""Pending in-chat task drafts (propose_task). The task is created only when
the user confirms the card; until then nothing runs."""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from . import cron, db, schedules
from .schedules import ScheduleError
from .security import limiter

logger = logging.getLogger("app.schedules")

PENDING_CAP_USER = 8
PENDING_CAP_THREAD = 3
TTL_HOURS = 24
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
KINDS = ("once", "daily", "weekly", "every", "cron", "watch")


def expire_stale(user_id: int, conn=None) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=TTL_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sql = "UPDATE task_proposals SET status='expired' WHERE user_id=? AND status='pending' AND created_at < ?"
    execute = conn.execute if conn is not None else db.execute
    execute(sql, (user_id, cutoff))
    stale = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    execute("UPDATE task_proposals SET status='expired' WHERE user_id=? AND status='resolving' AND resolved_at < ?",
            (user_id, stale))


def _minutes(value, name: str) -> int:
    if isinstance(value, bool):
        raise ScheduleError(f"{name} must be a number of minutes")
    try:
        minutes = float(value)
        if not math.isfinite(minutes):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ScheduleError(f"{name} must be a number of minutes") from None
    return int(round(minutes)) * 60


def _weekdays(raw) -> int:
    if not isinstance(raw, list) or not raw:
        raise ScheduleError("trigger.weekdays must list at least one day (mon..sun)")
    mask = 0
    for day in raw:
        key = str(day).strip().lower()[:3]
        if key not in _DAYS:
            raise ScheduleError(f"unknown weekday {day!r}")
        mask |= 1 << _DAYS.index(key)
    return mask


def _default_tz(user_id: int) -> str:
    row = db.fetchone(
        "SELECT timezone FROM chat_schedules WHERE user_id=? ORDER BY updated_at DESC LIMIT 1", (user_id,))
    return (row["timezone"] if row else "") or "UTC"


def _project_id(user_id: int, ref) -> int:
    rows = db.fetchall(
        """SELECT p.id, p.name, h.alias FROM user_projects p JOIN user_hosts h ON h.id=p.host_id
           WHERE p.user_id=? AND h.disabled=0""",
        (user_id,),
    )
    text = str(ref or "").strip()
    found = [r for r in rows if str(r["id"]) == text] or [r for r in rows if r["name"].lower() == text.lower()]
    if len(found) == 1:
        return int(found[0]["id"])
    names = ", ".join(f"{r['name']} ({r['alias']}, id {r['id']})" for r in rows[:20]) or "none"
    if not found:
        raise ScheduleError(f"project {text!r} not found; projects: {names}")
    raise ScheduleError(f"project {text!r} is ambiguous; use its id: {names}")


def _host_id(user_id: int, alias) -> int:
    text = str(alias or "").strip()
    rows = db.fetchall(
        "SELECT id, alias FROM user_hosts WHERE user_id=? AND auth_type='agent' AND disabled=0", (user_id,))
    for row in rows:
        if row["alias"] == text or str(row["id"]) == text:
            return int(row["id"])
    names = ", ".join(r["alias"] for r in rows) or "none"
    raise ScheduleError(f"watch.host {text!r} is not one of your connector machines: {names}")


def to_schedule(user_id: int, spec: dict, *, thread_id: int) -> dict:
    """propose_task arguments -> the /schedules create body."""
    if not isinstance(spec, dict):
        raise ScheduleError("arguments must be an object")
    trig = spec.get("trigger") if isinstance(spec.get("trigger"), dict) else {}
    kind = str(trig.get("kind") or "")
    if kind not in KINDS:
        raise ScheduleError("trigger.kind must be one of " + ", ".join(KINDS))
    thread = db.fetchone("SELECT model, tools FROM chat_threads WHERE id=? AND user_id=?", (thread_id, user_id))
    raw = {
        "name": spec.get("name"),
        "prompt": spec.get("prompt"),
        "timezone": str(trig.get("timezone") or "") or _default_tz(user_id),
        "model": str(spec.get("model") or "") or (thread["model"] if thread else ""),
    }
    if thread is not None:
        raw["tools"] = thread["tools"]
    if kind == "once":
        raw.update(recur_kind="once", once_at=trig.get("once_at"))
    elif kind == "daily":
        raw.update(recur_kind="cron", builder="daily", at_local=trig.get("at"))
    elif kind == "weekly":
        raw.update(recur_kind="cron", builder="weekly", at_local=trig.get("at"), weekdays=_weekdays(trig.get("weekdays")))
    elif kind == "every":
        raw.update(recur_kind="every", every_seconds=_minutes(trig.get("every_minutes"), "trigger.every_minutes"))
    elif kind == "cron":
        raw.update(recur_kind="cron", builder="custom", cron_expr=str(trig.get("cron") or ""))
    else:
        watch = spec.get("watch") if isinstance(spec.get("watch"), dict) else {}
        body = {
            "host_id": _host_id(user_id, watch.get("host")),
            "command": watch.get("command"),
            "cwd": watch.get("cwd") or "~",
            "every_seconds": _minutes(watch.get("every_minutes", 5), "watch.every_minutes"),
            "condition": watch.get("condition"),
            "pattern": watch.get("pattern") or "",
        }
        if watch.get("cooldown_minutes") not in (None, ""):
            body["cooldown_seconds"] = _minutes(watch["cooldown_minutes"], "watch.cooldown_minutes")
        raw.update(recur_kind="watch", watch=body)
    if spec.get("ends_at"):
        raw["ends_at"] = spec["ends_at"]
    if spec.get("max_runs") not in (None, ""):
        raw["max_fires"] = spec["max_runs"]
    target = str(spec.get("target") or "chat")
    raw["target"] = target
    if target == "project":
        raw["project_id"] = _project_id(user_id, spec.get("project"))
    for key, field in (("allow_coding", "allow_coding"), ("fresh_each_run", "fresh_each_fire")):
        if isinstance(spec.get(key), bool):
            raw[field] = spec[key]
    return raw


def _validate(user_id: int, raw: dict) -> dict:
    try:
        return schedules._normalize(user_id, raw)
    except cron.CronError as exc:
        raise ScheduleError(str(exc)) from None


def build_card(item: dict, raw: dict, *, proposal_id: str, status: str = "pending") -> dict:
    watch = item.get("watch") or {}
    if item["target"] == "project":
        proj = db.fetchone(
            "SELECT p.name, h.alias FROM user_projects p JOIN user_hosts h ON h.id=p.host_id WHERE p.id=?",
            (item["project_id"],))
        target = f"{proj['name']} · {proj['alias']}" if proj else "Project"
    else:
        target = "New chat each run" if item["fresh_each_fire"] else "One chat"
    stops = []
    if item.get("ends_at"):
        stops.append("until " + item["ends_at"])
    if item.get("max_fires"):
        stops.append(f"at most {item['max_fires']} run{'s' if item['max_fires'] != 1 else ''}")
    when = schedules._when_label(item) + (" · " + ", ".join(stops) if stops else "")
    return {
        "id": proposal_id,
        "kind": "task_save",
        "status": status,
        "name": item["name"][:80],
        "when": when[:200],
        "target": target[:120],
        "model": item["model"][:200],
        "prompt": item["prompt"],
        "allow_coding": bool(item["allow_coding"]),
        "next_fires": schedules.preview_fires(item)[:5],
        "watch_host": (watch.get("host_alias") or "")[:80],
        "watch_command": watch.get("command") or "",
        "watch_rule": (schedules._rule_words(watch) + f", checked every {schedules.span_label(watch['every_seconds'])}"
                       if watch else "")[:200],
        "schedule_id": "",
        "error": "",
    }


def create(user_id: int, *, thread_id: int, run_id: str = "", message_id: str = "", spec: dict) -> dict:
    if not limiter.allow(f"task-propose:{user_id}", 10, 60):
        raise ScheduleError("too many task drafts", 429)
    raw = to_schedule(user_id, spec, thread_id=thread_id)
    item = _validate(user_id, raw)
    proposal_id = str(uuid4())
    card = build_card(item, raw, proposal_id=proposal_id)
    with db.tx() as conn:
        conn.execute("BEGIN IMMEDIATE")
        expire_stale(user_id, conn)
        n_user = conn.execute(
            "SELECT COUNT(*) AS n FROM task_proposals WHERE user_id=? AND status='pending'", (user_id,)).fetchone()["n"]
        if int(n_user) >= PENDING_CAP_USER:
            raise ScheduleError("too many pending task drafts", 429)
        n_thread = conn.execute(
            "SELECT COUNT(*) AS n FROM task_proposals WHERE user_id=? AND thread_id=? AND status='pending'",
            (user_id, thread_id)).fetchone()["n"]
        if int(n_thread) >= PENDING_CAP_THREAD:
            raise ScheduleError("too many pending task drafts in this chat", 429)
        conn.execute(
            """INSERT INTO task_proposals(id, user_id, thread_id, run_id, message_id, spec, card, status, created_at)
               VALUES(?,?,?,?,?,?,?, 'pending', ?)""",
            (proposal_id, user_id, int(thread_id), run_id or "", message_id or "",
             json.dumps(raw, ensure_ascii=False), json.dumps(card, ensure_ascii=False), db.now()),
        )
    return card


def get(user_id: int, proposal_id: str) -> dict | None:
    expire_stale(user_id)
    row = db.fetchone("SELECT * FROM task_proposals WHERE id=? AND user_id=?", (str(proposal_id), user_id))
    if row is None:
        return None
    try:
        card = json.loads(row["card"] or "{}")
        spec = json.loads(row["spec"] or "{}")
    except (json.JSONDecodeError, TypeError, ValueError):
        card, spec = {}, {}
    card.update(status=row["status"], schedule_id=row["schedule_id"] or "", error=row["error"] or "")
    return {"thread_id": row["thread_id"], "run_id": row["run_id"] or "", "spec": spec, "card": card,
            "status": row["status"]}


def _finish(user_id: int, prop: dict, proposal_id: str, status: str, *, schedule_id: str = "", error: str = "") -> dict:
    from .skill_proposals import _patch_permission

    db.execute(
        "UPDATE task_proposals SET status=?, schedule_id=?, error=?, resolved_at=? WHERE id=? AND user_id=?",
        (status, schedule_id, error[:400], db.now(), proposal_id, user_id),
    )
    _patch_permission(user_id, prop["thread_id"], proposal_id, status,
                      {"schedule_id": schedule_id, "error": error[:400]})
    card = dict(prop["card"])
    card.update(status=status, schedule_id=schedule_id, error=error[:400])
    return card


def confirm(user_id: int, proposal_id: str) -> dict:
    from .skill_proposals import _creating_agent

    prop = get(user_id, proposal_id)
    if prop is None:
        raise ScheduleError("unknown task draft", 404)
    if prop["status"] != "pending":
        raise ScheduleError("task draft is not pending")
    creating = _creating_agent(prop["run_id"])
    if creating.get("auto") or creating.get("scheduled"):
        raise ScheduleError("cannot confirm a draft from an automated turn")
    with db.tx() as conn:
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute(
            "UPDATE task_proposals SET status='resolving', resolved_at=? WHERE id=? AND user_id=? AND status='pending'",
            (db.now(), proposal_id, user_id),
        ).rowcount
    if not claimed:
        raise ScheduleError("task draft is not pending")
    try:
        created = schedules.create_schedule(user_id, prop["spec"])
    except (ScheduleError, cron.CronError) as exc:
        detail = getattr(exc, "detail", None) or str(exc)
        if getattr(exc, "status_code", 400) == 429:
            db.execute("UPDATE task_proposals SET status='pending', resolved_at=NULL WHERE id=? AND user_id=?",
                       (proposal_id, user_id))
            raise
        return _finish(user_id, prop, proposal_id, "error", error=detail)
    except Exception:
        db.execute("UPDATE task_proposals SET status='pending', resolved_at=NULL "
                   "WHERE id=? AND user_id=? AND status='resolving'", (proposal_id, user_id))
        raise
    return _finish(user_id, prop, proposal_id, "saved", schedule_id=created["public_id"])


def reject(user_id: int, proposal_id: str) -> dict:
    prop = get(user_id, proposal_id)
    if prop is None:
        raise ScheduleError("unknown task draft", 404)
    with db.tx() as conn:
        conn.execute("BEGIN IMMEDIATE")
        done = conn.execute(
            "UPDATE task_proposals SET status='rejected', resolved_at=? WHERE id=? AND user_id=? AND status='pending'",
            (db.now(), proposal_id, user_id),
        ).rowcount
    if not done:
        raise ScheduleError("task draft is not pending")
    return _finish(user_id, prop, proposal_id, "rejected")
