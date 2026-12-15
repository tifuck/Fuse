"""Watch tasks: a read-only check command on one of the user's connectors,
run on an interval by the server; when its condition holds, the task's LLM
run starts through schedules.fire_event. One loop, claims like schedules."""
from __future__ import annotations

import asyncio
import hashlib
import logging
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
    why = permissions.check_probe_command(command, windows=windows)
    if why:
        raise _error(f"check command refused: {why}")
    cwd = str(get("cwd") or "~").strip()[:CWD_MAX] or "~"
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
    found = conn.execute("SELECT schedule_id FROM task_watches WHERE schedule_id=?", (schedule_id,)).fetchone()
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
               cooldown_seconds=? WHERE schedule_id=?""",
        (*cols, schedule_id),
    )
    if reset:
        conn.execute(
            """UPDATE task_watches SET last_hash='', last_error='', fail_streak=0, next_check_at=?
               WHERE schedule_id=?""",
            (now, schedule_id),
        )
    elif wake:
        conn.execute("UPDATE task_watches SET next_check_at=? WHERE schedule_id=?", (now, schedule_id))


def clip_output(text: str) -> str:
    from .schedules import _SECRET_RE

    return _SECRET_RE.sub("[redacted]", str(text or ""))[:OUTPUT_MAX]


def evaluate(spec: dict, last_hash: str, result: dict) -> tuple[bool, str, str]:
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
    return hit, clip_output(event) or "(no output)", digest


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
    if data.get("exit") is None and data.get("error"):
        return {"exit": None, "out": "", "error": str(data["error"])[:200]}
    return {"exit": data.get("exit"), "out": str(data.get("out") or ""), "error": ""}


def _notify(user_id: int, name: str, body: str) -> None:
    from . import push

    task = asyncio.get_running_loop().create_task(push.notify_user(user_id, {
        "title": f"Fuse · {name or 'Task'}"[:140], "body": body[:220], "url": "/tasks",
    }))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _fires_last_day(schedule_id: int) -> int:
    since = iso_utc(utcnow() - timedelta(days=1))
    row = db.fetchone(
        "SELECT COUNT(*) AS n FROM schedule_fires WHERE schedule_id=? AND `trigger`='watch' "
        "AND run_id IS NOT NULL AND run_id<>'' AND started_at >= ?",
        (schedule_id, since),
    )
    return int(row["n"] if row else 0)


async def check(item: dict, *, fire: bool = True) -> dict:
    """Probe one watch task, store the result and, when its condition holds
    outside the cooldown, start its run. Returns {hit, fired, error}."""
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
    else:
        why = permissions.check_probe_command(watch.get("command") or "", windows=workspace._is_windows_row(host))
        if why:
            error = f"check command refused: {why}"
        else:
            result = await probe(user_id, int(host["id"]), watch["command"], watch.get("cwd") or "~")
            error = result["error"]
    now = utcnow()
    every = int(watch.get("every_seconds") or 300)
    if error:
        streak = int(watch.get("fail_streak") or 0) + 1
        delay = max(every, min(every * 2 ** min(streak, 6), BACKOFF_CAP))
        await asyncio.to_thread(
            db.execute,
            """UPDATE task_watches SET last_check_at=?, last_error=?, fail_streak=?, next_check_at=?, checking_at=NULL
               WHERE schedule_id=?""",
            (iso_utc(now), error[:200], streak, iso_utc(now + timedelta(seconds=delay)), sid),
        )
        if streak == FAIL_ALERT:
            await asyncio.to_thread(
                db.execute,
                "UPDATE chat_schedules SET last_status='failed', last_error=?, updated_at=? WHERE id=?",
                ((CHECK_FAILING + error)[:200], db.now(), sid),
            )
            _notify(user_id, item.get("name") or "", f"Watch check failing: {error}")
        return {"hit": False, "fired": False, "error": error}
    last_hash = watch.get("last_hash") or ""
    hit, event, digest = evaluate(watch, last_hash, result)
    fired = False
    last_fired = parse_iso_utc(watch.get("last_fired_at") or "")
    cooling = last_fired is not None and (now - last_fired).total_seconds() < int(watch.get("cooldown_seconds") or 0)
    if fire and hit and not cooling:
        if await asyncio.to_thread(_fires_last_day, sid) >= DAY_FIRE_CAP:
            await asyncio.to_thread(
                db.execute, "UPDATE chat_schedules SET paused=1, updated_at=? WHERE id=?", (db.now(), sid))
            _notify(user_id, item.get("name") or "", f"Paused: it fired {DAY_FIRE_CAP} times in 24 hours.")
        else:
            fired = await schedules.fire_event(item, event, host_alias=host["alias"])
    # A hit that did not start a run keeps the old baseline: the next check
    # sees the same change and tries again.
    new_hash = digest if (fired or not hit) else (last_hash or digest)
    await asyncio.to_thread(
        db.execute,
        """UPDATE task_watches SET last_check_at=?, last_exit=?, last_output=?, last_error='', fail_streak=0,
               last_hash=?, next_check_at=?, checking_at=NULL""" + (", last_fired_at=?" if fired else "") +
        " WHERE schedule_id=?",
        (iso_utc(now), result.get("exit"), clip_output(result.get("out")), new_hash,
         iso_utc(now + timedelta(seconds=every)), *((iso_utc(now),) if fired else ()), sid),
    )
    if int(watch.get("fail_streak") or 0) >= FAIL_ALERT:
        await asyncio.to_thread(
            db.execute,
            """UPDATE chat_schedules SET last_status='', last_error='', updated_at=?
               WHERE id=? AND last_status='failed' AND last_error LIKE ?""",
            (db.now(), sid, CHECK_FAILING + "%"),
        )
    return {"hit": hit, "fired": fired, "error": ""}


def recover() -> None:
    """Startup: no check survives a restart."""
    db.execute("UPDATE task_watches SET checking_at=NULL WHERE checking_at IS NOT NULL")


def _claim(limit: int) -> list[dict]:
    from . import schedules

    now = utcnow()
    stale = iso_utc(now - timedelta(seconds=CLAIM_STALE_S))
    claimed = []
    with db.tx() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            """SELECT w.schedule_id, w.user_id FROM task_watches w
               JOIN chat_schedules s ON s.id=w.schedule_id
               WHERE s.enabled=1 AND s.paused=0 AND s.recur_kind='watch'
                 AND w.next_check_at IS NOT NULL AND w.next_check_at <= ?
                 AND (w.checking_at IS NULL OR w.checking_at < ?)
               ORDER BY w.next_check_at LIMIT 32""" + db.for_update(conn),
            (iso_utc(now), stale),
        ).fetchall()
        for row in rows:
            if len(claimed) >= limit:
                break
            uid = int(row["user_id"])
            if _running.get(uid, 0) + sum(1 for c in claimed if c[1] == uid) >= USER_CHECKS:
                continue
            conn.execute("UPDATE task_watches SET checking_at=? WHERE schedule_id=?", (iso_utc(now), row["schedule_id"]))
            claimed.append((int(row["schedule_id"]), uid))
    items = []
    for sid, uid in claimed:
        item = schedules.get_schedule(uid, sid)
        if item and item.get("watch"):
            items.append(item)
        else:
            db.execute("UPDATE task_watches SET checking_at=NULL WHERE schedule_id=?", (sid,))
    return items


async def _run(item: dict) -> None:
    uid = item["user_id"]
    _running[uid] = _running.get(uid, 0) + 1
    try:
        await check(item)
    except Exception:
        logger.exception("Watch %s check failed", item.get("id"))
        await asyncio.to_thread(
            db.execute, "UPDATE task_watches SET checking_at=NULL, next_check_at=? WHERE schedule_id=?",
            (iso_utc(utcnow() + timedelta(seconds=EVERY_MIN)), item["id"]))
    finally:
        _running[uid] -= 1
        if not _running[uid]:
            _running.pop(uid, None)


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
