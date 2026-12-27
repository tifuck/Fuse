import hashlib
import json
import logging
import random
import sqlite3
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

from .config import settings
from .database_errors import is_lock_conflict

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None
SQLITE_INT_MAX = 2**63 - 1


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_week_start() -> str:
    d = datetime.now(timezone.utc).date()
    return d.fromisocalendar(d.isocalendar().year, d.isocalendar().week, 1).isoformat()


def connect():
    global _conn
    if _conn is not None:
        return _conn
    # Serialize creation: two threads racing an empty _conn would each build a
    # full pool (settings.database_pool_size connections against the shared
    # MariaDB max_connections) and leak one forever.
    with _lock:
        if _conn is not None:
            return _conn
        url = (getattr(settings, "database_url", "") or "").strip()
        if not url.startswith("mysql://"):
            raise RuntimeError("Fuse requires MariaDB: configure DATABASE_URL=mysql://…")
        from .mysql_compat import connect as mysql_connect
        conn = mysql_connect(url, max_connections=settings.database_pool_size)
        try:
            from .mysql_compat import SCHEMA_VERSION
            if not conn.execute("SELECT value FROM schema_meta WHERE key=?", (SCHEMA_VERSION,)).fetchone():
                raise RuntimeError("MariaDB schema has not been migrated and verified")
            conn.commit()
        except Exception:
            conn.close()
            raise
        _conn = conn
        return _conn


def close() -> None:
    global _conn
    with _lock:
        conn, _conn = _conn, None
        if conn is not None:
            conn.close()


def _init(conn: sqlite3.Connection) -> None:
    """Create and upgrade the base schema (app/db_schema.py)."""
    from .db_schema import _init as init

    init(conn)


def _ensure_column(conn, table: str, name: str, spec: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if name not in cols:
        spec = spec.replace("AUTOINCREMENT", "AUTO_INCREMENT")
        if (getattr(settings, "database_url", "") or "").startswith("mysql://") and spec.strip().upper().startswith("INTEGER"):
            spec = "BIGINT" + spec.strip()[7:]
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")


def _pget(price, key: str, default=None):
    """Read a pricing field from either an sqlite Row or a plain dict."""
    try:
        return price[key]
    except (KeyError, IndexError, TypeError):
        return default


def _canonical_output(row) -> tuple[int, int]:
    """(output, visible) with fallbacks for rows predating canonical fields."""
    output = int(row["output_tokens"] or 0)
    visible = int(row["visible_tokens"] or 0)
    if output <= 0:
        completion = int(row["completion_tokens"] or 0)
        reasoning = int(row["reasoning_tokens"] or 0)
        output = max(completion, reasoning)
        if visible <= 0:
            visible = max(completion - reasoning, 0)
    visible = min(visible, output)
    return output, visible


def _rollback(conn) -> None:
    """Roll back without masking the caller's exception.

    If the rollback itself fails the session state is unknown; close it so the
    next checkout reconnects instead of continuing an open transaction.
    """
    try:
        conn.rollback()
    except Exception:
        logger.exception("Database rollback failed; discarding the connection")
        try:
            conn.close()
        except Exception:
            pass


# Read memo for one unit of work (a GET request): see read_memo().
_memo: ContextVar[dict | None] = ContextVar("fuse_db_read_memo", default=None)
READ_MEMO_TTL = 5.0


@contextmanager
def read_memo(ttl: float = READ_MEMO_TTL):
    """Let fetchone_memo/fetchall_memo reuse identical reads in this block.

    A page that lists models asks for the same pool switches, user prefs and
    source ids dozens of times, each its own checkout, round trip and commit.
    Any transaction in this context that writes drops the memo (reads see
    their own writes); it closes when the block exits, so tasks the block
    spawned read through again, and it lapses after ttl so a long response
    never keeps serving a row another request has changed.
    """
    store = {"until": time.monotonic() + ttl, "gen": 0, "rows": {}}
    token = _memo.set(store)
    try:
        yield
    finally:
        store["until"] = 0.0
        store["rows"].clear()
        _memo.reset(token)


def _memo_store() -> dict | None:
    store = _memo.get()
    if store is None or time.monotonic() >= store["until"]:
        return None
    return store


def _forget_memo() -> None:
    store = _memo.get()
    if store is not None:
        store["gen"] += 1
        store["rows"].clear()


def _copy_row(row):
    return row.__class__(row) if isinstance(row, dict) else row


_MISS = object()


def _memo_read(kind: str, sql: str, args, read):
    store = _memo_store()
    if store is None:
        return read(sql, args)
    key = (kind, sql, tuple(args))
    hit = store["rows"].get(key, _MISS)
    if hit is not _MISS:
        return hit
    gen = store["gen"]
    value = read(sql, args)
    # A transaction that wrote while this read ran may have changed the row.
    if value is not None and store["gen"] == gen and time.monotonic() < store["until"]:
        store["rows"][key] = value
    return value


def fetchone_memo(sql: str, args=()):
    """fetchone, reused inside read_memo(). For small config rows read many
    times per request; a missing row is not remembered (callers create it)."""
    return _copy_row(_memo_read("one", sql, args, lambda s, a: fetchone(s, a)))


def fetchall_memo(sql: str, args=()):
    """fetchall, reused inside read_memo(); see fetchone_memo."""
    rows = _memo_read("all", sql, args, lambda s, a: list(fetchall(s, a)))
    return [_copy_row(row) for row in rows]


def _reset_wrote(conn) -> None:
    if hasattr(conn, "wrote"):
        conn.wrote = False


def _after_tx(conn) -> None:
    # A connection that cannot tell (legacy SQLite) counts as written.
    if getattr(conn, "wrote", True):
        _forget_memo()


def saturated() -> bool:
    pool = _conn
    return hasattr(pool, "saturated") and pool.saturated()


@contextmanager
def tx(*, health=False):
    conn = connect()
    pooled = hasattr(conn, "checkout")
    if pooled:
        borrowed = conn.checkout(health=True, timeout=3) if health else conn.checkout()
        _reset_wrote(borrowed)
        try:
            yield borrowed
            borrowed.commit()
        except BaseException:
            # BaseException too: a GeneratorExit/KeyboardInterrupt must not
            # return a connection mid-transaction for the next borrower to
            # commit.
            _rollback(borrowed)
            raise
        finally:
            _after_tx(borrowed)
            conn.release(borrowed)
        return
    with _lock:
        _reset_wrote(conn)
        try:
            if hasattr(conn, "ensure_connected"):
                conn.ensure_connected()
            yield conn
            conn.commit()
        except BaseException:
            _rollback(conn)
            raise
        finally:
            _after_tx(conn)


def execute(sql: str, args=()):
    with tx() as conn:
        return conn.execute(sql, args)


def fetchone(sql: str, args=()):
    with tx() as conn:
        return conn.execute(sql, args).fetchone()


def fetchall(sql: str, args=()):
    with tx() as conn:
        return conn.execute(sql, args).fetchall()


def for_update(conn) -> str:
    """Row-lock suffix for a read-modify-write SELECT. MariaDB needs it (a
    plain read is a snapshot); legacy SQLite test connections reject the
    syntax and already hold the writer lock from BEGIN IMMEDIATE."""
    return "" if isinstance(conn, sqlite3.Connection) else " FOR UPDATE"


@contextmanager
def snapshot_reads(conn):
    """Reads in the block are plain snapshots, not row locks, even inside a
    write transaction (MariaDB; legacy SQLite connections have no row locks)."""
    scoped = getattr(conn, "snapshot_reads", None)
    if scoped is None:
        yield
        return
    with scoped():
        yield


def for_share(conn) -> str:
    """Shared-lock suffix: the read waits for, and then blocks, a writer of
    the same rows (or of the gap where an absent row would go)."""
    return "" if isinstance(conn, sqlite3.Connection) else " LOCK IN SHARE MODE"


def md5_of(conn, column: str) -> str:
    """Select expression digesting a column inside MariaDB, so a writer can
    skip rewriting an identical multi-MB value without reading it back.
    Legacy SQLite test connections have no MD5(); NULL never matches there,
    so they always rewrite."""
    return "NULL" if isinstance(conn, sqlite3.Connection) else f"MD5({column})"


_provider_layout: tuple[object, bool] | None = None


def provider_split(conn=None) -> bool:
    """Whether chat_runs keeps the provider transcript as provider_base plus
    provider_tail behind a virtual provider_messages, so a save can write
    only the rows added since the base (scripts/sql/2026-10-20-*). Legacy
    SQLite test schemas keep the one plain column. Inside a transaction pass
    its conn: the first check must not wait for a second connection."""
    global _provider_layout
    pool = connect()
    if _provider_layout is None or _provider_layout[0] is not pool:
        if isinstance(pool, sqlite3.Connection):
            present = False
        else:
            rows = conn.execute("PRAGMA table_info(chat_runs)").fetchall() if conn is not None else fetchall("PRAGMA table_info(chat_runs)")
            present = any(column[1] == "provider_tail" for column in rows)
        _provider_layout = (pool, present)
    return _provider_layout[1]


def provider_column(conn=None) -> str:
    """Column that stores a whole provider transcript on INSERT."""
    return "provider_base" if provider_split(conn) else "provider_messages"


def set_provider_sql(conn=None) -> str:
    """SET fragment storing a whole provider transcript (one parameter)."""
    return "provider_base=?, provider_tail=NULL" if provider_split(conn) else "provider_messages=?"


def last_id(conn) -> int:
    sql = "SELECT last_insert_rowid()" if isinstance(conn, sqlite3.Connection) else "SELECT LAST_INSERT_ID()"
    row = conn.execute(sql).fetchone()
    return int(row[0]) if row and row[0] else 0


# usage_rollup_hourly: what /usage.json sums (stats._EVENT_SUMS) per UTC hour,
# user, API key (0: Fuse itself), provider and model ('' is 'Unknown').
_ROLLUP_KEY = ("user_id", "hour", "api_key_id", "source_type", "model")
ROLLUP_MODEL_SQL = "SUBSTR(COALESCE(NULLIF(e.model, ''), 'Unknown'), 1, 512)"
# Keep the billed lane in the event and hourly key, not the model (the two
# lanes share a price). Bare provider ids also cover pre-lane history.
USAGE_LANES = {f"{provider}:{lane}": lane
               for provider in ("nanogpt", "opencode_go", "routerplus") for lane in ("paid", "subscription")}
# Keep the reported TTL through repricing. The ledger has one write count,
# so it cannot reproduce a mixed-TTL split at a single model rate.
USAGE_LANES.update({"claude:5m": "subscription", "claude:mixed": "subscription"})
_ROLLUP_PRICE = ("cost", "estimated_cost", "priced", "priced_tokens", "unpriced_events")
ROLLUP_SUMS = ("tokens", "requests", "prompt", "completion", "output", "reasoning", "cached", "cache_write",
               "ok_requests", "failed", "cancelled") + _ROLLUP_PRICE


def usage_sources(provider: str) -> tuple[str, ...]:
    return (provider, *(key for key in USAGE_LANES if key.startswith(provider + ":")))


def usage_provider(source_type: str) -> str:
    return source_type.partition(":")[0] if source_type in USAGE_LANES else source_type


def record_usage(
    user_id: int,
    source_id: int | None,
    credential_id: int | None,
    model: str,
    usage: dict,
    at: str | None = None,
    *,
    key_id: int | None = None,
    provider: str = "",
    requested_model: str = "",
    request_status: str = "success",
    count_request: bool = True,
    source_name: str = "",
    receipt: str | None = None,
    replay: bool = False,
) -> None:
    def bounded(value) -> int:
        try:
            parsed = int(value or 0)
        except OverflowError:
            try:
                return SQLITE_INT_MAX if value > 0 else 0
            except (TypeError, ValueError):
                return 0
        except (TypeError, ValueError):
            return 0
        return min(max(parsed, 0), SQLITE_INT_MAX)

    def token(name: str) -> int:
        return bounded(usage.get(name))

    # Some subscription adapters return OpenAI's nested usage directly for
    # non-stream replies. Keep the same token accounting as their stream.
    if "prompt_tokens_details" in usage or "completion_tokens_details" in usage:
        from .proxy import usage_from_obj

        usage = {**usage_from_obj({"usage": usage}), **usage}
    pt = token("prompt_tokens")
    ct = token("completion_tokens")
    rt = token("reasoning_tokens")
    output = token("output_tokens") or max(ct, rt)
    visible = min(token("visible_tokens") if "visible_tokens" in usage else max(output - rt, 0), output)
    cached = min(token("cached_tokens"), pt)
    cache_write = min(token("cache_write_tokens"), max(pt - cached, 0))
    audio = token("audio_tokens")
    image = token("image_tokens")
    total = _event_total(pt, output, token("total_tokens"))
    reported_raw = usage.get("cost_micros")
    reported_cost = bounded(reported_raw) if reported_raw is not None else None
    usage_status = str(usage.get("usage_status") or "unknown")
    if usage_status not in ("complete", "partial", "unknown"):
        usage_status = "unknown"
    request_status = request_status if request_status in ("success", "failed", "cancelled") else "failed"
    request_inc = 1 if count_request else 0
    ts = at or now()
    week = iso_week_start()
    model = model or ""
    provider = (provider or "")[:32]
    # A caller that names the source's type and name saves a read.
    known = bool(source_id and provider and source_name)
    with tx() as conn:
        if receipt and not conn.execute("INSERT OR IGNORE INTO schema_meta(key,value) VALUES(?,?)",
                                        (receipt, ts)).rowcount:
            return
        if replay and not conn.execute("SELECT id FROM users WHERE id=?" + for_share(conn), (user_id,)).fetchone():
            return  # Account deletion also removes this user's usage.
        source = conn.execute("SELECT type, name FROM sources WHERE id=?", (source_id,)).fetchone() if source_id and not known else None
        provider = provider or (source["type"] if source else "unknown")
        source_name = source_name if known else source["name"] if source else provider
        if provider in ("claude", "antigravity") and usage.get("served_model"):
            # Only catalog-confirmed identities from the native translators.
            requested_model = requested_model or model
            model = usage["served_model"]
        if provider == "chatgpt" and credential_id and model.endswith("-fast"):
            from .sources import chatgpt_catalog, pool_policy

            # chatgpt_payload strips the priority service tier on borrowed keys.
            owner = conn.execute("SELECT donated_by FROM credentials WHERE id=?", (credential_id,)).fetchone()
            if owner and pool_policy.borrowed(owner, user_id):
                requested_model = requested_model or model
                model = chatgpt_catalog.base_slug(model)
        # Shared lock: a price save/delete for this model reprices only the
        # events its snapshot can see, so one priced at the old rate must not
        # commit after it starts. Each side now waits for the other.
        price = conn.execute(
            "SELECT * FROM model_prices WHERE provider=? AND model=?" + for_share(conn),
            (provider, model),
        ).fetchone()
        # A model with no price yet keeps the cost its provider reported.
        if reported_cost is not None and price and not _trusts_reported_cost(provider):
            reported_cost = None
        # Only NanoGPT's positive charge implies paid fallback: OpenCode Go
        # also reports a positive list price for covered requests.
        lane = "paid" if provider == "nanogpt" and reported_cost else usage.get("billing_lane")
        if provider == "routerplus":
            lane = "paid"
            if reported_cost == 0 and total > 0:
                from .sources import routerplus

                # A zero charge can also be BYOK or a free model, not Pass.
                value = routerplus.pass_value(conn, credential_id, model, usage, ts)
                if type(value) is int:
                    lane, reported_cost = "subscription", value
        short_write = token("cache_write_5m_tokens") if provider == "claude" else 0
        if short_write:
            # A clipped write count no longer describes the reported split.
            if cache_write != token("cache_write_tokens"):
                lane, price = "mixed", None
            else:
                lane = "5m" if short_write == cache_write else "mixed"
        source_type = f"{provider}:{lane}"
        if source_type not in USAGE_LANES:
            source_type = provider
        estimated_cost = _estimated_cost(
            price, pt, output, visible, rt, cached, cache_write, ts, reported_cost, source_type, short_write,
        ) if price else None
        if estimated_cost is None:
            price = None
            estimated_cost = 0
        effective_cost = reported_cost if reported_cost is not None else estimated_cost
        conn.execute(
            """INSERT INTO usage_events
               (user_id, api_key_id, source_id, source_type, source_name, credential_id,
                 model, requested_model, prompt_tokens, completion_tokens, output_tokens, visible_tokens,
                 reasoning_tokens, cached_tokens, cache_write_tokens, audio_tokens, image_tokens, total_tokens,
                  reported_cost_micros, estimated_cost_micros, pricing_known, usage_status, request_status,
                  count_request, provider_request_id, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                user_id, key_id, source_id, source_type, source_name, credential_id,
                model, requested_model or model, pt, ct, output, visible, rt, cached, cache_write,
                 audio, image, total, reported_cost, estimated_cost, 1 if price else 0,
                 usage_status, request_status, request_inc,
                 str(usage.get("provider_request_id") or "")[:128], ts,
            ),
        )
        hour = ts[:13] + ":00:00Z"
        event = {"total_tokens": total, "prompt_tokens": pt, "output_tokens": output,
                 "reported_cost_micros": reported_cost, "count_request": request_inc, "usage_status": usage_status,
                 "request_status": request_status}
        ok = request_inc and request_status == "success"
        conn.execute(
            f"""INSERT INTO usage_rollup_hourly ({", ".join(_ROLLUP_KEY + ROLLUP_SUMS)}, first_at, last_at)
                VALUES ({",".join("?" * (len(_ROLLUP_KEY) + len(ROLLUP_SUMS) + 2))})
                ON CONFLICT({", ".join(_ROLLUP_KEY)}) DO UPDATE SET
                  {", ".join(f"{col}={col} + MIN(excluded.{col}, 9223372036854775807 - MAX({col}, 0))" for col in ROLLUP_SUMS)},
                  first_at=MIN(first_at, excluded.first_at), last_at=MAX(last_at, excluded.last_at)""",
            (
                user_id, hour, key_id or 0, source_type, (model or "Unknown")[:512],
                total, request_inc, pt, ct, output, rt, cached, cache_write,
                1 if ok else 0, 1 if request_inc and request_status == "failed" else 0,
                1 if request_inc and request_status == "cancelled" else 0,
                *_price_measures(event, estimated_cost, 1 if price else 0), ts, ts,
            ),
        )
        if key_id:
            conn.execute(
                """UPDATE api_keys SET
                     prompt_tokens = prompt_tokens + MIN(?, 9223372036854775807 - MAX(prompt_tokens, 0)),
                     completion_tokens = completion_tokens + MIN(?, 9223372036854775807 - MAX(completion_tokens, 0)),
                     output_tokens = output_tokens + MIN(?, 9223372036854775807 - MAX(output_tokens, 0)),
                     visible_tokens = visible_tokens + MIN(?, 9223372036854775807 - MAX(visible_tokens, 0)),
                     reasoning_tokens = reasoning_tokens + MIN(?, 9223372036854775807 - MAX(reasoning_tokens, 0)),
                     cached_tokens = cached_tokens + MIN(?, 9223372036854775807 - MAX(cached_tokens, 0)),
                     cache_write_tokens = cache_write_tokens + MIN(?, 9223372036854775807 - MAX(cache_write_tokens, 0)),
                     audio_tokens = audio_tokens + MIN(?, 9223372036854775807 - MAX(audio_tokens, 0)),
                     image_tokens = image_tokens + MIN(?, 9223372036854775807 - MAX(image_tokens, 0)),
                     total_tokens = total_tokens + MIN(?, 9223372036854775807 - MAX(total_tokens, 0)),
                     requests = requests + MIN(?, 9223372036854775807 - MAX(requests, 0)),
                     cost_micros = cost_micros + MIN(?, 9223372036854775807 - MAX(cost_micros, 0)),
                     last_model = CASE WHEN COALESCE(usage_updated_at,'') <= ? THEN ? ELSE last_model END,
                     usage_updated_at = MAX(COALESCE(usage_updated_at,''), ?)
                   WHERE id=?""",
                (pt, ct, output, visible, rt, cached, cache_write, audio, image, total,
                 request_inc, effective_cost, ts, model, ts, key_id),
            )
        if provider:
            conn.execute(
                """INSERT INTO provider_usage
                    (user_id, provider, prompt_tokens, completion_tokens, output_tokens, visible_tokens,
                     reasoning_tokens, cached_tokens, cache_write_tokens, audio_tokens, image_tokens, total_tokens, requests,
                     cost_micros, last_model, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(user_id, provider) DO UPDATE SET
                      prompt_tokens = prompt_tokens + MIN(excluded.prompt_tokens, 9223372036854775807 - MAX(prompt_tokens, 0)),
                       completion_tokens = completion_tokens + MIN(excluded.completion_tokens, 9223372036854775807 - MAX(completion_tokens, 0)),
                       output_tokens = output_tokens + MIN(excluded.output_tokens, 9223372036854775807 - MAX(output_tokens, 0)),
                       visible_tokens = visible_tokens + MIN(excluded.visible_tokens, 9223372036854775807 - MAX(visible_tokens, 0)),
                       reasoning_tokens = reasoning_tokens + MIN(excluded.reasoning_tokens, 9223372036854775807 - MAX(reasoning_tokens, 0)),
                       cached_tokens = cached_tokens + MIN(excluded.cached_tokens, 9223372036854775807 - MAX(cached_tokens, 0)),
                       cache_write_tokens = cache_write_tokens + MIN(excluded.cache_write_tokens, 9223372036854775807 - MAX(cache_write_tokens, 0)),
                      audio_tokens = audio_tokens + MIN(excluded.audio_tokens, 9223372036854775807 - MAX(audio_tokens, 0)),
                      image_tokens = image_tokens + MIN(excluded.image_tokens, 9223372036854775807 - MAX(image_tokens, 0)),
                      total_tokens = total_tokens + MIN(excluded.total_tokens, 9223372036854775807 - MAX(total_tokens, 0)),
                       requests = requests + MIN(excluded.requests, 9223372036854775807 - MAX(requests, 0)),
                      cost_micros = cost_micros + MIN(excluded.cost_micros, 9223372036854775807 - MAX(cost_micros, 0)),
                     last_model = CASE WHEN updated_at <= excluded.updated_at THEN excluded.last_model ELSE last_model END,
                     updated_at = MAX(updated_at, excluded.updated_at)""",
                (user_id, provider, pt, ct, output, visible, rt, cached, cache_write, audio,
                 image, total, request_inc, effective_cost, model, ts),
            )
        if credential_id:
            # One conditional UPDATE instead of a read-then-write: two requests
            # finishing on the same credential concurrently would otherwise lose
            # one increment (SQLite's writer lock had masked the race).
            current = not replay or ts[:10] >= week
            weekly_tokens, weekly_requests = (total, request_inc) if current else (0, 0)
            # week_start is assigned last: MariaDB evaluates SET left to right,
            # so the CASEs must still see the previous week.
            conn.execute(
                """UPDATE credentials SET
                     week_tokens=CASE WHEN week_start=? THEN week_tokens + MIN(?, 9223372036854775807 - MAX(week_tokens, 0)) ELSE ? END,
                     week_requests=CASE WHEN week_start=? THEN week_requests + MIN(?, 9223372036854775807 - MAX(week_requests, 0)) ELSE ? END,
                     week_start=?,
                     prompt_tokens = prompt_tokens + MIN(?, 9223372036854775807 - MAX(prompt_tokens, 0)),
                     completion_tokens = completion_tokens + MIN(?, 9223372036854775807 - MAX(completion_tokens, 0)),
                     output_tokens = output_tokens + MIN(?, 9223372036854775807 - MAX(output_tokens, 0)),
                     visible_tokens = visible_tokens + MIN(?, 9223372036854775807 - MAX(visible_tokens, 0)),
                     reasoning_tokens = reasoning_tokens + MIN(?, 9223372036854775807 - MAX(reasoning_tokens, 0)),
                     cached_tokens = cached_tokens + MIN(?, 9223372036854775807 - MAX(cached_tokens, 0)),
                     cache_write_tokens = cache_write_tokens + MIN(?, 9223372036854775807 - MAX(cache_write_tokens, 0)),
                     total_tokens = total_tokens + MIN(?, 9223372036854775807 - MAX(total_tokens, 0)),
                     requests = requests + MIN(?, 9223372036854775807 - MAX(requests, 0)),
                     cost_micros = cost_micros + MIN(?, 9223372036854775807 - MAX(cost_micros, 0)),
                     fuse_api_equiv_micros = fuse_api_equiv_micros + MIN(?, 9223372036854775807 - MAX(fuse_api_equiv_micros, 0)),
                     fuse_priced_events = fuse_priced_events + ?,
                     fuse_unpriced_events = fuse_unpriced_events + ?
                   WHERE id=?""",
                (
                    week, weekly_tokens, weekly_tokens, week, weekly_requests, weekly_requests, week,
                    pt, ct, output, visible, rt, cached, cache_write, total, request_inc,
                    effective_cost, estimated_cost, 1 if total > 0 and price else 0,
                    1 if total > 0 and not price else 0, credential_id,
                ),
            )


def _trusts_reported_cost(provider: str) -> bool:
    from .providers import registry

    spec = registry.get(provider)
    return spec is None or spec.reported_cost


def _event_total(prompt: int, output: int, total: int) -> int:
    # A provider total that leaves out reasoning (or anything else already in
    # prompt/output) would make totals disagree with the token breakdown.
    return min(max(total, prompt + output), SQLITE_INT_MAX)


def _estimated_cost(
    price, prompt: int, output: int, visible: int, reasoning: int, cached: int, cache_write: int,
    at: str = "", reported: int | None = None, source_type: str = "", short_write: int = 0,
) -> int | None:
    origin = _pget(price, "origin")
    if reported is not None and origin != "manual" and usage_provider(source_type) in ("openrouter", "routerplus"):
        return int(reported)
    # Match plan_usage.cycles.PLAN_COST: a balance charge is not list_cost.
    if source_type in ("opencode_go", "opencode_go:subscription") and origin == "auto" and (reported or 0) > 0:
        return int(reported)
    cached = min(max(cached, 0), max(prompt, 0))
    cache_write = min(max(cache_write, 0), max(prompt - cached, 0))
    normal_input = max(prompt - cached - cache_write, 0)
    tiers = []
    raw_tiers = _pget(price, "tiers_json")
    if raw_tiers:
        try:
            tiers = json.loads(raw_tiers)
        except (TypeError, json.JSONDecodeError):
            tiers = []
    tier = None
    for candidate in tiers if isinstance(tiers, list) else []:
        if isinstance(candidate, dict) and int(candidate.get("min_prompt_tokens") or 0) <= prompt:
            if tier is None or int(candidate.get("min_prompt_tokens") or 0) > int(tier.get("min_prompt_tokens") or 0):
                tier = candidate
    threshold = _pget(price, "long_context_threshold")
    long_context = tier is None and bool(threshold and prompt >= int(threshold))
    input_rate = int(
        _pget(price, "long_input_micros_per_million")
        if long_context and _pget(price, "long_input_micros_per_million") is not None
        else _pget(price, "input_micros_per_million") or 0
    )
    output_rate = int(
        _pget(price, "long_output_micros_per_million")
        if long_context and _pget(price, "long_output_micros_per_million") is not None
        else _pget(price, "output_micros_per_million") or 0
    )
    cache_known = bool(_pget(price, "cached_input_known"))
    cached_rate = int(_pget(price, "cached_input_micros_per_million") or 0) if cache_known else input_rate
    # Like a tier: no long-context cached rate keeps the published base rate.
    if long_context and _pget(price, "long_cached_input_known"):
        cached_rate = int(_pget(price, "long_cached_input_micros_per_million") or 0)
    write_known = bool(_pget(price, "cache_write_known"))
    write_rate = int(_pget(price, "cache_write_micros_per_million") or 0) if write_known else input_rate
    if tier is not None:
        input_rate = int(tier.get("input_rate") if tier.get("input_rate") is not None else input_rate)
        output_rate = int(tier.get("output_rate") if tier.get("output_rate") is not None else output_rate)
        # A rate the tier leaves out keeps the published base rate. A base
        # rate that was never published means "bills as input", which in the
        # tier is the tier's input rate.
        if tier.get("cached_rate") is not None:
            cached_rate = int(tier["cached_rate"])
        elif not cache_known:
            cached_rate = input_rate
        if tier.get("cache_write_rate") is not None:
            write_known = True
            write_rate = int(tier["cache_write_rate"])
        elif not write_known:
            write_rate = input_rate
    if source_type == "claude:mixed":
        if not 0 < short_write < cache_write or (origin != "manual" and not write_known):
            return None
    elif source_type == "claude:5m":
        short_write = cache_write
    # Both lifetimes use the full prompt's tier. Round only the combined event.
    write_cost = cache_write * write_rate
    if short_write and origin != "manual":
        write_cost = (cache_write - short_write) * write_rate + short_write * input_rate * 5 // 4
    reasoning_known = bool(_pget(price, "reasoning_known"))
    reasoning_rate = int(_pget(price, "reasoning_micros_per_million") or 0)
    if tier and tier.get("reasoning_rate") is not None:
        reasoning_known = True
        reasoning_rate = int(tier["reasoning_rate"])
    output = max(int(output or 0), 0)
    # Reasoning is part of output, never extra: overlap with the visible count
    # bills once, at the reasoning rate.
    reasoning = min(max(int(reasoning or 0), 0), output)
    numerator = (
        normal_input * input_rate
        + cached * cached_rate
        + write_cost
        + (output * output_rate if not reasoning_known else (output - reasoning) * output_rate + reasoning * reasoning_rate)
    )
    if origin == "auto" and usage_provider(source_type) == "opencode_go":
        from .pricing import go_multiplier

        numerator *= go_multiplier(price["model"], at)
    # RouterPlus rounds settlement down to whole microdollars.
    rounding = 0 if origin == "routerplus" else 500_000
    return min(SQLITE_INT_MAX, max(0, (numerator + rounding) // 1_000_000))


def price_tiers_json(tiers: list[dict] | None) -> str:
    """Use the same serialized rates for a price save and a sync comparison."""
    rows = []
    for t in tiers or []:
        if not isinstance(t, dict) or int(t.get("min_prompt_tokens") or 0) <= 0:
            continue
        row = {
            "min_prompt_tokens": int(t["min_prompt_tokens"]),
            "input_rate": t.get("input_rate"),
            "cached_rate": t.get("cached_rate"),
            "cache_write_rate": t.get("cache_write_rate"),
            "output_rate": t.get("output_rate"),
        }
        if t.get("reasoning_rate") is not None:
            row["reasoning_rate"] = t["reasoning_rate"]
        rows.append(row)
    return json.dumps(rows)


def save_model_price(
    provider: str,
    model: str,
    input_rate: int,
    cached_rate: int | None,
    output_rate: int,
    reasoning_rate: int | None,
    *,
    cache_write_rate: int | None = None,
    tiers: list[dict] | None = None,
    long_context_threshold: int | None = None,
    long_input_rate: int | None = None,
    long_cached_rate: int | None = None,
    long_output_rate: int | None = None,
    origin: str = "manual",
    openrouter_id: str | None = None,
    keep_long_context: bool = False,
) -> None:
    """Upsert a price row and reprice matching estimated history.

    Manual rows win: a sync never overwrites a row whose current origin is
    'manual'. The dashboard documents that contract.

    keep_long_context leaves an existing row's tiers and long_* columns as
    stored (the pricing page edits base rates only); the passed values then
    apply only when the row is new.
    """
    ts = now()
    current = "model_prices" if keep_long_context else "excluded"
    tiers_json = price_tiers_json(tiers)
    # The upsert commits on its own, before the walk: it waited for every
    # record_usage holding a shared lock on the row, so each event priced at
    # the old rate has committed and every window's later snapshot sees it.
    # One recorded at the new price meanwhile reprices to itself (no delta).
    with _price_lock(provider, model):
        with tx() as write_conn:
            _mark_reprice(write_conn, provider, model)
            write_conn.execute(
                f"""INSERT INTO model_prices
                   (provider, model, input_micros_per_million, cached_input_micros_per_million,
                    cache_write_micros_per_million, output_micros_per_million, reasoning_micros_per_million,
                    cached_input_known, cache_write_known, reasoning_known, long_context_threshold,
                    long_input_micros_per_million, long_cached_input_micros_per_million,
                    long_output_micros_per_million, long_cached_input_known, tiers_json,
                    origin, openrouter_id, synced_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(provider, model) DO UPDATE SET
                      input_micros_per_million=excluded.input_micros_per_million,
                      cached_input_micros_per_million=excluded.cached_input_micros_per_million,
                      cache_write_micros_per_million=excluded.cache_write_micros_per_million,
                      output_micros_per_million=excluded.output_micros_per_million,
                      reasoning_micros_per_million=excluded.reasoning_micros_per_million,
                      cached_input_known=excluded.cached_input_known,
                      cache_write_known=excluded.cache_write_known,
                      reasoning_known=excluded.reasoning_known,
                      long_context_threshold={current}.long_context_threshold,
                      long_input_micros_per_million={current}.long_input_micros_per_million,
                      long_cached_input_micros_per_million={current}.long_cached_input_micros_per_million,
                      long_output_micros_per_million={current}.long_output_micros_per_million,
                      long_cached_input_known={current}.long_cached_input_known,
                      tiers_json={current}.tiers_json,
                      origin=excluded.origin,
                      openrouter_id=excluded.openrouter_id,
                      synced_at=excluded.synced_at,
                      updated_at=excluded.updated_at
                   WHERE model_prices.origin != 'manual' OR excluded.origin = 'manual'""",
                (
                    provider, model, input_rate, cached_rate or 0, cache_write_rate or 0,
                    output_rate, reasoning_rate or 0,
                    1 if cached_rate is not None else 0, 1 if cache_write_rate is not None else 0,
                    1 if reasoning_rate is not None else 0,
                    long_context_threshold, long_input_rate, long_cached_rate, long_output_rate,
                    1 if long_cached_rate is not None else 0, tiers_json,
                    origin[:32], openrouter_id, ts if origin in ("openrouter", "routerplus") else None, ts,
                ),
            )
            persisted_price = write_conn.execute(
                "SELECT * FROM model_prices WHERE provider=? AND model=?",
                (provider, model),
            ).fetchone()
        if persisted_price is None:
            return
        _reprice_history(provider, model, persisted_price)


# Seconds a price save or delete waits for another one of the same model, in
# GET_LOCK calls of at most PRICE_LOCK_SLICE: one longer than the connection's
# read timeout (120 s) drops the connection instead of returning 0.
PRICE_LOCK_WAIT = 600
PRICE_LOCK_SLICE = 60


@contextmanager
def _price_lock(provider: str, model: str):
    """Serialize saves and deletes of one model's price, so two reprice walks
    never interleave: a named lock held for the whole walk by a connection of
    its own, outside tx(), so the walk's transactions never nest inside it
    (with a pool of one they would wait on themselves). Closing it releases
    the lock."""
    from .mysql_compat import connect as mysql_connect

    name = "MD5(CONCAT_WS(CHAR(0), 'fuse_price', DATABASE(), %s, %s))"
    conn = mysql_connect(settings.database_url.strip())
    try:
        for left in range(PRICE_LOCK_WAIT, 0, -PRICE_LOCK_SLICE):
            wait = min(left, PRICE_LOCK_SLICE)
            got = conn.native(f"SELECT GET_LOCK({name}, %s)", (provider, model, wait)).fetchone()[0] == 1
            conn.commit()
            if got:
                break
        else:
            raise TimeoutError(f"another price change of {provider}/{model} is still repricing")
        yield
    finally:
        conn.close()


# Events repriced per id window, one transaction each: a popular model's whole
# history never sits in memory, or under row locks, at once. Windows on id in
# usage_events_provider_model keep each query a bounded range scan of this
# model's events, so its locks never block other models' inserts; ORDER BY id
# LIMIT re-sorts the model's remaining rows on every page.
REPRICE_WINDOW = 5000
# Events per estimate UPDATE. Fixed size (the last chunk repeats its final
# row), so the statement text is the same every time and is translated once.
REPRICE_CHUNK = 250
_REPRICE_COLUMNS = """id, user_id, api_key_id, credential_id, source_type, reported_cost_micros, estimated_cost_micros,
                      pricing_known, count_request, usage_status, request_status, prompt_tokens, completion_tokens, output_tokens,
                      visible_tokens, reasoning_tokens, cached_tokens, cache_write_tokens, total_tokens,
                      created_at"""


# Tries per window: a deadlock victim or lock wait timeout rolled the window
# back, and the new price has already committed.
REPRICE_ATTEMPTS = 4
# schema_meta key prefix of a walk not finished yet: written with the price
# change, removed after its last window, resumed at boot (resume_reprices).
_REPRICE_PENDING = "reprice_pending:"


def _reprice_marker(provider: str, model: str) -> str:
    return _REPRICE_PENDING + hashlib.md5(f"{provider}\0{model}".encode()).hexdigest()


def _mark_reprice(conn, provider: str, model: str) -> None:
    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (_reprice_marker(provider, model), json.dumps([provider, model])),
    )


def reprice_model(provider: str, model: str) -> None:
    """Walk one model's history at its current price, as a price save does
    (a backfill of history recorded while it went uncosted)."""
    with _price_lock(provider, model):
        with tx() as conn:
            _mark_reprice(conn, provider, model)
        price = fetchone("SELECT * FROM model_prices WHERE provider=? AND model=?", (provider, model))
        _reprice_history(provider, model, price)


def resume_reprices() -> None:
    """Finish reprice walks a restart cut short: each walks again at the
    model's current price (None once deleted). Windows already done are
    skipped row by row, so the rerun moves only what the walk had not. A walk
    that fails again keeps its marker for the next boot and never stops this one."""
    for row in fetchall("SELECT value FROM schema_meta WHERE key LIKE ?", (_REPRICE_PENDING + "%",)):
        provider, model = json.loads(row["value"])
        logger.warning("Resuming the reprice of %s/%s that a restart cut short", provider, model)
        try:
            with _price_lock(provider, model):
                price = fetchone("SELECT * FROM model_prices WHERE provider=? AND model=?", (provider, model))
                _reprice_history(provider, model, price)
        except Exception:
            logger.exception("Reprice of %s/%s did not finish; it resumes at the next start", provider, model)


def _reprice_history(provider: str, model: str, price) -> None:
    for source_type in usage_sources(provider):
        # Only the combined write count survives insertion. Mixed events keep
        # their rate-at-event estimate, or stay unknown if no price existed.
        if source_type != "claude:mixed":
            _walk_history(source_type, model, lambda conn, rows: _reprice_batch(conn, provider, model, rows, price))
    with tx() as conn:
        conn.execute("DELETE FROM schema_meta WHERE key=?", (_reprice_marker(provider, model),))
        invalidate_plan_estimates(conn)


def invalidate_plan_estimates(conn) -> None:
    """Trigger a rebuild over all retained readings after usage history changes.
    A new stamp survives a concurrent build that acknowledges the old one."""
    conn.execute("""INSERT INTO schema_meta(key, value) VALUES ('reprice_completed', ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (str(time.time_ns()),))


def drop_reported_costs(provider: str, model: str) -> None:
    """Cost one model's history at its estimate instead of the cost its
    provider reported (the Grok pool reports a discounted figure, not the API
    price). Rollups move by exactly what the events moved."""
    with _price_lock(provider, model):
        _walk_history(provider, model, lambda conn, rows: _unreport_batch(conn, provider, model, rows))


def _walk_history(provider: str, model: str, apply) -> None:
    """apply(conn, rows) for one model's events, one id window per transaction."""
    # One usage_events_provider_model entry per end: MIN()/MAX() cannot stop
    # early on its prefix columns and scans the whole table instead.
    span = fetchone(
        """SELECT (SELECT id FROM usage_events WHERE source_type=? AND model=? ORDER BY id LIMIT 1) AS lo,
                  (SELECT id FROM usage_events WHERE source_type=? AND model=? ORDER BY id DESC LIMIT 1) AS hi""",
        (provider, model, provider, model),
    )
    lo, hi = (int(span["lo"]) - 1, int(span["hi"])) if span and span["lo"] is not None else (0, 0)
    while lo < hi:
        for attempt in range(REPRICE_ATTEMPTS):
            try:
                # A locking read: an account delete removing these events
                # waits for the window, or the window for it, never both
                # moving the rollups by the same events.
                with tx() as conn:
                    rows = conn.execute(
                        f"""SELECT {_REPRICE_COLUMNS} FROM usage_events
                            WHERE source_type=? AND model=? AND id>? AND id<=?""" + for_update(conn),
                        (provider, model, lo, lo + REPRICE_WINDOW),
                    ).fetchall()
                    if rows:
                        apply(conn, rows)
                break
            except Exception as exc:
                if not is_lock_conflict(exc) or attempt == REPRICE_ATTEMPTS - 1:
                    raise
                logger.warning("Reprice of %s/%s hit lock contention; retrying the window", provider, model)
                time.sleep(random.uniform(0.02, 0.1) * (attempt + 1))
        lo += REPRICE_WINDOW


def _unreport_batch(conn, provider, model, rows) -> None:
    """Drop each event's reported cost, leaving its estimate as its cost."""
    dropped = [row for row in rows if row["reported_cost_micros"] is not None]
    key_deltas: dict[int, int] = {}
    user_deltas: dict[int, int] = {}
    cred_deltas: dict[int, list] = {}
    rollup_deltas: dict[tuple, list] = {}
    for row in dropped:
        estimate, known = int(row["estimated_cost_micros"] or 0), int(row["pricing_known"] or 0)
        old = _price_measures(row, estimate, known)
        new = _price_measures({**dict(row), "reported_cost_micros": None}, estimate, known)
        delta = new[0] - old[0]
        user_deltas[row["user_id"]] = user_deltas.get(row["user_id"], 0) + delta
        if row["api_key_id"]:
            key_deltas[row["api_key_id"]] = key_deltas.get(row["api_key_id"], 0) + delta
        if row["credential_id"]:
            cred_deltas.setdefault(row["credential_id"], [0, 0, 0, 0])[0] += delta
        moved = rollup_deltas.setdefault(_rollup_key(row, model), [0] * len(new) + [row["created_at"]])
        for n, (after, before) in enumerate(zip(new, old)):
            moved[n] += after - before
    conn.executemany("UPDATE usage_events SET reported_cost_micros=NULL WHERE id=?", [(row["id"],) for row in dropped])
    _apply_cost_deltas(conn, provider, key_deltas, user_deltas, cred_deltas, rollup_deltas)


def _price_measures(row, estimate: int, known: int) -> tuple[int, int, int, int, int]:
    """What one event adds to usage_rollup_hourly's cost, estimated_cost,
    priced, priced_tokens and unpriced_events (stats._EVENT_SUMS)."""
    total, prompt, output = int(row["total_tokens"] or 0), int(row["prompt_tokens"] or 0), int(row["output_tokens"] or 0)
    reported = row["reported_cost_micros"]
    tokens = total if total > 0 else prompt + output
    counted = int(row["count_request"] or 0) == 1
    # A counted request that reported no usage (a stream without a usage
    # frame) cost something unknown, not a known $0 at the model's price.
    # A failed one (a 429) generated nothing and stays a known $0.
    no_usage = counted and tokens <= 0 and row["usage_status"] == "unknown" and row["request_status"] != "failed"
    priced = reported is not None or (bool(known) and not no_usage)
    return (
        int(reported) if reported is not None else estimate,
        estimate,
        1 if priced and counted else 0,
        tokens if priced else 0,
        1 if (tokens > 0 or no_usage) and not priced else 0,
    )


def _reprice_batch(conn, provider, model, rows, price) -> None:
    """Price each event at price (None: unpriced) and move every rollup by
    exactly what its events moved."""
    known = 1 if price else 0
    unreport = known and not _trusts_reported_cost(provider)
    updates = []
    key_deltas: dict[int, int] = {}
    user_deltas: dict[int, int] = {}
    # Per credential: cost_micros, fuse_api_equiv_micros, fuse_priced_events, fuse_unpriced_events.
    cred_deltas: dict[int, list] = {}
    rollup_deltas: dict[tuple, list] = {}
    for row in rows:
        estimate = 0
        if price:
            output, visible = _canonical_output(row)
            estimate = _estimated_cost(
                price,
                int(row["prompt_tokens"] or 0),
                output,
                visible,
                int(row["reasoning_tokens"] or 0),
                int(row["cached_tokens"] or 0),
                int(row["cache_write_tokens"] or 0),
                row["created_at"],
                row["reported_cost_micros"],
                row["source_type"],
            )
        old_estimate, old_known = int(row["estimated_cost_micros"] or 0), int(row["pricing_known"] or 0)
        drop = unreport and row["reported_cost_micros"] is not None
        if estimate == old_estimate and old_known == known and not drop:
            continue
        updates.append((estimate, row["id"]))
        old = _price_measures(row, old_estimate, old_known)
        new = _price_measures({**row, "reported_cost_micros": None} if drop else row, estimate, known)
        delta = new[0] - old[0]
        user_deltas[row["user_id"]] = user_deltas.get(row["user_id"], 0) + delta
        if row["api_key_id"]:
            key_deltas[row["api_key_id"]] = key_deltas.get(row["api_key_id"], 0) + delta
        if row["credential_id"]:
            counted = known - old_known if int(row["total_tokens"] or 0) > 0 else 0
            moved_cred = cred_deltas.setdefault(row["credential_id"], [0, 0, 0, 0])
            for n, change in enumerate((delta, estimate - old_estimate, counted, -counted)):
                moved_cred[n] += change
        moved = rollup_deltas.setdefault(_rollup_key(row, model), [0] * len(new) + [row["created_at"]])
        for n, (after, before) in enumerate(zip(new, old)):
            moved[n] += after - before
    for start in range(0, len(updates), REPRICE_CHUNK):
        chunk = updates[start:start + REPRICE_CHUNK]
        chunk += [chunk[-1]] * (REPRICE_CHUNK - len(chunk))
        conn.execute(
            "UPDATE usage_events SET estimated_cost_micros=CASE id" + " WHEN ? THEN ?" * REPRICE_CHUNK
            + f" END, pricing_known={known}" + (", reported_cost_micros=NULL" if unreport else "")
            + f" WHERE id IN ({','.join('?' * REPRICE_CHUNK)})",
            (*(value for estimate, event_id in chunk for value in (event_id, estimate)),
             *(event_id for _, event_id in chunk)),
        )
    _apply_cost_deltas(conn, provider, key_deltas, user_deltas, cred_deltas, rollup_deltas)


def _rollup_key(row, model: str) -> tuple:
    return (row["user_id"], str(row["created_at"])[:13] + ":00:00Z", int(row["api_key_id"] or 0), row["source_type"],
            (model or "Unknown")[:512])


def _add_delta(col: str, delta: str = "?") -> str:
    # Promote before adding: BIGINT + BIGINT can overflow before MIN runs.
    # Match record_usage's ceiling, but never floor a negative delta at zero.
    return f"{col}=MAX({-SQLITE_INT_MAX - 1}, MIN({SQLITE_INT_MAX}, CAST({col} AS DECIMAL(32,0)) + {delta}))"


def _apply_cost_deltas(conn, provider, key_deltas, user_deltas, cred_deltas, rollup_deltas) -> None:
    """Move every cost rollup by what its events moved. Both the window's
    delta and the updated sum must fit: the hourly upsert first inserts its
    values into BIGINT columns before resolving the conflict."""
    def bounded(delta):
        return min(SQLITE_INT_MAX, max(-SQLITE_INT_MAX, delta))

    conn.executemany(
        f"UPDATE api_keys SET {_add_delta('cost_micros')} WHERE id=?",
        [(bounded(delta), key_id) for key_id, delta in key_deltas.items() if delta],
    )
    conn.executemany(
        f"UPDATE provider_usage SET {_add_delta('cost_micros')} WHERE user_id=? AND provider=?",
        [(bounded(delta), user_id, provider) for user_id, delta in user_deltas.items() if delta],
    )
    conn.executemany(
        f"""UPDATE credentials SET {_add_delta('cost_micros')}, {_add_delta('fuse_api_equiv_micros')},
             fuse_priced_events=fuse_priced_events+?, fuse_unpriced_events=fuse_unpriced_events+? WHERE id=?""",
        [(*map(bounded, moved), cred_id) for cred_id, moved in cred_deltas.items() if any(moved)],
    )
    conn.executemany(
        f"""INSERT INTO usage_rollup_hourly ({", ".join(_ROLLUP_KEY + _ROLLUP_PRICE)}, first_at, last_at)
            VALUES ({",".join("?" * (len(_ROLLUP_KEY) + len(_ROLLUP_PRICE) + 2))})
            ON CONFLICT({", ".join(_ROLLUP_KEY)}) DO UPDATE SET
              {", ".join(_add_delta(col, f"excluded.{col}") for col in _ROLLUP_PRICE)}""",
        [(*key, *map(bounded, moved[:-1]), moved[-1], moved[-1]) for key, moved in rollup_deltas.items() if any(moved[:-1])],
    )


def delete_model_price(provider: str, model: str) -> None:
    # Committed before the walk, like save_model_price's upsert.
    with _price_lock(provider, model):
        with tx() as conn:
            _mark_reprice(conn, provider, model)
            conn.execute("DELETE FROM model_prices WHERE provider=? AND model=?", (provider, model))
        _reprice_history(provider, model, None)


def provider_usage_for(user_id: int):
    return fetchall(
        "SELECT * FROM provider_usage WHERE user_id=? ORDER BY total_tokens DESC, provider",
        (user_id,),
    )
