"""The personal assistant's core (docs/assistant.md › Core): one profile and
one hidden thread per user, and the board of what needs the user.

The profile row is made on first access with a random avatar and name
(app/assistant_avatar.py) and default settings. The thread is a chat_threads
row of kind 'assistant', made on first use: the normal turn, run and event
machinery serves it, while listings, search, archive counts and retention
leave it out (app/chat_threads.py LISTED_SQL, app/retention.py). Every
profile change publishes 'assistant.updated' on the chat event stream.
"""
from __future__ import annotations

import json
import re

from . import assistant_attention, assistant_avatar, chat_questions, chat_threads, chat_tx, cron, db
from .push import _redact_secrets

ASSISTANT_LABEL = "Assistant"
NAME_MAX = 40
LEVELS = ("off", "see", "read", "suggest", "act")
INVOLVEMENTS = ("urgent", "important", "everything")
# Where GET /start (the installed app's start_url) lands.
OPEN_ON = ("assistant", "chat")
FEATURES = {"brief": True, "push": True, "answer_asks": False, "memory": True}
# Set only by POST /assistant/seen (mark_seen), never by a settings PATCH.
SERVER_KEYS = ("last_seen",)
PROJECTS_MAX = 500
MODEL_MAX = 200
BOARD_MAX = 50
DETAIL_MAX = 200
_HHMM = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_COLS = "user_id, name, avatar, settings, setup_done, thread_id, created_at, updated_at"
# Board order: asks, failures, questions, follow-ups, unread, the rest.
_RANK = {"ask": 0, "failed": 1, "schedule": 1, "question": 2, "followup": 3, "unread": 4, "held": 5, "notice": 5}
# An item's ack is "<kind>:<what it is about>"; a new failure, question or
# fire gets a new one. Later hides it for LATER_S on every device; Dismiss
# hides a failure or follow-up for good. Both are rows of attention_acks.
ACK_MAX = 255
LATER_S = 2 * 3600
# Another root run of r's thread is newer than r. Turns can start in the same
# second and run ids carry no order: then the transcript ends on the newest
# one's reply (as chat_run_state.thread_root_run).
NEWER_ROOT_SQL = """EXISTS (SELECT 1 FROM chat_runs n WHERE n.thread_id=r.thread_id AND n.parent_run_id IS NULL
    AND (n.created_at > r.created_at OR (n.created_at=r.created_at AND n.id<>r.id AND n.message_id=(
        SELECT JSON_VALUE(l.messages, '$[last].id') FROM chat_threads l WHERE l.id=n.thread_id))))"""
# shortcut: no event fires when a Later ends; the item returns with the next
# board change or page load. Add a timer if that proves too late.


class AssistantError(ValueError):
    def __init__(self, detail: str, status_code: int = 422):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def default_settings() -> dict:
    return {"level": "read", "involvement": "important", "features": dict(FEATURES), "quiet": None, "projects": {},
            "open_on": "assistant", "last_seen": None}


def _dumps(value) -> str:
    return json.dumps(value, separators=(",", ":"))


def _settings(raw) -> dict:
    """Stored settings over the defaults: a key added later reads as its default."""
    try:
        stored = json.loads(raw or "{}")
    except (TypeError, ValueError):
        stored = {}
    out = default_settings()
    if isinstance(stored, dict):
        out.update({key: value for key, value in stored.items() if key in out and key != "features"})
        if isinstance(stored.get("features"), dict):
            out["features"].update({key: value for key, value in stored["features"].items() if key in FEATURES})
    return out


def _view(row) -> dict:
    return {
        "name": row["name"],
        "avatar": json.loads(row["avatar"] or "{}"),
        "settings": _settings(row["settings"]),
        "setup_done": bool(row["setup_done"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row(conn, user_id: int, *, lock=False):
    return conn.execute(f"SELECT {_COLS} FROM assistant_profiles WHERE user_id=?" + (db.for_update(conn) if lock else ""),
                        (user_id,)).fetchone()


def _ensure_row(user_id: int):
    with db.tx() as conn:
        row = _row(conn, user_id)
    if row is not None:
        return row
    ts = db.now()
    with db.tx() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO assistant_profiles(user_id, name, avatar, settings, setup_done, created_at, updated_at)
               VALUES(?,?,?,?,0,?,?)""",
            (user_id, assistant_avatar.random_name(user_id), assistant_avatar.encode(assistant_avatar.default_for(user_id)),
             _dumps(default_settings()), ts, ts),
        )
        row = _row(conn, user_id)
    from . import assistant_brain

    # Board events start now, not once the no-profile cache lapses.
    assistant_brain._profiles.pop(user_id, None)
    return row


def profile(user_id) -> dict:
    """The user's assistant profile, made on first access."""
    return _view(_ensure_row(int(user_id)))


def push_allowed(user_id: int) -> bool:
    """Check Web Push preferences without creating a profile for a chat user."""
    row = db.fetchone("SELECT settings FROM assistant_profiles WHERE user_id=?", (user_id,))
    if row is None:
        return True
    settings = _settings(row["settings"])
    if not settings["features"]["push"]:
        return False
    quiet = settings.get("quiet")
    if not quiet or quiet["from"] == quiet["to"]:
        return True
    start, end = quiet["from"], quiet["to"]
    now = cron.utcnow().astimezone(cron.parse_tz(quiet.get("timezone", "UTC"))).strftime("%H:%M")
    return not (start <= now < end) if start < end else end <= now < start


def _publish(conn, user_id: int) -> dict:
    view = _view(_row(conn, user_id))
    chat_tx.event(conn, user_id, "assistant.updated", None, {"profile": view})
    return view


def _name(value) -> str:
    name = value.strip() if isinstance(value, str) else ""
    if not name or len(name) > NAME_MAX or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise AssistantError(f"name must be 1 to {NAME_MAX} characters")
    return name


def _model(value) -> str:
    model = value.strip() if isinstance(value, str) else ""
    if not model or len(model) > MODEL_MAX or any(ord(ch) < 32 or ord(ch) == 127 for ch in model):
        raise AssistantError(f"model must be 1 to {MODEL_MAX} characters")
    return model


def _merge_settings(conn, user_id: int, current: dict, patch) -> dict:
    """current with the fields patch sends, each validated; features merge key by key."""
    if not isinstance(patch, dict) or set(patch) - set(current) or set(patch) & set(SERVER_KEYS):
        raise AssistantError("unsupported settings fields")
    out = {**current, "features": dict(current["features"])}
    if "level" in patch:
        if patch["level"] not in LEVELS:
            raise AssistantError("level must be one of " + ", ".join(LEVELS))
        out["level"] = patch["level"]
    if "involvement" in patch:
        if patch["involvement"] not in INVOLVEMENTS:
            raise AssistantError("involvement must be one of " + ", ".join(INVOLVEMENTS))
        out["involvement"] = patch["involvement"]
    if "open_on" in patch:
        if patch["open_on"] not in OPEN_ON:
            raise AssistantError("open_on must be one of " + ", ".join(OPEN_ON))
        out["open_on"] = patch["open_on"]
    if "features" in patch:
        features = patch["features"]
        if not isinstance(features, dict) or set(features) - set(FEATURES) or \
                not all(isinstance(value, bool) for value in features.values()):
            raise AssistantError("features must map " + ", ".join(FEATURES) + " to true or false")
        out["features"].update(features)
    if "quiet" in patch:
        quiet = patch["quiet"]
        if quiet is not None:
            if (not isinstance(quiet, dict) or set(quiet) - {"from", "to", "timezone"}
                    or not all(isinstance(quiet.get(k), str) and _HHMM.fullmatch(quiet[k]) for k in ("from", "to"))):
                raise AssistantError("quiet must be null or {from, to} as HH:MM")
            if "timezone" in quiet:
                zone = quiet["timezone"]
                if not isinstance(zone, str) or not zone.strip() or len(zone) > 100:
                    raise AssistantError("invalid quiet hours timezone")
                try:
                    quiet = {**quiet, "timezone": cron.parse_tz(zone).key}
                except (ValueError, OSError):
                    raise AssistantError("invalid quiet hours timezone") from None
        out["quiet"] = quiet
    if "projects" in patch:
        projects = patch["projects"]
        if not isinstance(projects, dict) or len(projects) > PROJECTS_MAX or not all(
                isinstance(key, str) and key.isascii() and key.isdigit() and len(key) <= 18 and int(key) > 0
                and value in LEVELS for key, value in projects.items()):
            raise AssistantError("projects must map project ids to a level")
        ids = sorted({int(key) for key in projects})
        owned = {int(row["id"]) for row in conn.execute(
            f"SELECT id FROM user_projects WHERE user_id=? AND id IN ({','.join('?' * len(ids))})",
            (user_id, *ids)).fetchall()} if ids else set()
        if set(ids) - owned:
            raise AssistantError("project not found", 404)
        out["projects"] = {str(int(key)): value for key, value in projects.items()}
    return out


def update_profile(user_id, raw) -> dict:
    """PATCH: name, settings (only the fields sent), setup_done, and model
    (the assistant thread's chat_threads.model)."""
    if not isinstance(raw, dict) or set(raw) - {"name", "settings", "setup_done", "model"}:
        raise AssistantError("unsupported profile fields")
    user_id = int(user_id)
    sets = {}
    if "name" in raw:
        sets["name"] = _name(raw["name"])
    model = _model(raw["model"]) if "model" in raw else None
    if "setup_done" in raw:
        if not isinstance(raw["setup_done"], bool):
            raise AssistantError("setup_done must be true or false")
        sets["setup_done"] = int(raw["setup_done"])
    thread_id = ensure_thread(user_id) if model is not None else None
    _ensure_row(user_id)
    with chat_tx.transaction() as conn:
        row = _row(conn, user_id, lock=True)
        if model is not None:
            conn.execute("UPDATE chat_threads SET model=? WHERE id=? AND user_id=? AND kind=?",
                         (model, thread_id, user_id, chat_threads.ASSISTANT_KIND))
        if "settings" in raw:
            from . import assistant_brain

            settings = _merge_settings(conn, user_id, _settings(row["settings"]), raw["settings"])
            sets["settings"] = _dumps(settings)
            if not assistant_brain.brief_enabled(settings):
                chat_tx.after_commit(lambda: assistant_brain.clear_brief(user_id))
        sets["updated_at"] = db.now()
        conn.execute(f"UPDATE assistant_profiles SET {', '.join(f'{col}=?' for col in sets)} WHERE user_id=?",
                     (*sets.values(), user_id))
        # Its thread is titled with its name.
        if "name" in sets and row["thread_id"] is not None and conn.execute(
                "UPDATE chat_threads SET title=? WHERE id=? AND user_id=? AND kind=?",
                (sets["name"], row["thread_id"], user_id, chat_threads.ASSISTANT_KIND)).rowcount:
            chat_tx.thread_event(conn, user_id, row["thread_id"], labels_only=True)
        return _publish(conn, user_id)


def set_avatar(user_id, spec) -> dict:
    """PUT: the avatar spec, normalized (assistant_avatar.AvatarError on a non-object)."""
    user_id = int(user_id)
    stored = assistant_avatar.encode(assistant_avatar.normalize(spec))
    _ensure_row(user_id)
    with chat_tx.transaction() as conn:
        conn.execute("UPDATE assistant_profiles SET avatar=?, updated_at=? WHERE user_id=?", (stored, db.now(), user_id))
        return _publish(conn, user_id)


def mark_seen(user_id) -> str:
    """POST /assistant/seen: record the user's visit in settings.last_seen."""
    user_id = int(user_id)
    _ensure_row(user_id)
    ts = db.now()
    with db.tx() as conn:
        row = _row(conn, user_id, lock=True)
        settings = _settings(row["settings"])
        settings["last_seen"] = ts
        conn.execute("UPDATE assistant_profiles SET settings=? WHERE user_id=?", (_dumps(settings), user_id))
    return ts


def _own_thread(conn, user_id: int, thread_id) -> bool:
    return thread_id is not None and conn.execute(
        "SELECT 1 FROM chat_threads WHERE id=? AND user_id=? AND kind=?",
        (thread_id, user_id, chat_threads.ASSISTANT_KIND)).fetchone() is not None


def ensure_thread(user_id) -> int:
    """The assistant's thread (chat_threads.id), made on first use and again
    after the user deleted it."""
    user_id = int(user_id)
    row = _ensure_row(user_id)
    with db.tx() as conn:
        if _own_thread(conn, user_id, row["thread_id"]):
            return int(row["thread_id"])
    # Made before the profile row is locked, so no transaction waits on a
    # second pooled connection; a concurrent first use that recorded its
    # thread first wins and this one is deleted.
    view = chat_threads.create_thread(user_id, title=row["name"], kind=chat_threads.ASSISTANT_KIND, internal=True)
    pk = chat_threads.resolve_thread_pk(user_id, view["id"])
    with db.tx() as conn:
        current = _row(conn, user_id, lock=True)
        if _own_thread(conn, user_id, current["thread_id"]):
            kept = int(current["thread_id"])
        else:
            conn.execute("UPDATE assistant_profiles SET thread_id=?, updated_at=? WHERE user_id=?", (pk, db.now(), user_id))
            kept = pk
    if kept != pk:
        chat_threads.delete_thread(user_id, pk)
    return kept


def _clip(text) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= DETAIL_MAX else text[:DETAIL_MAX - 1] + "\u2026"


def board(user_id) -> dict:
    """{needs, moving}: what waits on the user and the work in motion, across
    every thread but the assistant's own, from one read transaction. Each item
    is {kind, thread_id, public_id, project, title, detail, at, actions, ref}."""
    return _snapshot(int(user_id), passive=False)["board"]


def entry(user_id) -> dict:
    """GET /assistant/entry: the chat badges, without opting in or creating a thread."""
    from . import assistant_brain

    uid = int(user_id)
    assistant_brain._profiles[uid] = (True, assistant_brain._clock())
    return _snapshot(uid, passive=True)


def _snapshot(uid: int, *, passive: bool, workspace: bool = False) -> dict:
    now = db.now()
    with db.tx() as conn:
        conn.execute("BEGIN")
        row = _row(conn, uid)
        own = int(row["thread_id"] or 0) if row else 0
        view = _view(row) if row else {"name": assistant_avatar.random_name(uid), "avatar": assistant_avatar.default_for(uid),
                                       "settings": default_settings(), "setup_done": False, "created_at": None, "updated_at": None}
        # /chat needs kinds and dismissal keys, never commands, errors, or chat content.
        ask_fields = "" if passive else ", tool, command, path"
        asks = conn.execute(
            f"""SELECT id, thread_id, created_at{ask_fields} FROM chat_permission_asks
                WHERE user_id=? AND status='pending' AND expires_at>?""", (uid, now)).fetchall()
        # The latest root run of an open chat, when it failed or was cut off.
        error = "" if passive else ", JSON_VALUE(r.message, '$.error') AS error"
        failed = conn.execute(
            f"""SELECT r.id, r.thread_id, r.status, r.updated_at{error} FROM chat_runs r
                JOIN chat_threads t ON t.id=r.thread_id AND t.archived=0
                WHERE r.user_id=? AND r.status IN ('failed','interrupted') AND r.parent_run_id IS NULL
                  AND NOT {NEWER_ROOT_SQL}
                ORDER BY r.updated_at DESC LIMIT {BOARD_MAX}""", (uid,)).fetchall()
        held = conn.execute(
            """SELECT thread_id, COUNT(*) AS n, MAX(updated_at) AS at FROM chat_queue
               WHERE held=1 AND user_id=? GROUP BY thread_id""", (uid,)).fetchall()
        schedule_fields = "" if passive else ", name, last_error"
        schedules = conn.execute(
            f"""SELECT public_id, thread_id, last_status, last_fire_at, updated_at{schedule_fields} FROM chat_schedules
                WHERE user_id=? AND enabled=1 AND last_status IN ('failed','vault_locked')""", (uid,)).fetchall()
        notes = [] if passive else conn.execute(
            """SELECT id, title, body, thread_id, updated_at, notice_key, data FROM user_notices
               WHERE user_id=? AND dismissed_at IS NULL""", (uid,)).fetchall()
        unread = conn.execute(
            f"""SELECT id, updated_at FROM chat_threads t WHERE user_id=? AND archived=0 AND unread=1
                AND {chat_threads.LISTED_SQL} ORDER BY updated_at DESC LIMIT {BOARD_MAX}""", (uid,)).fetchall()
        runs = conn.execute(
            """SELECT id, thread_id, status, parent_run_id, created_at FROM chat_runs
               WHERE user_id=? AND status IN ('queued','running')""", (uid,)).fetchall()
        jobs = [] if passive else conn.execute(
            """SELECT id, thread_id, description, SUBSTRING(command, 1, 400) AS command, created_at FROM command_jobs
               WHERE user_id=? AND background=1 AND status IN ('running','cancelling')""", (uid,)).fetchall()
        questions = chat_questions.open_rows(conn, uid)
        acked = {r["ack"] for r in conn.execute(
            "SELECT ack FROM attention_acks WHERE user_id=? AND (until IS NULL OR until>?)", (uid, now)).fetchall()}
        # A provider limit can raise both a failed run and a notification. Show it once.
        failure_ids = {r["id"] for r in failed}
        notes = [n for n in notes if not (n["notice_key"] == f"usage-limit:{n['thread_id']}"
                 and any(rid in failure_ids or f"failed:{rid}" in acked
                         for rid in json.loads(n["data"] or "{}").get("items", [])[-1:]))]
        asked = {int(r["thread_id"]) for r in questions}
        busy = {int(r["thread_id"]) for rows in (asks, failed, held, schedules, runs, jobs, questions) for r in rows
                if r["thread_id"] is not None}
        followups = [] if passive else assistant_attention.followups(conn, uid, view["settings"], busy)
        following = {r["thread_id"] for r in followups}
        waiting = asked | following | {r["thread_id"] for r in failed}
        unread = [r for r in unread if int(r["id"]) not in waiting]
        ids = sorted(busy | following | {r["id"] for r in unread} | {r["thread_id"] for r in notes if r["thread_id"] is not None})
        fields = "" if passive else ", t.title, t.project_id, p.name AS project_name"
        projects = "" if passive else "LEFT JOIN user_projects p ON p.id=t.project_id"
        threads = {int(r["id"]): r for r in conn.execute(
            f"""SELECT t.id, t.public_id{fields} FROM chat_threads t {projects}
                WHERE t.user_id=? AND {chat_threads.LISTED_SQL} AND t.id IN ({','.join('?' * len(ids))})""",
            (uid, *ids)).fetchall()} if ids else {}

    def item(kind, thread_id, title, detail, at, actions, ref=None, *, needs_thread=True, ack=None):
        thread = threads.get(int(thread_id)) if thread_id is not None and int(thread_id) != own else None
        if thread is None and (needs_thread or (thread_id is not None and int(thread_id) == own)):
            return None
        if passive:
            return {"kind": kind, "public_id": thread["public_id"] if thread else None, "ack": ack, "at": at or ""}
        project = None
        if thread is not None and thread["project_id"] is not None and thread["project_name"] is not None:
            project = {"id": int(thread["project_id"]), "name": thread["project_name"]}
        return {
            "kind": kind,
            "thread_id": int(thread["id"]) if thread else None,
            "public_id": thread["public_id"] if thread else None,
            "project": project,
            "title": title or ((thread["title"] or "New chat") if thread else ""),
            "detail": _clip(detail),
            "at": at or "",
            "actions": actions if thread or "open" not in actions else [a for a in actions if a != "open"],
            "ref": ref,
            **({"ack": ack} if ack else {}),
        }

    needs = [
        *(item("ask", r["thread_id"], "", r.get("command") or r.get("path") or r.get("tool"), r["created_at"],
               ["allow", "deny", "open"], r["id"], ack=f"ask:{r['id']}") for r in asks),
        *(item("failed", r["thread_id"], "",
               _redact_secrets(r.get("error") or "") or ("Interrupted" if r["status"] == "interrupted" else "Failed"),
               r["updated_at"], ["resume", "dismiss", "open"] if r["status"] == "interrupted" else ["dismiss", "open"],
               r["id"], ack=f"failed:{r['id']}") for r in failed),
        *(item("schedule", r["thread_id"], r.get("name"),
               "Unlock your machines to run it" if r["last_status"] == "vault_locked" else r.get("last_error") or "Last run failed",
               r["last_fire_at"] or r["updated_at"], ["dismiss", "open"], r["public_id"], needs_thread=False,
               ack=f"schedule:{r['public_id']}@{r['last_fire_at'] or r['updated_at']}") for r in schedules),
        *(_question(item("question", r["thread_id"], "", r["question"], r["created_at"], ["dismiss", "open"],
                         ack=f"question:{r['thread_id']}@{r['message_id']}"), r)
          for r in questions),
        *(item("followup", r["thread_id"], "", r["detail"], r["at"], ["open", "later", "dismiss"],
               ack=f"followup:{r['thread_id']}@{r['at']}") for r in followups),
        *(item("unread", r["id"], "", "Finished", r["updated_at"], ["open"], ack=f"unread:{r['id']}@{r['updated_at']}")
          for r in unread),
        *(item("held", r["thread_id"], "", f"{r['n']} queued message{'s' if r['n'] != 1 else ''} on hold", r["at"],
               ["send", "open"], ack=f"held:{r['thread_id']}@{r['at']}") for r in held),
        *(item("notice", r["thread_id"], r["title"], r["body"], r["updated_at"], ["dismiss", "open"], int(r["id"]),
               needs_thread=False, ack=f"notice:{r['id']}") for r in notes),
    ]
    needs = [i for i in needs if i is not None and i.get("ack") not in acked]
    needs.sort(key=lambda i: i["at"], reverse=True)
    needs.sort(key=lambda i: _RANK[i["kind"]])

    roots = {int(r["thread_id"]): r for r in runs if r["parent_run_id"] is None}
    children: dict[int, int] = {}
    for r in runs:
        if r["parent_run_id"] is not None:
            children[int(r["thread_id"])] = children.get(int(r["thread_id"]), 0) + 1
    moving = []
    for tid, r in roots.items():
        n = children.get(tid, 0)
        detail = ("Queued" if r["status"] == "queued" else "Working") + (f", {n} subagent{'s' if n != 1 else ''}" if n else "")
        moving.append(item("run", tid, "", detail, r["created_at"], ["stop", "open"], r["id"]))
    for tid, n in children.items():
        if tid not in roots:
            first = min(r["created_at"] for r in runs if r["parent_run_id"] is not None and int(r["thread_id"]) == tid)
            moving.append(item("agents", tid, "", f"{n} subagent{'s' if n != 1 else ''} working", first, ["open"]))
    moving += [item("command", r["thread_id"], "", r["description"] or r["command"], r["created_at"], ["open"], r["id"],
                    needs_thread=False) for r in jobs]
    moving = [i for i in moving if i is not None]
    moving.sort(key=lambda i: i["at"], reverse=True)
    if workspace:
        # Routine notifications must not displace decisions or jobs on hold.
        needs.sort(key=lambda i: i["kind"] in ("followup", "unread", "notice"))
    board = {"needs": needs[:BOARD_MAX], "moving": moving[:BOARD_MAX]}
    if workspace:
        board["overflow"] = max(0, len(needs) - BOARD_MAX) + max(0, len(moving) - BOARD_MAX)
    if passive:
        for badge in board["needs"] + board["moving"]:
            badge.pop("at")
            if badge["kind"] not in ("question", "failed"):
                badge.pop("ack")
                badge.pop("public_id")
    return {"profile": view, "board": board}


def acknowledge(user_id, ack, *, later=False, undo=False) -> None:
    """Acknowledge a decision without replying to the chat or changing its transcript."""
    from . import assistant_decisions

    kind = ack.partition(":")[0] if isinstance(ack, str) and ":" in ack else ""
    if (kind not in _RANK and kind not in assistant_decisions.OWN) or len(ack) > ACK_MAX or not ack.partition(":")[2]:
        raise AssistantError("ack is not a board item")
    if not (later or undo) and kind not in assistant_decisions.DISMISSABLE:
        raise AssistantError("only questions, failures and follow-ups can be dismissed")
    assistant_decisions.acknowledge(int(user_id), ack, later=later, undo=undo)


def _question(item, row):
    """A chat's open question: its answers ride along for one-tap replies."""
    return {**item, "options": chat_questions.options_of(row)} if item and "actions" in item else item


def state(user_id, *, workspace: bool = False) -> dict:
    """GET /assistant/state: {profile, board, thread: {id: public id}, model}.
    model is the one its turns use (assistant_brain.default_model), '' when none."""
    from . import assistant_brain

    pk = ensure_thread(user_id)
    data = _snapshot(int(user_id), passive=False, workspace=workspace)
    highlights = assistant_attention.prioritize(data["board"], data["profile"]["settings"])
    for row in data["board"]["needs"]:
        row["important"] = row in highlights["needs"]
    if workspace:
        thread = dict(db.fetchone("SELECT public_id AS id, updated_at, unread FROM chat_threads WHERE user_id=? AND id=?",
                                  (user_id, pk)))
    else:
        thread = {"id": chat_threads.public_id_for(pk)}
    return {**data, "thread": thread, "model": assistant_brain.default_model(user_id)}
