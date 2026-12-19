"""Rebuild usage rollups from usage_events, their source of truth.

Usage: python -m scripts.rebuild_usage_rollups [--apply]

Run from the tree whose schema you mean (/root/fuse is fuse_live, /root/fuse-dev
is fuse_dev). Without --apply it only reports how many rollup rows disagree
with their events. --apply rewrites credentials (Fuse coverage counters included), api_keys,
provider_usage and usage_rollup_hourly in one transaction; stop the service first, since every request
writes the same rows (--apply refuses while another connection uses the
schema: rows a live request writes during the rebuild would be lost).
Credential week counters (week_tokens/week_requests) are left alone: they restart each ISO week. Uses one connection, not a pool.
"""
from __future__ import annotations

import argparse

from app import db
from app.config import settings
from app.mysql_compat import connect

COST = "COALESCE(e.reported_cost_micros, e.estimated_cost_micros)"
CRED_COLS = ("prompt_tokens", "completion_tokens", "output_tokens", "visible_tokens", "reasoning_tokens",
             "cached_tokens", "cache_write_tokens", "total_tokens")
KEY_COLS = CRED_COLS + ("audio_tokens", "image_tokens")
PROVIDER = ("CASE e.source_type " + "".join(f"WHEN '{key}' THEN '{db.usage_provider(key)}' " for key in db.USAGE_LANES)
            + "ELSE COALESCE(NULLIF(e.source_type, ''), s.type, 'unknown') END")
# credentials.fuse_*: what /sources shows as a credential's API-equivalent cost and priced/unpriced events.
FUSE_SUMS = {
    "fuse_api_equiv_micros": "e.estimated_cost_micros",
    "fuse_priced_events": "CASE WHEN e.total_tokens > 0 AND e.pricing_known = 1 THEN 1 ELSE 0 END",
    "fuse_unpriced_events": "CASE WHEN e.total_tokens > 0 AND e.pricing_known = 0 THEN 1 ELSE 0 END",
}


def _sum(expr, col):
    return f"LEAST(COALESCE(SUM({expr}), 0), {db.SQLITE_INT_MAX}) AS {col}"


def _sums(cols):
    return ", ".join([*(_sum(f"e.{col}", col) for col in cols), _sum("e.count_request", "requests"), _sum(COST, "cost_micros")])


def _all(cols, extra=()):
    return (*cols, "requests", "cost_micros", *extra)


def _differs(cols, left, right, extra=()):
    return " OR ".join(f"{left}.{col} <> COALESCE({right}.{col}, 0)" for col in _all(cols, extra))


CRED_AGG = (f"SELECT e.credential_id AS id, {_sums(CRED_COLS)}, "
            + ", ".join(_sum(expr, col) for col, expr in FUSE_SUMS.items())
            + " FROM usage_events e WHERE e.credential_id IS NOT NULL GROUP BY e.credential_id")
KEY_AGG = f"SELECT e.api_key_id AS id, {_sums(KEY_COLS)} FROM usage_events e WHERE e.api_key_id IS NOT NULL GROUP BY e.api_key_id"
PROVIDER_AGG = (f"SELECT e.user_id, {PROVIDER} AS provider, {_sums(KEY_COLS)} "
                f"FROM usage_events e LEFT JOIN sources s ON s.id=e.source_id GROUP BY e.user_id, {PROVIDER}")
HOUR = "CONCAT(LEFT(e.created_at, 13), ':00:00Z')"
TOKENS = "CASE WHEN e.total_tokens > 0 THEN e.total_tokens ELSE e.prompt_tokens + e.output_tokens END"
# A counted request that did not fail and reported no usage is unpriced even
# on a priced model (db._price_measures).
NO_USAGE = (f"(e.count_request = 1 AND e.usage_status = 'unknown' AND e.request_status <> 'failed'"
            f" AND {TOKENS} <= 0)")
PRICED = f"(e.reported_cost_micros IS NOT NULL OR (e.pricing_known = 1 AND NOT {NO_USAGE}))"
# usage_rollup_hourly columns as sums over their events (stats._EVENT_SUMS).
ROLLUP_SUMS = {
    "tokens": TOKENS,
    "requests": "e.count_request",
    "prompt": "e.prompt_tokens",
    "completion": "e.completion_tokens",
    "output": "e.output_tokens",
    "reasoning": "e.reasoning_tokens",
    "cached": "e.cached_tokens",
    "cache_write": "e.cache_write_tokens",
    "ok_requests": "CASE WHEN e.count_request = 1 AND e.request_status = 'success' THEN 1 ELSE 0 END",
    "failed": "CASE WHEN e.count_request = 1 AND e.request_status = 'failed' THEN 1 ELSE 0 END",
    "cancelled": "CASE WHEN e.count_request = 1 AND e.request_status = 'cancelled' THEN 1 ELSE 0 END",
    "cost": "COALESCE(e.reported_cost_micros, e.estimated_cost_micros, 0)",
    "estimated_cost": "e.estimated_cost_micros",
    "priced": f"CASE WHEN e.count_request = 1 AND {PRICED} THEN 1 ELSE 0 END",
    "priced_tokens": f"CASE WHEN {PRICED} THEN {TOKENS} ELSE 0 END",
    "unpriced_events": f"CASE WHEN ({TOKENS} > 0 OR {NO_USAGE}) AND NOT {PRICED} THEN 1 ELSE 0 END",
}
assert tuple(ROLLUP_SUMS) == db.ROLLUP_SUMS
ROLLUP_KEY = ("user_id", "hour", "api_key_id", "source_type", "model")
ROLLUP_COLS = (*ROLLUP_SUMS, "first_at", "last_at")
ROLLUP_AGG = (f"SELECT e.user_id, {HOUR} AS hour, COALESCE(e.api_key_id, 0) AS api_key_id, e.source_type, "
              f"{db.ROLLUP_MODEL_SQL} AS model, "
              + ", ".join(_sum(expr, col) for col, expr in ROLLUP_SUMS.items())
              + ", MIN(e.created_at) AS first_at, MAX(e.created_at) AS last_at FROM usage_events e GROUP BY 1, 2, 3, 4, 5")
ROLLUP_ON = " AND ".join(f"a.{col}=r.{col}" for col in ROLLUP_KEY)

REPORT = {
    "credentials": f"SELECT COUNT(*) FROM credentials c LEFT JOIN ({CRED_AGG}) a ON a.id=c.id WHERE {_differs(CRED_COLS, 'c', 'a', FUSE_SUMS)}",
    "api_keys": f"SELECT COUNT(*) FROM api_keys k LEFT JOIN ({KEY_AGG}) a ON a.id=k.id WHERE {_differs(KEY_COLS, 'k', 'a')}",
    "provider_usage": (f"SELECT COUNT(*) FROM provider_usage p LEFT JOIN ({PROVIDER_AGG}) a "
                       f"ON a.user_id=p.user_id AND a.provider=p.provider WHERE {_differs(KEY_COLS, 'p', 'a')}"),
    "provider_usage missing": (f"SELECT COUNT(*) FROM ({PROVIDER_AGG}) a WHERE NOT EXISTS "
                               "(SELECT 1 FROM provider_usage p WHERE p.user_id=a.user_id AND p.provider=a.provider)"),
    "usage_rollup_hourly": (f"SELECT COUNT(*) FROM usage_rollup_hourly r LEFT JOIN ({ROLLUP_AGG}) a ON {ROLLUP_ON} "
                            "WHERE a.user_id IS NULL OR " + " OR ".join(f"r.{col} <> a.{col}" for col in ROLLUP_COLS)),
    "usage_rollup_hourly missing": (f"SELECT COUNT(*) FROM ({ROLLUP_AGG}) a WHERE NOT EXISTS "
                                    f"(SELECT 1 FROM usage_rollup_hourly r WHERE {ROLLUP_ON})"),
}


def _set(cols, target, extra=()):
    return ", ".join(f"{target}.{col}=COALESCE(a.{col}, 0)" for col in _all(cols, extra))


def apply(conn):
    conn.native(f"UPDATE credentials c LEFT JOIN ({CRED_AGG}) a ON a.id=c.id SET {_set(CRED_COLS, 'c', FUSE_SUMS)}")
    conn.native(f"UPDATE api_keys k LEFT JOIN ({KEY_AGG}) a ON a.id=k.id SET {_set(KEY_COLS, 'k')}")
    conn.native(f"UPDATE provider_usage p LEFT JOIN ({PROVIDER_AGG}) a "
                f"ON a.user_id=p.user_id AND a.provider=p.provider SET {_set(KEY_COLS, 'p')}")
    cols = ", ".join(_all(KEY_COLS))
    conn.native(
        f"INSERT INTO provider_usage (user_id, provider, {cols}, updated_at) "
        f"SELECT a.user_id, a.provider, {', '.join('a.' + col for col in _all(KEY_COLS))}, %s FROM ({PROVIDER_AGG}) a "
        "WHERE NOT EXISTS (SELECT 1 FROM provider_usage p WHERE p.user_id=a.user_id AND p.provider=a.provider)",
        (db.now(),),
    )
    conn.native("DELETE FROM usage_rollup_hourly")
    conn.native(f"INSERT INTO usage_rollup_hourly ({', '.join(ROLLUP_KEY + ROLLUP_COLS)}) "
                f"SELECT {', '.join(ROLLUP_KEY + ROLLUP_COLS)} FROM ({ROLLUP_AGG}) a")


def report(conn) -> dict[str, int]:
    return {name: int(conn.native(sql).fetchone()[0]) for name, sql in REPORT.items()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="rewrite the rollups (stop the service first)")
    args = parser.parse_args()
    conn = connect(settings.database_url, max_connections=1)
    try:
        for name, count in report(conn).items():
            print(f"{name}: {count} row(s) disagree with usage_events")
        conn.commit()
        if not args.apply:
            return
        others = int(conn.native(
            "SELECT COUNT(*) FROM information_schema.processlist WHERE db=DATABASE() AND id<>CONNECTION_ID()"
        ).fetchone()[0])
        if others:
            raise SystemExit(f"--apply refused: {others} other connection(s) use this schema; stop the service first")
        apply(conn)
        conn.commit()
        for name, count in report(conn).items():
            print(f"after: {name}: {count}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
