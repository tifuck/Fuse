"""Pending in-chat skill drafts. Disk write happens only on confirm."""
from __future__ import annotations

import json
import logging
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from . import db, skills
from .security import limiter
from .skill_install import MAX_FILE, MAX_FILES, skill_dir, validate_files
from .skill_parse import DESC_MAX, HINT_MAX, NAME_RE, SkillError, normalize_slug, parse_skill_md

logger = logging.getLogger("app.skills")

PENDING_CAP_USER = 8
PENDING_CAP_THREAD = 3
TTL_HOURS = 24
STATUSES = frozenset({"pending", "saved", "rejected", "expired", "error"})


def expire_stale(user_id: int, conn=None) -> None:
    """Expire one user's stale drafts: every reader of skill_proposals is
    scoped to one user and calls this first."""
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=TTL_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stuck = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sql = (
        "UPDATE skill_proposals SET status='expired' WHERE user_id=? AND status='pending' AND created_at < ?"
    )
    sql_stuck = (
        # A confirm that died between claim and finish goes back to pending;
        # the skill may or may not have installed, so the user re-decides.
        "UPDATE skill_proposals SET status='pending', resolved_at=NULL WHERE user_id=? AND status='resolving' AND resolved_at < ?"
    )
    if conn is not None:
        conn.execute(sql, (user_id, cutoff))
        conn.execute(sql_stuck, (user_id, stuck))
    else:
        db.execute(sql, (user_id, cutoff))
        db.execute(sql_stuck, (user_id, stuck))


def _files_json(files: dict[str, str]) -> str:
    return json.dumps(files, ensure_ascii=False, separators=(",", ":"))


def _parse_files(raw) -> dict[str, str]:
    if isinstance(raw, dict):
        data = raw
    else:
        try:
            data = json.loads(raw or "{}")
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, str):
            out[key] = value
        if len(out) >= MAX_FILES:
            break
    return out


def _row(row) -> dict:
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "thread_id": row["thread_id"],
        "run_id": row["run_id"] or "",
        "message_id": row["message_id"] or "",
        "slug": row["slug"],
        "description": row["description"] or "",
        "body": row["body"] or "",
        "files": _parse_files(row["files"]),
        "enable": bool(row["enable"]),
        "argument_hint": row["argument_hint"] or "",
        "overwrite": bool(row["overwrite"]),
        "status": row["status"],
        "created_at": row["created_at"],
        "resolved_at": row["resolved_at"] or "",
        "origin_existing": "",
    }


def public_card(item: dict) -> dict:
    files = item.get("files") or {}
    names = ["SKILL.md", *[k for k in files if k != "SKILL.md"]]
    return {
        "id": item["id"],
        "kind": "skill_save",
        "status": item["status"],
        "slug": item["slug"],
        "description": (item.get("description") or "")[:DESC_MAX],
        "overwrite": bool(item.get("overwrite")),
        "enable": bool(item.get("enable", True)),
        "files": names[:MAX_FILES],
        "origin_existing": item.get("origin_existing") or "",
        "error": item.get("error") or "",
    }


def public_full(item: dict) -> dict:
    data = public_card(item)
    data["body"] = item.get("body") or ""
    data["files_text"] = item.get("files") or {}
    data["argument_hint"] = item.get("argument_hint") or ""
    data["thread_id"] = item.get("thread_id")
    return data


def get_proposal(user_id: int, proposal_id: str, conn=None) -> dict | None:
    expire_stale(user_id, conn)
    q = "SELECT * FROM skill_proposals WHERE id=? AND user_id=?"
    row = conn.execute(q, (proposal_id, user_id)).fetchone() if conn is not None else db.fetchone(q, (proposal_id, user_id))
    return _row(row) if row else None


def _synthetic_md(slug: str, description: str, body: str, hint: str = "") -> str:
    desc = "'" + " ".join((description or "").splitlines()).strip().replace("'", "''") + "'"
    hint = " ".join((hint or "").split())
    # The saved skill reads its hint back from this frontmatter only.
    quote = "'" if '"' in hint else '"'
    hint_line = f"argument-hint: {quote}{hint}{quote}\n" if hint else ""
    return f"---\nname: {slug}\ndescription: {desc}\n{hint_line}---\n\n{body or ''}\n"


def _to_bytes(files: dict[str, str]) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for rel, text in files.items():
        if not isinstance(rel, str) or not isinstance(text, str):
            raise SkillError("invalid skill file")
        out[rel] = text.encode("utf-8")
    return out


def validate_draft(*, slug: str, description: str, body: str, files: dict[str, str], argument_hint: str = "") -> tuple[str, dict[str, str]]:
    name = normalize_slug(slug)
    if not NAME_RE.fullmatch(name) or name in skills.RESERVED:
        raise SkillError("invalid skill name")
    if not isinstance(description, str) or not description.strip() or len(description) > DESC_MAX:
        raise SkillError("invalid description")
    if not isinstance(body, str) or not body.strip():
        raise SkillError("skill body is required")
    if len(body.encode("utf-8")) > MAX_FILE:
        raise SkillError("skill file too large")
    hint = (argument_hint or "")[:HINT_MAX]
    extra = files if isinstance(files, dict) else {}
    rebuilt: dict[str, str] = {}
    for rel, text in extra.items():
        if rel in ("SKILL.md", "./SKILL.md"):
            continue
        if not isinstance(rel, str) or not isinstance(text, str):
            raise SkillError("invalid skill file")
        rebuilt[rel] = text
    rebuilt["SKILL.md"] = _synthetic_md(name, description.strip(), body, hint)
    parsed = parse_skill_md(rebuilt["SKILL.md"], slug=name)
    if parsed["name"] != name:
        raise SkillError("invalid skill name")
    validate_files(_to_bytes(rebuilt))
    if hint:
        rebuilt["_hint"] = hint  # not written to disk; stripped before persist
    return name, rebuilt


def create(
    user_id: int,
    *,
    thread_id: int,
    run_id: str = "",
    message_id: str = "",
    name: str,
    description: str,
    body: str,
    files: dict | None = None,
    enable: bool = True,
    argument_hint: str = "",
) -> dict:
    expire_stale(user_id)
    if not limiter.allow(f"skill-propose:{user_id}", 10, 60):
        raise SkillError("too many skill drafts", 429)
    extra = {}
    if isinstance(files, dict):
        extra = {str(k): v for k, v in files.items() if isinstance(v, str)}
    slug, rebuilt = validate_draft(
        slug=name, description=description, body=body, files=extra, argument_hint=argument_hint
    )
    hint = rebuilt.pop("_hint", (argument_hint or "")[:HINT_MAX])
    existing = skills.get_row(user_id, slug)
    on_disk = skill_dir(user_id, slug).exists()
    overwrite = bool(existing or on_disk)
    origin_existing = (existing or {}).get("origin") or ("disk" if on_disk else "")
    proposal_id = str(uuid4())
    now = db.now()
    store_files = {k: v for k, v in rebuilt.items() if k != "SKILL.md"}
    with db.tx() as conn:
        conn.execute("BEGIN IMMEDIATE")
        expire_stale(user_id, conn)
        n_user = conn.execute(
            "SELECT COUNT(*) AS n FROM skill_proposals WHERE user_id=? AND status='pending'",
            (user_id,),
        ).fetchone()["n"]
        if int(n_user) >= PENDING_CAP_USER:
            raise SkillError("too many pending skill drafts", 429)
        n_thread = conn.execute(
            "SELECT COUNT(*) AS n FROM skill_proposals WHERE user_id=? AND thread_id=? AND status='pending'",
            (user_id, thread_id),
        ).fetchone()["n"]
        if int(n_thread) >= PENDING_CAP_THREAD:
            raise SkillError("too many pending skill drafts in this chat", 429)
        conn.execute(
            """INSERT INTO skill_proposals(
                   id, user_id, thread_id, run_id, message_id, slug, description, body, files,
                   enable, argument_hint, overwrite, status, created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?)""",
            (
                proposal_id,
                user_id,
                int(thread_id),
                run_id or "",
                message_id or "",
                slug,
                description.strip()[:DESC_MAX],
                body,
                _files_json(store_files),
                1 if enable else 0,
                hint,
                1 if overwrite else 0,
                now,
            ),
        )
    item = get_proposal(user_id, proposal_id)
    if item:
        item["origin_existing"] = origin_existing
        item["overwrite"] = overwrite
        item["files"] = {"SKILL.md": rebuilt["SKILL.md"], **store_files}
    return item or {"id": proposal_id, "slug": slug, "overwrite": overwrite, "origin_existing": origin_existing}


def _creating_agent(run_id: str) -> dict:
    if not run_id:
        return {}
    row = db.fetchone("SELECT request FROM chat_runs WHERE id=?", (run_id,))
    if not row:
        return {}
    try:
        request = json.loads(row["request"] or "{}")
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}
    agent = request.get("agent") if isinstance(request, dict) else None
    return agent if isinstance(agent, dict) else {}


def settle_cards(conn, user_id: int, thread_id: int, messages: list[dict]) -> list[dict]:
    """Reconcile streamed task and skill cards at projection and finalization.

    The proposal may have been decided before its card reached chat_threads.
    A snapshot read also observes expiry without turning a view into a write.
    """
    pending = {}
    for msg in messages:
        for card in msg.get("permissions") or []:
            kind = card.get("kind")
            if kind in ("skill_save", "task_save") and card.get("status") == "pending" and card.get("id"):
                pending.setdefault(kind, {}).setdefault(card["id"], []).append(card)
    if not pending:
        return messages
    from . import task_proposals

    now = datetime.now(timezone.utc)
    for kind, cards in pending.items():
        if kind == "task_save":
            table, fields, ttl = "task_proposals", "schedule_id,error,card", task_proposals.TTL_HOURS
        else:
            table, fields, ttl = "skill_proposals", "slug,description,enable", TTL_HOURS
        cutoff = (now - timedelta(hours=ttl)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ids = list(cards)
        for start in range(0, len(ids), 400):
            batch = ids[start:start + 400]
            marks = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT id,status,created_at,{fields} FROM {table} WHERE user_id=? AND thread_id=? AND id IN ({marks})",
                (user_id, thread_id, *batch),
            ).fetchall()
            for row in rows:
                status = row["status"]
                if status == "pending" and row["created_at"] < cutoff:
                    status = "expired"
                if status in ("pending", "resolving"):
                    continue
                for card in cards[row["id"]]:
                    card["status"] = status
                    if kind == "task_save":
                        card.update(schedule_id=row["schedule_id"], error=row["error"])
                        if status == "saved":
                            try:
                                card["next_fires"] = json.loads(row["card"])["next_fires"]
                            except (ValueError, TypeError, KeyError):
                                pass
                    elif status == "saved":
                        card.update(slug=row["slug"], description=row["description"], enable=bool(row["enable"]), overwrite=False)
    return messages


def _patch_permission(user_id: int, thread_id: int, proposal_id: str, status: str, extra: dict | None = None,
                      conn=None) -> None:
    """The proposal's card in the chat shows status, in conn's transaction
    when given (one that has not read chat_runs or locked a thread yet)."""
    from . import chat_store as store
    from . import chat_tx, chats

    with nullcontext(conn) if conn is not None else store.transaction() as conn:
        # Runs before the thread (finalization's lock order), then the
        # current row: a snapshot read would revert a concurrent turn.
        conn.execute("SELECT id FROM chat_runs WHERE thread_id=?", (thread_id,)).fetchall()
        row = chat_tx.lock_thread(conn, thread_id, user_id)
        if row is None:
            return
        messages = chats.parse_messages(row["messages"])
        changed = False
        for msg in messages:
            perms = msg.get("permissions") or []
            for perm in perms:
                if perm.get("id") == proposal_id:
                    perm["status"] = status
                    if extra:
                        perm.update({k: extra[k] for k in extra if k in perm or k in ("error", "slug", "description", "overwrite", "enable", "files", "origin_existing", "schedule_id")})
                    changed = True
        if not changed:
            # The live reply is still projected from chat_runs. Invalidate the
            # thread watermark so other tabs also fetch its settled card.
            store.thread_event(conn, user_id, thread_id, transcript_changed=True)
            return
        payload = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
        ts = db.now()
        conn.execute(
            "UPDATE chat_threads SET messages=?, revision=revision+1, updated_at=? WHERE id=? AND user_id=?",
            (payload, ts, thread_id, user_id),
        )
        store.thread_event(conn, user_id, thread_id)


def confirm_proposal(user_id: int, proposal_id: str, raw: dict) -> dict:
    item = get_proposal(user_id, proposal_id)
    if item is None:
        raise SkillError("unknown proposal", 404)
    if item["status"] != "pending":
        raise SkillError("proposal is not pending", 400)
    creating = _creating_agent(item.get("run_id") or "")
    if creating.get("auto") or creating.get("scheduled"):
        raise SkillError("cannot confirm a proposal from an automated turn", 400)
    # Claim via CAS: the guarded UPDATE is the single authority, so a
    # concurrent confirm/reject cannot interleave with the install.
    with db.tx() as conn:
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute(
            "UPDATE skill_proposals SET status='resolving', resolved_at=? WHERE id=? AND user_id=? AND status='pending'",
            (db.now(), proposal_id, user_id),
        ).rowcount
    if not claimed:
        raise SkillError("proposal is not pending", 400)
    try:
        slug = normalize_slug(raw.get("slug") if raw.get("slug") is not None else item["slug"])
        description = raw.get("description") if isinstance(raw.get("description"), str) else item["description"]
        body = raw.get("body") if isinstance(raw.get("body"), str) else item["body"]
        hint = raw.get("argument_hint") if isinstance(raw.get("argument_hint"), str) else item.get("argument_hint") or ""
        enable = raw.get("enable") if isinstance(raw.get("enable"), bool) else bool(item.get("enable"))
        extra_files = item.get("files") or {}
        if isinstance(raw.get("files"), dict):
            extra_files = {str(k): v for k, v in raw["files"].items() if isinstance(v, str)}
        elif isinstance(raw.get("files"), list):
            keep = {str(n) for n in raw["files"] if isinstance(n, str)}
            extra_files = {k: v for k, v in extra_files.items() if k in keep or k == "SKILL.md"}
        slug, rebuilt = validate_draft(slug=slug, description=description, body=body, files=extra_files, argument_hint=hint)
        rebuilt.pop("_hint", None)
        existing = skills.get_row(user_id, slug)
        on_disk = skill_dir(user_id, slug).exists()
        replacing = raw.get("replace") is True
        if (existing or on_disk) and not replacing:
            origin = (existing or {}).get("origin") or "disk"
            _release_claim(user_id, proposal_id)
            raise SkillError(f"skill exists ({origin}); pass replace=true", 409)
        disk_files = _to_bytes(rebuilt)
        saved = skills.install_files(
            user_id,
            disk_files,
            origin="chat",
            slug=slug,
            replace=replacing,
            enabled=bool(enable),
        )
    except Exception:
        # Install failed: put the proposal back so it is not lost.
        _release_claim(user_id, proposal_id)
        raise
    # The skill is installed: a bookkeeping failure must not turn that into a
    # 500 the user reads as "not saved" (a retry then hits "skill exists").
    # The proposal and its card change in one transaction: never saved on
    # one side only.
    from . import chat_store as store

    try:
        with store.transaction() as conn:
            _patch_permission(
                user_id,
                item["thread_id"],
                proposal_id,
                "saved",
                {"slug": slug, "description": description.strip()[:DESC_MAX], "enable": bool(enable), "overwrite": False},
                conn,
            )
            conn.execute(
                """UPDATE skill_proposals SET status='saved', slug=?, description=?, body=?, argument_hint=?,
                       files=?, enable=?, resolved_at=? WHERE id=? AND user_id=? AND status='resolving'""",
                (
                    slug, description.strip()[:DESC_MAX], body, hint,
                    json.dumps(extra_files), 1 if enable else 0, db.now(), proposal_id, user_id,
                ),
            )
    except Exception:
        logger.exception("Skill %s saved but proposal %s could not be marked saved", slug, proposal_id)
    logger.info("confirmed skill proposal user=%s slug=%s", user_id, slug)
    return saved


def _release_claim(user_id: int, proposal_id: str) -> None:
    db.execute(
        "UPDATE skill_proposals SET status='pending', resolved_at=NULL WHERE id=? AND user_id=? AND status='resolving'",
        (proposal_id, user_id),
    )


def reject_proposal(user_id: int, proposal_id: str) -> dict:
    item = get_proposal(user_id, proposal_id)
    if item is None:
        raise SkillError("unknown proposal", 404)
    if item["status"] != "pending":
        raise SkillError("proposal is not pending", 400)
    from . import chat_store as store

    with store.transaction() as conn:
        cur = conn.execute(
            "UPDATE skill_proposals SET status='rejected', resolved_at=? WHERE id=? AND user_id=? AND status='pending'",
            (db.now(), proposal_id, user_id),
        )
        if not cur.rowcount:
            raise SkillError("proposal is not pending", 400)
        _patch_permission(user_id, item["thread_id"], proposal_id, "rejected", conn=conn)
    item["status"] = "rejected"
    return public_card(item)
