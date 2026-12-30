"""How each search engine fares from each web exit, and which ones a query uses.

Engines judge the IP a request comes from, so everything here is kept per
exit (egress.key(): one user's connector). A block or rate limit rests that
engine on that exit only, with exponential backoff; a run of timeouts rests
it briefly. Each exit ranks its general engines by a moving success score and
a query asks only the best few (GENERAL_PER_QUERY), so a connector does not
send every engine every query and a failing engine stops costing a slot.

Counts go to search_engine_stats, one row per UTC day, machine and engine,
written as one upsert batch at most every FLUSH_S seconds, off the event loop
(the same shape as app/tool_stats.py). The row also carries the last outcome
and when the engine's rest ends, so Settings › Web search can show them from
any process. Recording never raises and never waits on the database.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from . import egress

logger = logging.getLogger(__name__)

TABLE = "search_engine_stats"
OUTCOMES = ("ok", "empty", "blocked", "rate", "failed", "timeout", "late")
BLOCK_REST = 300.0
RATE_REST = 60.0
REST_MAX = 3600.0
TIMEOUT_STRIKES = 3
TIMEOUT_REST = 60.0
# Starting score of an engine an exit has not tried; ALPHA weighs the latest outcome.
PRIOR = 0.6
ALPHA = 0.3
# Least seconds between two requests to one engine from one exit: these rate-limit bursts.
MIN_GAP = {"google": 1.0, "mojeek": 1.0}
FLUSH_S = 60
PRUNE_S = 3600
KEEP_DAYS = 14
MAX_EXITS = 4096
MAX_PENDING = 20_000


class _State:
    __slots__ = ("score", "ms", "strikes", "timeouts", "until", "last", "outcome")

    def __init__(self) -> None:
        self.score = PRIOR
        self.ms = 0.0
        self.strikes = 0
        self.timeouts = 0
        self.until = 0.0  # monotonic end of a rest
        self.last = 0.0  # monotonic time of the last request
        self.outcome = ""


# shortcut: state lives in this process and starts fresh on restart (one failed request per engine relearns it);
# seed it from search_engine_stats if restarts become frequent.
_states: dict[str, dict[str, _State]] = {}
# (host id, engine, UTC day) -> counts in OUTCOMES order, then total ms, timed calls, last outcome, rest end (unix)
_pending: dict[tuple[int, str, str], list] = {}
_lock = threading.Lock()
_flushed = time.monotonic()
_pruned = 0.0
_task: asyncio.Task | None = None


def reset() -> None:
    with _lock:
        _states.clear()
        _pending.clear()


def _exit_states() -> dict[str, _State]:
    key = egress.key()
    states = _states.get(key)
    if states is None:
        if len(_states) >= MAX_EXITS:
            _states.pop(next(iter(_states)))
        states = _states[key] = {}
    return states


def _state(engine: str) -> _State:
    states = _exit_states()
    st = states.get(engine)
    if st is None:
        st = states[engine] = _State()
    return st


def outcome(status: int, error: str | None, has_hits: bool) -> str:
    """One provider answer as an outcome: what the engine did, not what the query found."""
    if has_hits:
        return "ok"
    err = (error or "").lower()
    if err in ("blocked", "challenge", "captcha") or status in (403, 451, 999):
        return "blocked"
    if err == "rate" or status == 429:
        return "rate"
    if err == "timeout":
        return "timeout"
    if err == "empty" and status == 200:
        return "empty"
    return "failed"


def _ready(st: _State | None, engine: str, now: float) -> bool:
    return st is None or (st.until <= now and now - st.last >= MIN_GAP.get(engine, 0.0))


def resting(engine: str) -> bool:
    """Whether this exit should leave the engine out of the next query."""
    return not _ready(_exit_states().get(engine), engine, time.monotonic())


def choose(engines: list[str], want: int) -> list[str]:
    """The `want` best of `engines` (in their default order of preference) for this exit.
    Resting ones are left out; if all rest, the ones whose rest ends first are used anyway."""
    now = time.monotonic()
    states = _exit_states()
    ready = [e for e in engines if _ready(states.get(e), e, now)]
    if not ready:
        ready = sorted(engines, key=lambda e: states[e].until if e in states else 0.0)[:want]
    order = {e: i for i, e in enumerate(engines)}
    ready.sort(key=lambda e: (-round(states[e].score if e in states else PRIOR, 2), order[e]))
    return ready[:want]


def started(engines) -> None:
    now = time.monotonic()
    for engine in engines:
        _state(engine).last = now


def record(engine: str, result: str, ms: int) -> None:
    """Count one outcome for the current exit and adjust its rest and score. Never raises."""
    global _flushed, _task
    try:
        via = egress.current()
        if via is None or result not in OUTCOMES:
            return
        st = _state(engine)
        now = time.monotonic()
        if result in ("ok", "empty"):
            st.score += ALPHA * (1.0 - st.score)
            st.ms = ms if not st.ms else st.ms + ALPHA * (ms - st.ms)
            st.strikes = st.timeouts = 0
            st.until = 0.0
        elif result in ("blocked", "rate"):
            st.score += ALPHA * (0.0 - st.score)
            rest = (BLOCK_REST if result == "blocked" else RATE_REST) * 2 ** st.strikes
            st.until = max(st.until, now + min(REST_MAX, rest))
            st.strikes = min(st.strikes + 1, 10)
        elif result in ("timeout", "failed"):
            st.score += ALPHA * (0.0 - st.score)
            st.timeouts += 1
            if st.timeouts >= TIMEOUT_STRIKES:
                st.until = max(st.until, now + TIMEOUT_REST)
                st.timeouts = 0
        # "late": cut at the soft deadline because others answered; no judgement.
        st.outcome = result
        rest_end = int(time.time() + st.until - now) if st.until > now else 0
        key = (int(via[1]), engine[:32], datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        with _lock:
            row = _pending.get(key)
            if row is None:
                if len(_pending) >= MAX_PENDING:
                    return  # a database outage: drop, do not grow
                row = _pending[key] = [0] * len(OUTCOMES) + [0, 0, "", 0]
            row[OUTCOMES.index(result)] += 1
            if result != "late":
                row[len(OUTCOMES)] += max(0, int(ms))
                row[len(OUTCOMES) + 1] += 1
            row[-2] = result
            row[-1] = rest_end
        if time.monotonic() - _flushed >= FLUSH_S and (_task is None or _task.done()):
            _flushed = time.monotonic()
            _task = asyncio.get_running_loop().create_task(asyncio.to_thread(flush))
    except Exception:
        logger.debug("search health skipped", exc_info=True)


def _stamp(unix: int) -> str:
    return datetime.fromtimestamp(unix, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if unix else ""


def flush() -> None:
    """Write every pending count in one transaction. Never raises."""
    global _pruned
    from .. import db

    with _lock:
        batch = sorted(
            (day, host, engine, *row[:-2], row[-2], _stamp(row[-1]))
            for (host, engine, day), row in _pending.items()
        )
        _pending.clear()
    if batch:
        sums = ", ".join(f"{c}={c}+excluded.{c}" for c in (*OUTCOMES, "total_ms", "timed"))
        try:
            with db.tx() as conn:
                conn.executemany(
                    f"""INSERT INTO {TABLE} (day, host_id, engine, {", ".join(OUTCOMES)}, total_ms, timed,
                         last_outcome, rest_until)
                       VALUES ({", ".join("?" * (len(OUTCOMES) + 7))})
                       ON CONFLICT(day, host_id, engine) DO UPDATE SET {sums},
                         last_outcome=excluded.last_outcome, rest_until=excluded.rest_until""",
                    batch,
                )
        except Exception:
            # shortcut: a failed batch is dropped (counts, not records), like tool_stats.
            logger.warning("search health: dropped a batch of %d rows", len(batch), exc_info=True)
    if time.monotonic() - _pruned >= PRUNE_S:
        _pruned = time.monotonic()
        prune()


def prune() -> None:
    """Delete stats past KEEP_DAYS and expired cached searches. Never raises."""
    from .. import db

    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    try:
        db.execute(f"DELETE FROM {TABLE} WHERE day < ?", (cutoff,))
        db.execute("DELETE FROM search_cache WHERE expires_at < ? LIMIT 5000", (db.now(),))
    except Exception:
        logger.warning("search health: prune failed", exc_info=True)


def machine_stats(host_ids: list[int], days: int = 7) -> dict[int, list[dict]]:
    """Per machine, each engine's last `days` of counts, last outcome and rest, best first."""
    from .. import db

    if not host_ids:
        return {}
    since = (datetime.now(timezone.utc) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    marks = ",".join("?" * len(host_ids))
    rows = db.fetchall(
        f"""SELECT host_id, engine, day, {", ".join(OUTCOMES)}, total_ms, timed, last_outcome, rest_until
            FROM {TABLE} WHERE host_id IN ({marks}) AND day >= ? ORDER BY day""",
        (*[int(h) for h in host_ids], since),
    )
    now = db.now()
    out: dict[tuple[int, str], dict] = {}
    for row in rows:
        item = out.setdefault((int(row["host_id"]), row["engine"]), {
            "engine": row["engine"], **{k: 0 for k in OUTCOMES}, "total_ms": 0, "timed": 0,
        })
        for k in (*OUTCOMES, "total_ms", "timed"):
            item[k] += int(row[k] or 0)
        item["last"] = row["last_outcome"] or ""
        rest = row["rest_until"] or ""
        item["resting_until"] = rest if rest > now else ""
    by_host: dict[int, list[dict]] = {}
    for (host, _), item in out.items():
        worked = item["ok"] + item["empty"]
        judged = sum(item[k] for k in OUTCOMES if k != "late")
        item["success"] = round(100 * worked / judged) if judged else None
        item["avg_ms"] = round(item["total_ms"] / item["timed"]) if item["timed"] else None
        item["requests"] = judged + item["late"]
        by_host.setdefault(host, []).append(item)
    for items in by_host.values():
        items.sort(key=lambda i: (-(i["success"] if i["success"] is not None else -1), i["engine"]))
    return by_host
