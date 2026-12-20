"""Confirmation-only management of the user's existing machines and work."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets

from . import assistant_brain, chat_threads, chat_tx, db, hosts
from .database_errors import IntegrityError

logger = logging.getLogger(__name__)

FIELDS = {
    "create_project": ("machine", "name", "path", "text?", "delivery?"),
    "set_machine_enabled": ("machine", "enabled"),
    "rename_chat": ("chat", "title"),
    "rename_project": ("project", "name"),
    "archive_chat": ("chat",),
    "archive_project": ("project",),
}
_TYPES = {"delivery": "await|background|detached", "machine": "id or alias", "project": "id", "enabled": "boolean", "path": "absolute directory"}
HELP = {name: "{" + ", ".join(f"{key}:{_TYPES.get(key, 'string')}" for key in fields) + "}"
        for name, fields in FIELDS.items()}
ACTIONS = tuple(FIELDS)


class ActionError(ValueError):
    pass


def machines(user_id: int, settings: dict) -> list[dict]:
    if not assistant_brain.reaches(settings["level"], "see"):
        return []
    rows = db.fetchall("SELECT id, alias, auth_type, disabled FROM user_hosts WHERE user_id=? ORDER BY sort_order, id",
                       (int(user_id),))
    return [{"id": int(r["id"]), "alias": r["alias"], "kind": "agent" if r["auth_type"] == "agent" else "ssh",
             "enabled": not r["disabled"]} for r in rows]


def _id(value, field):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", str(value)) or int(value) > db.SQLITE_INT_MAX:
        raise ActionError(f"{field} must be an id")
    return int(value)


def _stamp(row):
    # Bind the card to an endpoint and its work, without putting connection details in the card.
    return hashlib.sha256(json.dumps(dict(row), sort_keys=True).encode()).hexdigest()


def _machine(conn, uid, machine, lock=False):
    by_alias = isinstance(machine, str) and machine and not machine.isdigit()
    key = "alias" if by_alias else "id"
    row = conn.execute(
        f"""SELECT id, alias, hostname, port, username, auth_type, fingerprint, disabled,
                   CASE WHEN auth_type='agent' THEN device_token_hash<>'' ELSE secret<>'' END AS configured
            FROM user_hosts WHERE user_id=? AND {key}=?""" + (db.for_update(conn) if lock else ""),
        (uid, machine if by_alias else _id(machine, "machine"))).fetchone()
    if not row:
        raise ActionError("no such machine")
    return row


def project(uid, pid, *, conn=None, start=False, include_path=False):
    sql = """SELECT p.id, p.host_id, p.name, p.remote_path, p.archived, p.default_model, p.permission_mode,
                    h.alias, h.disabled, h.hostname, h.port, h.username, h.auth_type, h.fingerprint
             FROM user_projects p JOIN user_hosts h ON h.id=p.host_id AND h.user_id=p.user_id
             WHERE p.user_id=? AND p.id=?"""
    params = (uid, _id(pid, "project"))
    row = (conn.execute(sql + db.for_update(conn), params).fetchone() if conn else db.fetchone(sql, params))
    if not row or row["archived"] or (start and row["disabled"]):
        raise ActionError("project not found, archived or unavailable")
    return {"id": row["id"], "host_id": row["host_id"], "name": row["name"], "alias": row["alias"],
            "default_model": row["default_model"], "target": _stamp(row),
            **({"remote_path": row["remote_path"]} if include_path else {})}


def _idle(conn, uid, column, value):
    if conn.execute(
        f"""SELECT 1 FROM chat_threads t WHERE t.user_id=? AND t.{column}=? AND
            ({chat_threads._THREAD_RUNNING_SQL}
             OR EXISTS (SELECT 1 FROM chat_permission_asks a WHERE a.thread_id=t.id AND a.status='pending'
                        AND a.expires_at>?)) LIMIT 1""", (uid, value, db.now())).fetchone():
        raise ActionError("finish active runs and permission requests first")


def _open_chats(conn, uid, pid):
    rows = conn.execute("""SELECT id, revision FROM chat_threads WHERE user_id=? AND project_id=?
                           AND kind='project' AND archived=0 ORDER BY id""", (uid, pid)).fetchall()
    return _stamp({r["id"]: r["revision"] for r in rows})


def _path(raw):
    path = hosts._text(raw, "path", 400)
    windows = re.match(r"^[A-Za-z]:[/\\]", path)
    parts = path.replace("\\", "/").rstrip("/").split("/")
    if (not windows and (not path.startswith("/") or "\\" in path)) or len(parts) < 2 or any(
            part in ("", ".", "..") or (windows and (part.endswith((" ", ".")) or ":" in part)) for part in parts[1:]):
        raise ActionError("path must be an absolute project directory, not a root or traversal")
    return path


def _machine_guard(conn, uid, settings, machine, out):
    hid = machine["id"]
    if "enabled" in out:
        if out["enabled"] == (not machine["disabled"]):
            raise ActionError("machine is already in that state")
        if out["enabled"] and not machine["configured"]:
            raise ActionError("machine is not configured; set it up on Machines first")
        _idle(conn, uid, "host_id", hid)
        if conn.execute("""SELECT 1 FROM command_jobs WHERE user_id=? AND host_id=?
                           AND status IN ('running','cancelling') LIMIT 1""", (uid, hid)).fetchone():
            raise ActionError("finish active commands first")
    elif machine["disabled"]:
        raise ActionError("machine is disabled")
    for p in conn.execute("SELECT id, remote_path FROM user_projects WHERE user_id=? AND host_id=?", (uid, hid)).fetchall():
        if not assistant_brain.reaches(assistant_brain.level_for(settings, p["id"]), "suggest") and (
                "enabled" in out or hosts._path_within(out["path"], p["remote_path"])
                or hosts._path_within(p["remote_path"], out["path"])):
            raise ActionError("this would affect a project outside the assistant's reach")


def check(uid, settings, action, args):
    from .assistant_actions import _delivery, _target, _text

    pid = None
    if action in ("create_project", "set_machine_enabled"):
        if not assistant_brain.reaches(settings["level"], "suggest"):
            raise ActionError("machine actions need account reach suggest or act")
        with db.tx() as conn:
            machine = _machine(conn, uid, args.get("machine"))
            out = {"machine": machine["id"], "target": _stamp(machine)}
            where = machine["alias"]
            if action == "create_project":
                out.update(name=hosts._text(args.get("name"), "name", 80), path=_path(args.get("path")))
                summary = f"Create project “{out['name']}” on {where} at {out['path']}"
                if "text" in args or "objective" in args:
                    out["text"] = _text(args.get("text", args.get("objective")))
                    _delivery(args, out)
                    summary += f" and start a chat with this objective:\n{out['text']}"
                elif "delivery" in args:
                    raise ActionError("delivery requires an initial objective")
            else:
                if type(args.get("enabled")) is not bool:
                    raise ActionError("enabled must be true or false")
                out["enabled"] = args["enabled"]
                summary = ("Enable " if out["enabled"] else "Disable and disconnect ") + where
            _machine_guard(conn, uid, settings, machine, out)
    elif action in ("rename_project", "archive_project"):
        row = project(uid, args.get("project"))
        pid = row["id"]
        out = {"project": str(pid), "target": row["target"]}
        where = f"project “{row['name']}” on {row['alias']}"
        if action == "rename_project":
            out["name"] = hosts._text(args.get("name"), "name", 80)
            summary = f"Rename {where} to “{out['name']}”"
        else:
            with db.tx() as conn:
                _idle(conn, uid, "project_id", pid)
                out["chats"] = _open_chats(conn, uid, pid)
            summary = f"Archive {where} and its open chats"
    else:
        row = _target(uid, args.get("chat"))
        pid = row["project_id"]
        out = {"chat": row["public_id"], "revision": row["revision"], "target": _stamp(row)}
        where = f"chat “{row['title']}”"
        if action == "rename_chat":
            out["title"] = hosts._text(args.get("title"), "title", chat_threads.TITLE_MAX)
            summary = f"Rename {where} to “{out['title']}”"
        else:
            if row["archived"]:
                raise ActionError("chat is already archived")
            with db.tx() as conn:
                _idle(conn, uid, "id", row["id"])
            summary = f"Archive {where}"
    level = assistant_brain.level_for(settings, pid)
    if not assistant_brain.reaches(level, "suggest"):
        raise ActionError(f"the assistant's reach is {level}; this needs suggest or act")
    return {"args": out, "level": "suggest", "summary": summary}


def _create(conn, uid, args, item_id):
    # Commit the new id with the project. A retried initial turn must never
    # bind itself to an unrelated project that happens to have the same name.
    key = item_id + ":project"
    fingerprint, previous = chat_tx.command(conn, uid, key, ["assistant-project", args])
    if previous is not None:
        return previous
    hid, name, path = args["machine"], args["name"], args["path"]
    rows = conn.execute("SELECT remote_path FROM user_projects WHERE user_id=? AND host_id=?", (uid, hid)).fetchall()
    if any(hosts._path_within(path, p["remote_path"]) and hosts._path_within(p["remote_path"], path) for p in rows):
        raise ActionError("a project already uses that path")
    ts = db.now()
    conn.execute("""INSERT INTO user_projects(user_id, host_id, name, remote_path, color, created_at, updated_at)
                    VALUES(?,?,?,?,?,?,?)""", (uid, hid, name, path, secrets.choice(hosts.PROJECT_COLORS), ts, ts))
    row = project(uid, db.last_id(conn), conn=conn, start=True)
    result = {"project": str(row["id"]), "target": row["target"]}
    chat_tx.remember(conn, uid, key, fingerprint, result)
    hosts.projects_changed(conn, uid)
    return result


def apply(uid, settings, action, args, item_id):
    """Recheck under the write lock. Only the signed fields can change."""
    if action in ("rename_chat", "archive_chat"):
        patch = {"title": args["title"]} if action == "rename_chat" else {"archived": True}
        result = chat_threads.update_thread(uid, args["chat"], command_id=item_id, expected_revision=args["revision"], **patch)
        if not result:
            raise ActionError("chat not found")
        return f"{'Renamed' if 'title' in patch else 'Archived'} chat [{args['chat']}]."
    try:
        with chat_tx.transaction() as conn:
            if action in ("create_project", "set_machine_enabled"):
                machine = _machine(conn, uid, args["machine"], lock=True)
                if _stamp(machine) != args["target"]:
                    raise ActionError("machine changed; ask again")
                _machine_guard(conn, uid, settings, machine, args)
                if action == "create_project":
                    return _create(conn, uid, args, item_id)
                conn.execute("UPDATE user_hosts SET disabled=?, updated_at=? WHERE user_id=? AND id=?",
                             (int(not args["enabled"]), db.now(), uid, args["machine"]))
                return machine["auth_type"]
            pid = int(args["project"])
            if action == "archive_project":
                hosts._lock_project_sessions(conn, uid, pid, lock_runs=True)
            if project(uid, pid, conn=conn)["target"] != args["target"]:
                raise ActionError("project changed; ask again")
            if action == "archive_project":
                _idle(conn, uid, "project_id", pid)
                if _open_chats(conn, uid, pid) != args["chats"]:
                    raise ActionError("the project's chats changed; ask again")
                hosts.set_project_archived(conn, uid, pid, True)
            else:
                conn.execute("UPDATE user_projects SET name=?, updated_at=? WHERE user_id=? AND id=?",
                             (args["name"], db.now(), uid, pid))
            hosts.projects_changed(conn, uid)
            return f"{'Archived' if action == 'archive_project' else 'Renamed'} project [{pid}]."
    except IntegrityError as exc:
        raise ActionError("could not save the project; check for a duplicate name") from exc


async def disconnect(uid, hid, auth):
    from . import agent_hub, terminal

    try:
        await terminal.close_where(uid, "host_disabled", host_id=hid)
    except Exception:
        logger.exception("terminal close on host disable failed")
    if auth == "agent":
        try:
            await agent_hub.disconnect(uid, hid, "disabled")
        except Exception:
            logger.exception("agent disconnect on host disable failed")
    else:
        hosts._evict_pool(uid, hid)
