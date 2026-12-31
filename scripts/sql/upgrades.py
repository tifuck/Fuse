"""The schema changes a database cannot get by adding what schema.sql names:
data fixes, generated columns, type changes (STEPS), and drops of what no code
uses any more (CLEANUPS). scripts/upgrade_db.py runs them; this file replaces
the dated scripts/sql/*.sql migrations.

A step:
  needed(ctx)  decided ONCE per database, against the schema as it was before
               the run changed anything; stored in schema_meta before any change.
               It must be False on a fresh schema.sql database, and test the
               schema (a column or key that came with the change), never data:
               a database that got the change from an old .sql file is then
               left alone, and a crash after phase A added a column still runs
               the step that fills it.
  run(ctx)     after phase A (missing tables and plain columns exist) and B
               (plain indexes exist). Rerunnable: a crash after any statement
               and a rerun must end the same. It must leave the schema a
               rollback can run on: never drop, rename or narrow what the
               previous release reads or writes.
Steps run in list order; append new ones at the end.

A cleanup drops what no code uses. since is the GENERATION from which the code
no longer uses it; it runs only once the release a rollback would restart is
recorded healthy at that generation or later (upgrade_db.eligible_cleanups).
needed(ctx) says whether the object is still there.

Bump GENERATION whenever a release stops using a table, column or index, and
give its cleanup that generation as since.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

GENERATION = 1


@dataclass(frozen=True)
class Step:
    id: str
    needed: Callable
    run: Callable


@dataclass(frozen=True)
class Cleanup:
    id: str
    since: int
    needed: Callable
    run: Callable


_UTF8 = "CHARACTER SET utf8mb4 COLLATE utf8mb4_nopad_bin"
_ASCII = "CHARACTER SET ascii COLLATE ascii_bin"


# 2026-10-20 provider-tail: a run's provider transcript is provider_base +
# provider_tail behind a virtual provider_messages. Both statements are
# INSTANT. Code from before 2026-10-20 writes provider_messages, which is
# generated afterwards: a database upgraded across this step cannot run that
# code again (restore a backup instead).
def _provider_tail_needed(ctx):
    return ctx.has_table("chat_runs") and not (ctx.has_column("chat_runs", "provider_base")
                                               and ctx.has_column("chat_runs", "provider_tail"))


def _provider_tail(ctx):
    if not ctx.has_column("chat_runs", "provider_base"):
        ctx.ddl("chat_runs", f"ALTER TABLE chat_runs CHANGE COLUMN provider_messages provider_base LONGTEXT {_UTF8} "
                             f"DEFAULT NULL INVISIBLE, ADD COLUMN IF NOT EXISTS provider_tail LONGTEXT {_UTF8} "
                             "DEFAULT NULL INVISIBLE, ALGORITHM=INSTANT")
    if not ctx.has_column("chat_runs", "provider_tail"):
        ctx.ddl("chat_runs", f"ALTER TABLE chat_runs ADD COLUMN provider_tail LONGTEXT {_UTF8} DEFAULT NULL INVISIBLE, "
                             "ALGORITHM=INSTANT")
    if not ctx.has_column("chat_runs", "provider_messages"):
        ctx.ddl("chat_runs", f"ALTER TABLE chat_runs ADD COLUMN provider_messages LONGTEXT {_UTF8} GENERATED ALWAYS AS ("
                             "CASE WHEN provider_tail IS NULL THEN provider_base "
                             "WHEN provider_base IS NULL OR provider_base = '[]' THEN provider_tail "
                             "WHEN provider_tail = '[]' THEN provider_base "
                             "ELSE CONCAT(LEFT(provider_base, CHAR_LENGTH(provider_base) - 1), ',', "
                             "SUBSTRING(provider_tail, 2)) END) VIRTUAL, ALGORITHM=INSTANT")


# 2026-10-26 grant-scope-unique: host-wide grants (thread_id NULL) were never
# deduplicated by the old UNIQUE key. Keep the oldest of each, then key on a
# stored COALESCE(thread_id, 0). The old key is dropped by a cleanup.
def _grant_scope_needed(ctx):
    return ctx.has_table("chat_permission_grants") and not ctx.has_key("chat_permission_grants", "chat_perm_grants_scope")


def _grant_scope(ctx):
    ctx.dml("DELETE g FROM chat_permission_grants g JOIN chat_permission_grants k "
            "ON k.thread_id <=> g.thread_id AND k.host_id = g.host_id AND k.kind = g.kind "
            "AND k.value = g.value AND k.id < g.id")
    if not ctx.has_column("chat_permission_grants", "thread_key"):
        ctx.ddl("chat_permission_grants", "ALTER TABLE chat_permission_grants ADD COLUMN thread_key bigint(20) "
                                          "GENERATED ALWAYS AS (COALESCE(thread_id, 0)) STORED")
    # Phase D adds chat_perm_grants_scope (USING HASH) from schema.sql.


# 2026-10-30 artifacts: public artifacts got a share token equal to their public id.
def _share_tokens_needed(ctx):
    return ctx.has_table("artifacts") and not ctx.has_column("artifacts", "share_token")


def _share_tokens(ctx):
    ctx.dml("UPDATE artifacts SET share_token = public_id WHERE visibility = 'public' AND share_token IS NULL")


# 2026-11-18 artifact-expiry: existing artifacts count as viewed when the expiry arrived.
def _viewed_at_needed(ctx):
    return ctx.has_table("artifacts") and not ctx.has_column("artifacts", "viewed_at")


def _viewed_at(ctx):
    ctx.dml("UPDATE artifacts SET viewed_at = DATE_FORMAT(UTC_TIMESTAMP(), '%Y-%m-%dT%H:%i:%sZ') WHERE viewed_at = ''")


# 2026-11-20 run-sweeps: stored digests and the wake predicate on chat_runs.
# Stored generated columns rebuild the table: on a chat_runs over 64 MB this
# is refused unless FUSE_ALLOW_BLOCKING_DDL=1 (upgrade_db.Database.ddl).
_RUN_SWEEPS = (
    ("message_digest", f"CHAR(32) {_ASCII} GENERATED ALWAYS AS (md5(message)) STORED INVISIBLE"),
    ("provider_base_digest", f"CHAR(32) {_ASCII} GENERATED ALWAYS AS (md5(provider_base)) STORED INVISIBLE"),
    ("provider_base_chars", "BIGINT GENERATED ALWAYS AS (char_length(provider_base)) STORED INVISIBLE"),
    ("provider_tail_digest", f"CHAR(32) {_ASCII} GENERATED ALWAYS AS (md5(provider_tail)) STORED INVISIBLE"),
    ("wake_pending", "TINYINT GENERATED ALWAYS AS ("
                     "CASE WHEN parent_run_id IS NULL "
                     "OR status NOT IN ('completed','failed','cancelled','interrupted') "
                     "OR NOT COALESCE(json_extract(request, '$.agent.background') = 1, 0) "
                     "OR COALESCE(json_extract(request, '$.agent.wake_sent') = 1, 0) THEN 0 "
                     "WHEN COALESCE(json_extract(request, '$.agent.wake_attempts'), 0) < 2 "
                     "AND NOT (status = 'cancelled' AND cancel_requested = 2) THEN 1 "
                     "ELSE 2 END) STORED INVISIBLE"),
)


def _run_sweeps_needed(ctx):
    return ctx.has_table("chat_runs") and not all(ctx.has_column("chat_runs", c) for c, _ in _RUN_SWEEPS)


def _run_sweeps(ctx):
    missing = [f"ADD COLUMN `{c}` {d}" for c, d in _RUN_SWEEPS if not ctx.has_column("chat_runs", c)]
    if missing:
        ctx.ddl("chat_runs", "ALTER TABLE chat_runs " + ", ".join(missing))


# 2026-11-20 usage-rollups and 2026-11-24 credential coverage counters:
# usage_events.source_type set on old rows, then the rollups and counters
# rebuilt from usage_events (scripts/rebuild_usage_rollups). Nothing serves
# while it runs, so no live write races the rebuild.
def _usage_rollups_needed(ctx):
    return ctx.has_table("usage_events") and (not ctx.has_table("usage_rollup_hourly")
                                              or not ctx.has_column("credentials", "fuse_api_equiv_micros"))


def _usage_rollups(ctx):
    from scripts import rebuild_usage_rollups

    ctx.by_id_ranges("usage_events",
                     "UPDATE usage_events e LEFT JOIN sources s ON s.id = e.source_id "
                     "SET e.source_type = COALESCE(s.type, 'unknown') "
                     "WHERE e.source_type = '' AND e.id BETWEEN %s AND %s")
    native = ctx.native()
    native.native("START TRANSACTION")
    try:
        rebuild_usage_rollups.apply(native)
        native.native("COMMIT")
    except BaseException:
        native.native("ROLLBACK")
        raise


# 2026-11-24 db-perf: chat_schedules sort columns LONGTEXT -> VARCHAR(32) (ISO
# timestamps, never longer; the old code writes the same values), so
# chat_schedules_due needs no prefix. Phase D re-adds the index.
def _schedule_columns_needed(ctx):
    col = ctx.column("chat_schedules", "next_fire_at")
    return bool(col) and col["type"] != "varchar(32)"


def _schedule_columns(ctx):
    if all(ctx.column("chat_schedules", c)["type"] == "varchar(32)" for c in ("next_fire_at", "firing_at")):
        return  # a rerun after the change: leave the index phase B rebuilt
    longest = ctx.query("SELECT COALESCE(MAX(GREATEST(CHAR_LENGTH(COALESCE(next_fire_at, '')), "
                        "CHAR_LENGTH(COALESCE(firing_at, '')))), 0) FROM chat_schedules")[0][0]
    if int(longest) > 32:
        ctx.refuse(f"chat_schedules holds a fire time {longest} characters long; expected ISO timestamps (32 max)")
    ctx.ddl("chat_schedules", "ALTER TABLE chat_schedules MODIFY next_fire_at VARCHAR(32) DEFAULT NULL, "
                              "MODIFY firing_at VARCHAR(32) DEFAULT NULL, DROP INDEX IF EXISTS chat_schedules_due")


# 2026-11-24 owner-cascades: rows whose host or credential is gone, deleted so
# phase D can add the ON DELETE CASCADE foreign keys.
_OWNERS = (("chat_permission_grants", "fk_chat_permission_grants_host", "host_id", "user_hosts"),
           ("skill_host_approvals", "skill_host_approvals_host", "host_id", "user_hosts"),
           ("pool_sessions", "pool_sessions_credential", "credential_id", "credentials"))


def _owner_orphans_needed(ctx):
    return any(ctx.has_table(t) and not ctx.has_fk(t, fk) for t, fk, _c, _p in _OWNERS)


def _owner_orphans(ctx):
    for table, _fk, column, parent in _OWNERS:
        if ctx.has_table(table):
            ctx.dml(f"DELETE x FROM `{table}` x LEFT JOIN `{parent}` p ON p.id = x.`{column}` WHERE p.id IS NULL")


# 2026-12-31 compress-chat-columns: one copy per table. Large tables require
# a maintenance window (FUSE_ALLOW_BLOCKING_DDL=1).
_CHAT_COLUMNS = {
    "chat_threads": {"messages": "NOT NULL DEFAULT '[]'", "retained_history": "NOT NULL DEFAULT '{}'"},
    "chat_runs": {"request": "NOT NULL DEFAULT ''", "message": "NOT NULL DEFAULT ''",
                  "provider_base": "DEFAULT NULL INVISIBLE", "display_legs": "DEFAULT NULL"},
}


def _chat_compression_changes(ctx, table):
    changes = []
    for name, attributes in _CHAT_COLUMNS[table].items():
        col = ctx.column(table, name)
        if col and "compressed" not in (col["type"] or "").lower():
            changes.append(f"MODIFY COLUMN `{name}` LONGTEXT COMPRESSED {_UTF8} {attributes}")
    return changes


def _compress_chat_columns_needed(ctx):
    return any(_chat_compression_changes(ctx, table) for table in _CHAT_COLUMNS)


def _compress_chat_columns(ctx):
    for table in _CHAT_COLUMNS:
        changes = _chat_compression_changes(ctx, table)
        if changes:
            ctx.ddl(table, f"ALTER TABLE `{table}` " + ", ".join(changes))


STEPS = (
    Step("2026-10-20-provider-tail", _provider_tail_needed, _provider_tail),
    Step("2026-10-26-grant-scope", _grant_scope_needed, _grant_scope),
    Step("2026-10-30-share-tokens", _share_tokens_needed, _share_tokens),
    Step("2026-11-18-viewed-at", _viewed_at_needed, _viewed_at),
    Step("2026-11-20-run-sweeps", _run_sweeps_needed, _run_sweeps),
    Step("2026-11-20-usage-rollups", _usage_rollups_needed, _usage_rollups),
    Step("2026-11-24-schedule-columns", _schedule_columns_needed, _schedule_columns),
    Step("2026-11-24-owner-orphans", _owner_orphans_needed, _owner_orphans),
    Step("2026-12-31-compress-chat-columns", _compress_chat_columns_needed, _compress_chat_columns),
)


def _drop_table(name):
    return Cleanup(f"drop-table-{name}", 0, lambda ctx: ctx.has_table(name),
                   lambda ctx: ctx.dml(f"DROP TABLE IF EXISTS `{name}`"))


CLEANUPS = (
    # Unused since 2026-10-15 (bug reports removed).
    _drop_table("bug_reports"),
    # Replaced by usage_rollup_hourly on 2026-11-20.
    _drop_table("usage_hourly"),
    # Replaced by chat_perm_grants_scope on 2026-10-26.
    Cleanup("drop-key-chat-permission-grants-old-unique", 0,
            lambda ctx: ctx.has_key("chat_permission_grants", "sqlite_autoindex_chat_permission_grants_1"),
            lambda ctx: ctx.ddl("chat_permission_grants", "ALTER TABLE chat_permission_grants "
                                                          "DROP INDEX IF EXISTS sqlite_autoindex_chat_permission_grants_1")),
)
