"""Confirmation-only assistant watches. The schedule owns polling; the saved
proposal belongs to the assistant thread and holds the last delivery."""
from __future__ import annotations

import json
from uuid import uuid4

from . import assistant, assistant_brain, assistant_management, cron, db, permissions, schedules, task_watches
from .assistant_management import ActionError


# Probes are approved for a machine, not confined to a project directory.
def _target(conn, uid, settings, host, project):
    if not assistant_brain.reaches(settings["level"], "suggest"):
        raise ActionError("watches need account reach suggest or act")
    machine = assistant_management._machine(conn, uid, host, lock=True)
    if machine["auth_type"] != "agent" or machine["disabled"]:
        raise ActionError("watches need an enabled connector machine")
    projects = conn.execute("SELECT id FROM user_projects WHERE user_id=? AND host_id=?" + db.for_update(conn),
                            (uid, machine["id"])).fetchall()
    if any(not assistant_brain.reaches(assistant_brain.level_for(settings, p["id"]), "suggest") for p in projects):
        raise ActionError("this machine has a project outside the assistant's reach")
    proj = assistant_management.project(uid, project, conn=conn, start=True) if project not in (None, "") else None
    if proj and proj["host_id"] != machine["id"]:
        raise ActionError("the project must be on the watch machine")
    connector = conn.execute("SELECT agent_os, device_token_hash FROM user_hosts WHERE user_id=? AND id=?"
                             + db.for_update(conn), (uid, machine["id"])).fetchone()
    return machine, proj, assistant_management._stamp({"machine": dict(machine), "project": proj, "connector": dict(connector)})


def _prepare(conn, uid, settings, args):
    if not isinstance(args, dict) or set(args) - {
        "name", "host", "command", "condition", "pattern", "cwd", "every_minutes", "cooldown_minutes", "max_runs",
        "ends_at", "timezone", "prompt", "project", "host_alias", "target", "assistant_thread", "project_name", "model",
    }:
        raise ActionError("unexpected watch arguments")
    profile = assistant._row(conn, uid, lock=True)
    if not profile or not assistant._own_thread(conn, uid, profile["thread_id"]):
        raise ActionError("no active assistant conversation")
    settings = settings if settings is not None else assistant._settings(profile["settings"])
    machine, project, stamp = _target(conn, uid, settings, args.get("host"), args.get("project"))
    for key in ("name", "command", "cwd", "condition", "pattern", "prompt", "timezone", "ends_at"):
        if key in args and not isinstance(args[key], str):
            raise ActionError(f"{key} must be text")
    for key in ("every_minutes", "cooldown_minutes", "max_runs"):
        if key in args and type(args[key]) is not int:
            raise ActionError(f"{key} must be a whole number")
    if len(args.get("name", "")) > schedules.NAME_MAX or "\0" in args.get("command", ""):
        raise ActionError("invalid watch name or command")
    cwd = args.get("cwd", "~").strip() or "~"
    if (len(cwd) > task_watches.CWD_MAX or any(ord(c) < 32 for c in cwd)
            or permissions.is_secret_path(cwd) or permissions.is_secret_dir(cwd)):
        raise ActionError("invalid or protected watch directory")
    watch = {"host_id": machine["id"], "command": args.get("command"), "cwd": cwd,
             "condition": args.get("condition"), "pattern": args.get("pattern"),
             "every_seconds": args.get("every_minutes", 5) * 60}
    if "cooldown_minutes" in args:
        watch["cooldown_seconds"] = args["cooldown_minutes"] * 60
    prompt = args.get("prompt", "").strip()
    model = "Notify only"
    if prompt:
        model = (project or {}).get("default_model")
        if not model:
            row = conn.execute("""SELECT model FROM chat_threads WHERE user_id=? AND model<>''
                                  ORDER BY (id=?) DESC, updated_at DESC LIMIT 1""",
                               (uid, profile["thread_id"])).fetchone()
            if not row:
                raise ActionError("choose an assistant model before requesting a worker")
            model = row["model"]
    # Existing Tasks require non-empty labels for both fields. Neither label
    # decides delivery: that comes only from the approved, thread-bound spec.
    raw = {"name": args.get("name"), "recur_kind": "watch", "watch": watch,
           "prompt": prompt or "Notify the assistant only (no worker).", "model": model,
           "timezone": args.get("timezone") or "UTC", "ends_at": args.get("ends_at"),
           "max_fires": args.get("max_runs", 1), "fresh_each_fire": bool(prompt)}
    if project and prompt:
        raw.update(target="project", project_id=project["id"])
    item = schedules._normalize(uid, raw, conn=conn)
    w = item["watch"]
    out = {"name": item["name"], "host": machine["id"], "host_alias": machine["alias"], "target": stamp,
           "assistant_thread": profile["thread_id"], "command": w["command"], "cwd": w["cwd"],
           "condition": w["condition"], "every_minutes": w["every_seconds"] // 60,
           "cooldown_minutes": w["cooldown_seconds"] // 60, "max_runs": item["max_fires"], "timezone": item["timezone"]}
    if w["pattern"]:
        out["pattern"] = w["pattern"]
    if item["ends_at"]:
        out["ends_at"] = item["ends_at"]
    if project:
        out.update(project=str(project["id"]), project_name=project["name"])
    if prompt:
        out.update(prompt=prompt, model=item["model"])
    return out, item


def check(uid, settings, args):
    try:
        with db.tx() as conn:
            out, item = _prepare(conn, uid, settings, args)
    except (schedules.ScheduleError, ValueError, OverflowError) as exc:
        raise ActionError(str(exc)) from None
    limit = "one hit" if out["max_runs"] == 1 else f"at most {out['max_runs']} hits"
    summary = (f"Watch “{out['name']}” · {schedules._when_label(item)}. "
               f"Cooldown {out['cooldown_minutes']} min, {limit}"
               + (f", until {out['ends_at']}" if out.get("ends_at") else "")
               + (f" · project {out['project_name']}" if out.get("project") else "")
               + f".\nDirectory: {out['cwd']}\nCommand: {out['command']}\n")
    if out.get("prompt"):
        scope = "project coding enabled" if out.get("project") else "no coding"
        summary += f"Start a scheduled worker ({out['model']}, {scope}) on each hit:\n{out['prompt']}"
    else:
        summary += "Notify only. No worker or model call."
    return {"args": out, "summary": summary, "level": "suggest"}


def _config(item):
    fields = {k: item[k] for k in schedules._CONFIG_FIELDS if k not in ("enabled", "paused")}
    fields["watch"] = {k: item["watch"][k] for k in task_watches.SPEC_FIELDS + ("every_seconds", "cooldown_seconds")}
    return assistant_management._stamp(fields)


def apply(uid, args, ident):
    if not isinstance(ident, str) or not ident.startswith("ap_") or len(ident) > 62:
        raise ActionError("a watch requires confirmation")
    try:
        with db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("SELECT id FROM users WHERE id=?" + db.for_update(conn), (uid,)).fetchone()
            out, item = _prepare(conn, uid, None, args)
            if out != args:
                raise ActionError("watch target changed; ask again")
            prior = conn.execute("SELECT spec FROM task_proposals WHERE id=? AND user_id=?", (ident, uid)).fetchone()
            if prior:
                if json.loads(prior["spec"])["args"] != args:
                    raise ActionError("watch already saved")
            else:
                saved = schedules.create_schedule(uid, item, conn, assistant_id=ident)
                spec = {"args": out, "config": _config(saved)}
                now = db.now()
                conn.execute("""INSERT INTO task_proposals(id,user_id,thread_id,spec,card,status,schedule_id,created_at,resolved_at)
                                VALUES(?,?,?,?,'{}','saved',?,?,?)""",
                             (ident, uid, out["assistant_thread"], json.dumps(spec), saved["public_id"], now, now))
    except (schedules.ScheduleError, ValueError, OverflowError) as exc:
        raise ActionError(str(exc)) from None
    assistant_brain.board_changed(uid)
    return f"Saved watch “{args['name']}”."


def binding(conn, item):
    """Recheck under the schedule lock, before probing and before committing a hit."""
    uid = item["user_id"]
    row = conn.execute("""SELECT p.spec, a.settings FROM task_proposals p JOIN assistant_profiles a
                          ON a.user_id=p.user_id AND a.thread_id=p.thread_id
                          JOIN chat_threads t ON t.id=a.thread_id AND t.user_id=a.user_id AND t.kind='assistant'
                          WHERE p.id=? AND p.schedule_id=? AND p.user_id=? AND p.status='saved'""" + db.for_update(conn),
                       (item["public_id"][2:], item["public_id"], uid)).fetchone()
    if not row or not item.get("watch"):
        return None
    spec = json.loads(row["spec"])
    args = spec["args"]
    if spec["config"] != _config(item):
        return None
    try:
        _, _, stamp = _target(conn, uid, assistant._settings(row["settings"]), args["host"], args.get("project"))
    except ActionError:
        return None
    if stamp == args["target"]:
        return "worker" if args.get("prompt") else "notify"


def deliver(item, event, result):
    """Consume a notify-only hit, including its claim and cooldown, atomically."""
    uid, sid = item["user_id"], item["id"]
    with db.tx() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = schedules._lock_schedule(conn, uid, sid)
        if (not current or not schedules.same_config(item, current) or binding(conn, current) != "notify"
                or not current["enabled"] or current["paused"] or current["fire_count"] >= current["max_fires"]
                or (current["ends_at"] and current["ends_at"] < cron.iso_utc(cron.utcnow()))):
            return False
        now = db.now()
        task_watches.record_result(conn, item, result, fired=True)
        fire_id = str(uuid4())
        conn.execute("""INSERT INTO schedule_fires(schedule_id,user_id,`trigger`,status,slot_key,fire_id,started_at,finished_at)
                        VALUES(?,?,'watch','completed',?,?,?,?)""", (sid, uid, "event:" + fire_id, fire_id, now, now))
        count = current["fire_count"] + 1
        conn.execute("""UPDATE chat_schedules SET last_fire_at=?, last_status='completed', last_error='',
                        fire_count=?, enabled=?, updated_at=? WHERE id=?""",
                     (now, count, int(count < current["max_fires"]), now, sid))
        conn.execute("UPDATE task_proposals SET card=? WHERE id=? AND user_id=?",
                     (json.dumps({"result": event, "at": now}), item["public_id"][2:], uid))
    return True


def items(uid, settings):
    if not assistant_brain.reaches(settings["level"], "read"):
        return []
    rows = db.fetchall("""SELECT p.id,p.schedule_id,p.spec,p.card,p.run_id FROM task_proposals p
                          JOIN assistant_profiles a ON a.user_id=p.user_id AND a.thread_id=p.thread_id
                          JOIN chat_threads t ON t.id=a.thread_id AND t.user_id=a.user_id AND t.kind='assistant'
                          JOIN chat_schedules s ON s.user_id=p.user_id AND s.public_id=p.schedule_id
                          WHERE p.user_id=? AND p.status='saved' AND s.public_id=CONCAT('s_',p.id)""", (uid,))
    if not rows:
        return []
    tasks = {s["public_id"]: s for s in schedules.list_schedules(uid)}
    restricted = set()
    if settings.get("projects"):
        projects = db.fetchall("SELECT id, host_id FROM user_projects WHERE user_id=?", (uid,))
        restricted = {p["host_id"] for p in projects
                      if not assistant_brain.reaches(assistant_brain.level_for(settings, p["id"]), "read")}
    cards = []
    now = cron.iso_utc(cron.utcnow())
    for row in rows:
        s = tasks.get(row["schedule_id"])
        spec = json.loads(row["spec"])
        args = spec["args"]
        if not s or args["host"] in restricted or not assistant_brain.reaches(
                assistant_brain.level_for(settings, args.get("project")), "read"):
            continue
        w = s["watch"] or {}
        base = {"id": row["id"], "title": args["name"], "delivery": "background", "schedule": s["public_id"],
                "enabled": s["enabled"], "paused": s["paused"], "at": max(s["updated_at"], w.get("last_check_at") or ""),
                "status": "watching"}
        if w.get("last_check_at"):
            base["last_check_at"] = w["last_check_at"]
        if not w or spec["config"] != _config(s):
            base.update(status="unavailable", detail="Watch changed or machine removed")
        else:
            if row["run_id"]:
                from . import assistant_delivery

                base = assistant_delivery.run_item(uid, settings, row["run_id"], base)
            else:
                base.update(json.loads(row["card"]))
            if s["fire_count"] >= s["max_fires"]:
                if not row["run_id"]:
                    base["status"] = "completed"
            elif s["ends_at"] and s["ends_at"] < now:
                base["status"] = "expired"
            elif not s["enabled"] or s["paused"]:
                base["status"] = "paused" if s["enabled"] else "cancelled"
            else:
                if base["status"] == "completed":
                    base["status"] = "watching"
                base["next_check_at"] = w["next_check_at"]
                if w["last_error"] or s["last_status"] in ("failed", "vault_locked"):
                    base.update(status="failed", detail=w["last_error"] or s["last_error"])
        if s["last_fire_at"]:
            base["last_fire_at"] = s["last_fire_at"]
        cards.append(base)
    return sorted(cards, key=lambda card: card.get("at") or "", reverse=True)
