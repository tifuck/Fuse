"""Pool usage/quota refreshes started by chat requests, run off the request.

A chat routes on the stored snapshot instead of waiting for the slowest stale
account; the refresh it starts lands for the requests after it. At most one
refresh per provider runs at a time.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from datetime import timedelta

from .. import accounts, db
from ..providers import creds
from . import pool_pick, pool_policy
from .pool_session import chosen, lookup
from .token_store import log_refresh_failures

logger = logging.getLogger(__name__)

# A provider's refresh starts again at most this long after its last one
# started: each run re-reads every account of the pool, and what it refreshes
# (usage, quota) is kept for minutes anyway.
MIN_INTERVAL = 30.0

# The last task per provider; also the strong reference that keeps a running
# one from being collected.
_running: dict[str, tuple[asyncio.Task, float]] = {}


def _finished(name: str, task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning("%s pool refresh failed", name, exc_info=task.exception())


def start(name: str, refresh, *, min_interval: float = MIN_INTERVAL) -> asyncio.Task:
    """Run refresh() in the background unless this provider's last one is
    still running or started under min_interval ago; returns that task then."""
    last = _running.get(name)
    if last is not None and last[0].get_loop() is asyncio.get_running_loop() and (
            not last[0].done() or time.monotonic() - last[1] < min_interval):
        return last[0]
    task = asyncio.get_running_loop().create_task(refresh(), name=f"pool-refresh-{name}")
    _running[name] = (task, time.monotonic())
    task.add_done_callback(lambda done: _finished(name, done))
    return task


async def wait(task: asyncio.Task) -> None:
    """Wait for a started refresh; its failure is already logged. Cancelling
    the waiter leaves the refresh running."""
    try:
        await asyncio.shield(task)
    except Exception:
        pass


# One sweep reads at most this many of a provider's accounts at once, so a
# pool of hundreds is read a few at a time instead of all in one burst.
CONCURRENCY = 4
# Token refreshes come due spread out; this caps a backlog (after downtime).
TOKEN_CONCURRENCY = 8
# Only a selected account can hold up its caller; a slow rotation still
# finishes in the background after the caller leaves.
REFRESH_WAIT = 2.0
# After a usage read answers 429, that provider's sweeps and the usage walk
# leave it alone this long; the accounts not read stay stale for later.
RATE_LIMIT_PAUSE = 300.0
_paused_until: dict[str, float] = {}
_LIMITED = re.compile(r"\bhttp 429\b")


def paused(name: str) -> bool:
    return time.monotonic() < _paused_until.get(name, 0.0)


def note_result(name: str, result) -> None:
    """Pause the provider when a refresher's stored billing says 429."""
    if isinstance(result, dict) and _LIMITED.search(str(result.get("last_error") or "")):
        if not paused(name):
            logger.warning("%s answered 429 to a usage read; pausing its usage reads for %ss", name, RATE_LIMIT_PAUSE)
        _paused_until[name] = time.monotonic() + RATE_LIMIT_PAUSE


async def each(rows, run_one, what: str, *, limit: int = CONCURRENCY) -> list:
    """run_one(row) for every row, at most `limit` at a time; failures are
    logged and returned in place, as gather(return_exceptions=True) does."""
    slots = asyncio.Semaphore(limit)

    async def one(row):
        async with slots:
            return await run_one(row)

    results = await asyncio.gather(*(one(row) for row in rows), return_exceptions=True)
    log_refresh_failures(what, rows, results)
    return results


def _stale(rows, ttl: float) -> list:
    def fresh(row) -> bool:
        try:
            extra = accounts.cred_extra(row)
        except Exception:
            return False
        billing = extra.get("billing")
        return isinstance(billing, dict) and creds.usage_fresh(billing, ttl)

    return [row for row in rows if not fresh(row)]


async def sweep(name: str, rows, refresh_one, what: str, *, ttl: float, force: bool = False) -> None:
    """A pool's usage refresh: the accounts not read within ttl (all of them
    when forced), CONCURRENCY at a time, stopping once the provider answers
    429. Fresh accounts are dropped here, in a thread, so a large pool costs
    no per-account task or lock on every request."""
    if paused(name):
        return
    if not force:
        rows = await asyncio.to_thread(_stale, rows, ttl)

    async def one(row):
        if paused(name):
            return None
        result = await refresh_one(row)
        note_result(name, result)
        return result

    await each(rows, one, what)


# Request-path token refresh (refresh_due(rows)): per provider, the accounts
# last scanned (ids and stored extras) and the earliest time one of their
# tokens comes due. A request rescans only once an account changed (a new
# token, a re-link, an account added or disabled) or that time has passed;
# the background refresh loop still scans every cycle.
_scans: dict[str, tuple[int, float]] = {}


def _accounts_key(rows) -> int:
    return hash(tuple(sorted((int(row["id"]), str(row["extra"] or "")) for row in rows)))


def scan_due(name: str, rows) -> bool:
    seen = _scans.get(name)
    return seen is None or seen[0] != _accounts_key(rows) or time.time() >= seen[1]


def scanned(name: str, rows, due_at) -> None:
    """due_at: when each scanned account's token comes due (Unix seconds)."""
    _scans[name] = (_accounts_key(rows), min(due_at, default=math.inf))


# A request waits only for tokens that expire within URGENT (or already did);
# the rest of what is due refreshes in the background, one refresh per account
# at a time. After a failed one, requests leave that account alone for
# RETRY_AFTER seconds; the background loop still retries it every cycle.
URGENT = timedelta(seconds=60)
RETRY_AFTER = 60.0
_refreshing: dict[tuple[str, int], asyncio.Task] = {}
_retry_at: dict[tuple[str, int], float] = {}


def _refreshed(key: tuple[str, int], what: str, task: asyncio.Task) -> None:
    if _refreshing.get(key) is task:
        del _refreshing[key]
    error = None if task.cancelled() else task.exception()
    if task.cancelled() or error is not None or not task.result():
        _retry_at[key] = time.monotonic() + RETRY_AFTER
    else:
        _retry_at.pop(key, None)
    if error is not None:
        logger.warning("%s failed for credential %s", what, key[1], exc_info=error)


async def refresh_tokens(name: str, due, urgent, refresh_one, what: str) -> bool:
    """A request's due tokens: waits for the urgent ones and starts the rest
    in the background. True when the request waited for a refresh."""
    loop = asyncio.get_running_loop()
    now = time.monotonic()
    urgent_ids = {int(cred["id"]) for cred in urgent}
    waits = []
    for cred in due:
        key = (name, int(cred["id"]))
        task = _refreshing.get(key)
        if task is None or task.done() or task.get_loop() is not loop:
            if now < _retry_at.get(key, 0.0):
                continue
            if len(_refreshing) >= TOKEN_CONCURRENCY:
                if key[1] in urgent_ids:
                    raise TimeoutError("Token refresh at capacity")
                continue
            task = _refreshing[key] = loop.create_task(refresh_one(cred), name=f"token-refresh-{name}-{key[1]}")
            task.add_done_callback(lambda done, key=key: _refreshed(key, what, done))
        if key[1] in urgent_ids:
            waits.append(task)
    if waits:
        await asyncio.wait(waits)
    return bool(waits)


async def pool_rows(source, user_id, only_id=None) -> list:
    """Request-local credentials. Never store a caller's eligibility on a source."""
    with db.read_memo():
        return await asyncio.to_thread(pool_policy.load_credentials, source.source_id, source.type_id,
                                       user_id, only_id=only_id)


async def admit(source, user_id, routing, tried, why, *, refresh_due=None, picker=None, **options):
    """Return a reserved account. No worker can acquire a slot after the
    caller is cancelled. A healthy pin needs neither a pool scan nor another
    account's token refresh; failover still checks the full lending policy."""
    if len(tried) >= pool_pick.MAX_ACCOUNTS:
        return None
    prefer, hint, primary = routing
    pick = picker or source._pick
    target = prefer or hint
    excluded = set(tried)
    while len(excluded) < pool_pick.MAX_ACCOUNTS:
        if target in excluded:
            target = None
        rows = await pool_rows(source, user_id, target)
        why.clear()
        picked = pick(creds=rows, exclude=excluded, prefer_id=prefer, hint_id=hint,
                      primary_id=primary, owner_id=user_id, why=why, admit=True, **options)
        if not picked:
            if target is None or (target == prefer and any(reason == "busy" for _, reason in why)):
                return None
            target = None
            continue
        if refresh_due is None:
            return picked
        cred = picked[0]
        cid = int(cred["id"])
        try:
            async with asyncio.timeout(REFRESH_WAIT):
                if not await refresh_due([cred]):
                    return picked
        except TimeoutError:
            pool_pick.release(cid)
            why.append((cred, "busy"))
            return None
        except BaseException:
            pool_pick.release(cid)
            raise
        # Rotation can disable the account, and ownership, lending terms or
        # plan eligibility may have changed while we waited. Recheck all of it.
        pool_pick.release(cid)
        rows = await pool_rows(source, user_id, cid)
        picked = pick(creds=rows, exclude=excluded, prefer_id=prefer, hint_id=hint,
                      primary_id=primary, owner_id=user_id, why=why, admit=True, **options)
        if picked or (cid == prefer and any(reason == "busy" for _, reason in why)):
            return picked
        excluded.add(cid)
        target = None
    return None


def pins(kind: str, session_id, affinity_id, user_id, pinned=None) -> tuple:
    """A pool request's (prefer_id, hint_id, primary_id): its session pin
    (`pinned` when the caller already knows it), its affinity pin when it has
    no session pin, and the caller's primary account. A user's pick not yet
    used (pool_badge.switch) beats `pinned`. Call it in one thread."""
    keep = pinned is not None and chosen(kind, session_id) is None
    prefer_id = pinned if keep else lookup(kind, session_id)
    hint_id = lookup(kind, affinity_id, claim=False) if prefer_id is None and affinity_id else None
    return prefer_id, hint_id, pool_policy.primary_account(user_id, kind)


_noting: set[asyncio.Task] = set()


def _noted(task: asyncio.Task) -> None:
    _noting.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning("Counting a pool invoke failed", exc_info=task.exception())


def note_invoke(note, cred_id) -> None:
    """Run note(cred_id) (the pool_invokes counter) in a thread without
    holding up the upstream request."""
    task = asyncio.get_running_loop().create_task(asyncio.to_thread(note, cred_id))
    _noting.add(task)
    task.add_done_callback(_noted)
