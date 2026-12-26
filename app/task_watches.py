"""Watch tasks: a read-only check command on one of the user's connectors,
run on an interval by the server; when its condition holds, the task's LLM
run starts through schedules.fire_event. One loop, claims like schedules."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import Counter
from datetime import timedelta

from . import db
from .cron import iso_utc, parse_iso_utc, utcnow

logger = logging.getLogger("app.task_watches")

MAX_WATCHES = 10
EVERY_MIN = 60
EVERY_MAX = 86_400
COOLDOWN_MAX = 7 * 86_400
TIMEOUT_S = 30
COMMAND_MAX = 2_000
CWD_MAX = 400
OUTPUT_MAX = 2_000
BACKOFF_CAP = 900
FAIL_ALERT = 5
DAY_FIRE_CAP = 24
CLAIM_STALE_S = 120
GLOBAL_CHECKS = 32
USER_CHECKS = 4
TICK_S = 2.0
_DUE_PAGE = 128
_due_cursor = ("", 0)
RULES = ("match", "no_match", "changed", "exit_zero", "exit_nonzero")
# A spec change makes the stored baseline meaningless.
SPEC_FIELDS = ("host_id", "command", "cwd", "condition", "pattern")
CHECK_FAILING = "check failing: "

_running: dict[int, int] = {}
_tasks: set = set()


def _error(detail: str, code: int = 400):
    from .schedules import ScheduleError

    return ScheduleError(detail, code)


def _int(value, name: str) -> int:
    if isinstance(value, bool):
        raise _error(f"{name} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        raise _error(f"{name} must be an integer") from None


def _host(user_id: int, host_id, conn=None):
    q = "SELECT id, alias, auth_type, disabled, agent_os FROM user_hosts WHERE id=? AND user_id=?"
    return conn.execute(q, (host_id, user_id)).fetchone() if conn is not None else db.fetchone(q, (host_id, user_id))


def _cwd_refused(cwd: str) -> str:
    """Why a check may not run in this directory, else ""."""
    from . import permissions

    if len(cwd) > CWD_MAX:
        return "it is too long"
    if any(ord(c) < 32 for c in cwd):
        return "it contains control characters"
    if permissions.is_secret_path(cwd) or permissions.is_secret_dir(cwd):
        return "it is a secret-named file or credential directory"
    return ""


def normalize(user_id: int, raw, *, min_cooldown: int, existing: dict | None = None, conn=None) -> dict:
    """Validate a watch spec (API shape), falling back per field to existing."""
    from . import monitor, permissions, workspace

    raw = raw if isinstance(raw, dict) else {}
    ex = existing or {}

    def get(key, default=None):
        return raw[key] if key in raw else ex.get(key, default)

    if get("host_id") in (None, ""):
        raise _error("watch host is required")
    host_id = _int(get("host_id"), "watch host")
    host = _host(user_id, host_id, conn)
    if host is None:
        raise _error("watch host not found", 404)
    if host["auth_type"] != "agent":
        raise _error("watches run on a connector machine; SSH hosts are not supported")
    if host["disabled"]:
        raise _error("watch host is disabled")
    windows = workspace._is_windows_row(host)
    command = str(get("command") or "").strip()
    if not command:
        raise _error("check command is required")
    if len(command) > COMMAND_MAX:
        raise _error("check command is too long")
    cwd = str(get("cwd") or "~").strip() or "~"
    # A stored one is refused at its next check (_check), so its task can still be paused or renamed.
    why = _cwd_refused(cwd) if "cwd" in raw else ""
    if why:
        raise _error(f"check directory refused: {why}")
    why = permissions.check_probe_command(command, windows=windows, cwd=cwd)
    if why:
        raise _error(f"check command refused: {why}")
    every = _int(get("every_seconds", 300), "check interval")
    if not EVERY_MIN <= every <= EVERY_MAX:
        raise _error("check interval must be between 1 minute and 1 day")
    rule = str(get("condition") or "")
    if rule not in RULES:
        raise _error("condition must be one of " + ", ".join(RULES))
    pattern = str(get("pattern") or "")
    if rule in ("match", "no_match"):
        if not pattern.strip():
            raise _error("pattern is required for this condition")
        try:
            monitor.compile_pattern(pattern)
        except ValueError as exc:
            raise _error(str(exc)) from None
    else:
        pattern = ""
    cooldown = _int(get("cooldown_seconds", max(min_cooldown, every)), "cooldown")
    if cooldown < min_cooldown:
        raise _error(f"cooldown must be at least {min_cooldown // 60} min")
    if cooldown > COOLDOWN_MAX:
        raise _error("cooldown must be at most 7 days")
    return {
        "host_id": host_id,
        "host_alias": host["alias"],
        "command": command,
        "cwd": cwd,
        "every_seconds": every,
        "condition": rule,
        "pattern": pattern,
        "cooldown_seconds": cooldown,
    }


def save(conn, schedule_id: int, user_id: int, spec: dict, *, reset: bool, wake: bool = False) -> None:
    """Store a validated spec. reset clears the baseline and failure state
    (new or changed check); wake checks again now (resumed task)."""
    now = iso_utc(utcnow())
    found = conn.execute("SELECT every_seconds, last_check_at FROM task_watches WHERE schedule_id=?",
                         (schedule_id,)).fetchone()
    cols = (spec["host_id"], spec["command"], spec["cwd"], spec["every_seconds"], spec["condition"],
            spec["pattern"], spec["cooldown_seconds"])
    if found is None:
        conn.execute(
            """INSERT INTO task_watches(schedule_id, user_id, host_id, command, cwd, every_seconds, rule, pattern,
                   cooldown_seconds, next_check_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (schedule_id, user_id, *cols, now),
        )
        return
    conn.execute(
        """UPDATE task_watches SET host_id=?, command=?, cwd=?, every_seconds=?, rule=?, pattern=?,
               cooldown_seconds=?, checking_at=NULL WHERE schedule_id=?""",
        (*cols, schedule_id),
    )
    if reset:
        conn.execute(
            """UPDATE task_watches SET last_hash='', last_error='', last_output='', last_exit=NULL,
                   last_check_at=NULL, fail_streak=0, next_check_at=?
               WHERE schedule_id=?""",
            (now, schedule_id),
        )
    elif wake or spec["every_seconds"] != found["every_seconds"]:
        last = parse_iso_utc(found["last_check_at"] or "")
        due = now if wake or not last else max(now, iso_utc(last + timedelta(seconds=spec["every_seconds"])))
        conn.execute("UPDATE task_watches SET next_check_at=? WHERE schedule_id=?", (due, schedule_id))


def clip_output(text: str) -> str:
    from .schedules import _SECRET_RE

    return _SECRET_RE.sub("[redacted]", str(text or ""))[:OUTPUT_MAX]


def evaluate(spec: dict, last_hash: str, result: dict, *, mask=None) -> tuple[bool, str, str]:
    """One successful probe -> (hit, event text, stdout hash). A `changed`
    watch never fires on its first probe: that one only sets the baseline."""
    from . import monitor

    out = str(result.get("out") or "")
    code = result.get("exit")
    digest = hashlib.sha256(out.encode("utf-8", "replace")).hexdigest()
    rule = spec["condition"]
    event = out
    if rule == "changed":
        hit = bool(last_hash) and digest != last_hash
    elif rule in ("match", "no_match"):
        pattern = monitor.compile_pattern(spec["pattern"])
        lines = [line for line in out.splitlines() if monitor.match_line(line, pattern)]
        hit = bool(lines) if rule == "match" else not lines
        if lines:
            event = "\n".join(lines)
    elif rule == "exit_zero":
        hit = code == 0
    else:
        hit = code is not None and code != 0
    if rule.startswith("exit"):
        event = f"exit {code}\n{out}"
    return hit, clip_output(mask(event) if mask else event) or "(no output)", digest


async def probe(user_id: int, host_id: int, command: str, cwd: str) -> dict:
    """Run the check once on the connector: {exit, out, error}."""
    from . import agent_hub, workspace

    if not agent_hub.is_online(user_id, host_id):
        return {"exit": None, "out": "", "error": "connector offline"}
    try:
        data = await workspace._tool_exec(user_id, host_id, command, cwd, TIMEOUT_S)
    except Exception as exc:
        return {"exit": None, "out": "", "error": str(getattr(exc, "detail", "") or exc)[:200] or "check failed"}
    if data.get("timed_out"):
        return {"exit": None, "out": "", "error": "check timed out"}
    if data.get("exit") is None:
        return {"exit": None, "out": "", "error": str(data.get("error") or "check returned no exit status")[:200]}
    out, clipped = workspace._strip_connector_clip(str(data.get("out") or ""), bool(data.get("clipped")))
    if clipped:
        return {"exit": None, "out": "", "error": "check output truncated; limit the command's output"}
    return {"exit": data["exit"], "out": out, "error": ""}


def _notify(user_id: int, name: str, body: str, *, url="/tasks") -> None:
    from . import push

    task = asyncio.get_running_loop().create_task(push.notify_user(user_id, {
        "title": f"Fuse: {name or 'Task'}"[:140], "body": body[:220], "url": url,
    }))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _fires_last_day(schedule_id: int) -> int:
    since = iso_utc(utcnow() - timedelta(days=1))
    row = db.fetchone(
        "SELECT COUNT(*) AS n FROM schedule_fires WHERE schedule_id=? AND `trigger`='watch' "
        "AND ((run_id IS NOT NULL AND run_id<>'') OR status='completed') AND started_at >= ?",
        (schedule_id, since),
    )
    return int(row["n"] if row else 0)


def clear_failure(conn, sid: int) -> None:
    conn.execute(
        """UPDATE chat_schedules SET last_status='', last_error='', updated_at=?
           WHERE id=? AND last_status='failed' AND last_error LIKE ?""",
        (db.now(), sid, CHECK_FAILING + "%"),
    )


def record_result(conn, item, result, *, fired=False, capped=False):
    """Under the schedule and probe locks. A hit consumes its baseline and
    cooldown in the run's transaction, even if the worker never returns."""
    watch = item["watch"]
    sid = item["id"]
    now = utcnow()
    every = watch["every_seconds"]
    manual = result["manual"]
    if error := result["error"]:
        streak = watch["fail_streak"] + 1
        delay = max(every, min(every * 2 ** min(streak, 6), BACKOFF_CAP))
        conn.execute(
            """UPDATE task_watches SET last_check_at=?, last_error=?, fail_streak=?, next_check_at=?, checking_at=NULL
               WHERE schedule_id=?""",
            (iso_utc(now), error[:200], streak,
             watch["next_check_at"] if manual else iso_utc(now + timedelta(seconds=delay)), sid),
        )
        if streak == FAIL_ALERT:
            conn.execute(
                "UPDATE chat_schedules SET last_status='failed', last_error=?, updated_at=? WHERE id=?",
                ((CHECK_FAILING + error)[:200], db.now(), sid),
            )
            return f"Watch check failing: {error}"
        return None
    digest = watch["last_hash"] if manual or (result["hit"] and not fired) else result["digest"]
    conn.execute(
        """UPDATE task_watches SET last_check_at=?, last_exit=?, last_output=?, last_error='', fail_streak=0,
               last_hash=?, next_check_at=?, checking_at=NULL, last_fired_at=? WHERE schedule_id=?""",
        (iso_utc(now), result["exit"], clip_output(result["out"]), digest,
         watch["next_check_at"] if manual else iso_utc(now + timedelta(seconds=every)),
         iso_utc(now) if fired else watch["last_fired_at"], sid),
    )
    clear_failure(conn, sid)
    if capped:
        conn.execute("UPDATE chat_schedules SET paused=1, updated_at=? WHERE id=?", (db.now(), sid))
        return f"Paused: it fired {DAY_FIRE_CAP} times in 24 hours."


def _store(item, result, fired, capped):
    from . import schedules

    with db.tx() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = schedules._lock_schedule(conn, item["user_id"], item["id"])
        # Admission may already have consumed the claim, or an edit, a
        # deletion or a replacement probe may have invalidated it.
        if current and schedules.same_config(item, current):
            return record_result(conn, item, result, fired=fired, capped=capped)
        if current and (current.get("watch") or {}).get("checking_at") == item["_claim"]:
            conn.execute("UPDATE task_watches SET checking_at=NULL WHERE schedule_id=?", (item["id"],))


async def check(item: dict, *, fire: bool = True) -> dict:
    """Manual and automatic probes own the same exclusive claim."""
    from . import schedules

    uid = item["user_id"]
    _running[uid] = _running.get(uid, 0) + 1
    try:
        if _running[uid] > USER_CHECKS or sum(_running.values()) > GLOBAL_CHECKS:
            raise _error("too many checks in progress", 429)
        if not item.get("_claim"):
            item = await asyncio.to_thread(_claim_one, uid, item["id"], manual=not fire, expected=item)
            if not item:
                raise _error("watch changed or a check is already in progress", 409)
        current = await asyncio.to_thread(schedules.get_schedule, uid, item["id"])
        if not current or not schedules.same_config(item, current):
            raise _error("watch changed", 409)
        return await _check(item, fire)
    except BaseException:
        if item and item.get("_claim"):
            await asyncio.to_thread(
                db.execute, "UPDATE task_watches SET checking_at=NULL WHERE schedule_id=? AND checking_at=?",
                (item["id"], item["_claim"]),
            )
        raise
    finally:
        _running[uid] -= 1
        if not _running[uid]:
            _running.pop(uid, None)


async def _check(item, fire):
    from . import hosts, permissions, schedules, workspace

    watch = item.get("watch") or {}
    sid, user_id = item["id"], item["user_id"]
    host = await asyncio.to_thread(hosts.host_row, user_id, watch["host_id"]) if watch.get("host_id") else None
    error = ""
    result = None
    if host is None:
        error = "watch host was removed"
    elif host["disabled"]:
        error = "host is disabled"
    elif host["auth_type"] != "agent":
        error = "watch host is not a connector"
    else:
        cwd = watch.get("cwd") or "~"
        if why := _cwd_refused(cwd):
            error = f"check directory refused: {why}"
        elif why := permissions.check_probe_command(watch.get("command") or "", windows=workspace._is_windows_row(host), cwd=cwd):
            error = f"check command refused: {why}"
        else:
            with workspace.host_scope(host):
                result = await probe(user_id, int(host["id"]), watch["command"], cwd)
            error = result["error"]
    mode = item.get("_assistant")
    mask = None
    if mode:
        from . import secret_guard

        registry = await asyncio.to_thread(secret_guard.map_for, user_id)
        if registry.broken:
            error = "protected values unavailable"
        elif not error and result["exit"] != 0 and watch["condition"] not in ("exit_zero", "exit_nonzero"):
            error = f"check exited with status {result['exit']}"
        def mask(text):
            return secret_guard.mask_text(registry, text)

        error = schedules.sanitize_schedule_error(mask(error))
    hit = fired = capped = False
    result = {**(result or {}), "error": error, "manual": not fire}
    if not error:
        hit, event, digest = evaluate(watch, watch["last_hash"], result, mask=mask)
        if mask:
            result["out"] = mask(result["out"])
        result.update(hit=hit, digest=digest)
        last = parse_iso_utc(watch.get("last_fired_at") or "")
        cooling = last is not None and (utcnow() - last).total_seconds() < watch["cooldown_seconds"]
        if fire and hit and not cooling:
            current = await asyncio.to_thread(schedules.get_schedule, user_id, sid)
            if current and schedules.same_config(item, current):
                capped = await asyncio.to_thread(_fires_last_day, sid) >= DAY_FIRE_CAP
                if not capped and mode == "notify":
                    from . import assistant_watches

                    fired = await asyncio.to_thread(assistant_watches.deliver, item, event, result)
                elif not capped:
                    fired = await schedules.fire_event(item, event, host_alias=host["alias"], probe_result=result)
    # An assistant delivery already consumed the probe in its own commit.
    alert = None if mode and fired else await asyncio.to_thread(_store, item, result, fired, capped)
    if mode:
        from . import assistant_brain

        assistant_brain.board_changed(user_id)
        if fired and mode == "notify":
            _notify(user_id, item["name"], "Watch matched. Open your assistant for the result.", url="/assistant")
    if alert:
        _notify(user_id, item.get("name") or "", alert)
    return {"hit": hit, "fired": fired, "error": error}


def recover() -> None:
    """Startup: no check survives a restart."""
    db.execute("UPDATE task_watches SET checking_at=NULL WHERE checking_at IS NOT NULL")


def _claim_one(uid, sid, *, manual=False, expected=None):
    from . import schedules

    with db.tx() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Take the schedule lock first, like PATCH and run admission. Read the
        # snapshot only after both locks, so the claim belongs to this spec.
        current = schedules._lock_schedule(conn, uid, sid)
        if not current or not current["watch"] or (expected and not schedules.same_config(expected, current)):
            return None
        now = utcnow()
        checking = parse_iso_utc(current["watch"]["checking_at"] or "")
        if checking and checking >= now - timedelta(seconds=CLAIM_STALE_S):
            return None
        item = schedules.get_schedule(uid, sid, conn=conn)
        watch = item["watch"]
        if not manual and (not item["enabled"] or item["paused"] or (item["ends_at"] and item["ends_at"] < iso_utc(now))):
            return None
        if not expected and (not watch["next_check_at"] or watch["next_check_at"] > iso_utc(now)):
            return None
        if schedules.assistant_watch(item):
            from . import assistant_brain, assistant_watches

            item["_assistant"] = assistant_watches.binding(conn, item)
            if not item["_assistant"]:
                conn.execute("UPDATE chat_schedules SET paused=1, updated_at=? WHERE id=?", (db.now(), sid))
                assistant_brain.board_changed(uid)
                return None
        token = now.isoformat(timespec="microseconds").replace("+00:00", "Z")
        conn.execute("UPDATE task_watches SET checking_at=? WHERE schedule_id=?", (token, sid))
        item["_claim"] = token
        return item


def _claim(limit: int) -> list[dict]:
    global _due_cursor
    now = utcnow()
    stamp, sid = _due_cursor
    rows = db.fetchall(
        """SELECT w.schedule_id, w.user_id, w.next_check_at, w.checking_at, s.enabled, s.paused, s.ends_at, s.recur_kind
           FROM task_watches w JOIN chat_schedules s ON s.id=w.schedule_id
           WHERE w.next_check_at<=? AND (w.next_check_at>? OR (w.next_check_at=? AND w.schedule_id>?))
           ORDER BY w.next_check_at, w.schedule_id LIMIT ?""",
        (iso_utc(now), stamp, stamp, sid, _DUE_PAGE + 1),
    )
    # Page past paused watches and owners at their limit, even if none of
    # their checks can be claimed. _claim_one rechecks under both locks.
    _due_cursor = (rows[-2]["next_check_at"], rows[-2]["schedule_id"]) if len(rows) > _DUE_PAGE else ("", 0)
    stale = iso_utc(now - timedelta(seconds=CLAIM_STALE_S))
    counts = Counter(_running.copy())
    ready = []
    for row in rows[:_DUE_PAGE]:
        if row["recur_kind"] != "watch" or not row["enabled"] or row["paused"]:
            continue
        if row["ends_at"] and row["ends_at"] < iso_utc(now):
            continue
        uid = row["user_id"]
        if (row["checking_at"] or "") >= stale or counts[uid] >= USER_CHECKS:
            continue
        ready.append((counts[uid], row))
        counts[uid] += 1
    ready.sort(key=lambda entry: entry[0])
    items = []
    for _, row in ready[:limit]:
        item = _claim_one(row["user_id"], row["schedule_id"])
        if item:
            items.append(item)
    return items


async def _run(item: dict) -> None:
    from .schedules import ScheduleError

    try:
        await check(item)
    except ScheduleError as exc:
        logger.info("Watch %s check skipped: %s", item.get("id"), exc.detail)
    except Exception:
        logger.exception("Watch %s check failed", item.get("id"))


async def tick() -> None:
    free = GLOBAL_CHECKS - sum(_running.values())
    if free <= 0:
        return
    for item in await asyncio.to_thread(_claim, free):
        task = asyncio.create_task(_run(item), name=f"fuse-watch-{item['id']}")
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)


async def loop(app):
    while True:
        try:
            await tick()
            app.state.watches_beat = asyncio.get_running_loop().time()
        except Exception:
            logger.exception("watch tick failed")
        await asyncio.sleep(TICK_S)
