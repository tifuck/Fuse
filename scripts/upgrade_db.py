"""Bring the database to scripts/sql/schema.sql: run by start.sh before every start.

Usage: python -m scripts.upgrade_db [--plan | --phase pre]   (DATABASE_URL from .env or the environment)

    (default)    boot: everything below, before the server starts (nothing serves yet)
    --phase pre  only the additive schema work (phases A and B), safe while the
                 previous code still serves; the production updater runs it
                 from the new tree before the code swap
    --plan       read-only: print what a boot would do, change nothing

An empty database gets schema.sql (scripts/init_db.py). An existing one, in order:
  A  missing tables, then missing plain columns
  B  missing non-unique indexes whose columns exist (so the steps below need no full scans)
  C  the steps in scripts/sql/upgrades.py a database still needs (data fixes,
     generated columns, type changes): non-additive history, as code
  D  index definitions that changed under the same name, remaining indexes and
     unique keys, foreign keys, and a default for any NOT NULL column the code
     no longer writes
  E  cleanups (drops of what no code uses), only once the release a rollback
     would restart does not use them either (see eligible_cleanups)
Then it verifies nothing schema.sql names is missing.

Safety, all modes:
  - one upgrade at a time per database (GET_LOCK 'fuse_upgrade:<db>'); a DDL
    statement of this account already running in the database (an upgrade
    that was killed) makes it wait, never kill it;
  - every ALTER runs with LOCK=NONE; one MariaDB cannot do online is refused on
    a table over FUSE_BLOCKING_DDL_MAX_MB (64) unless FUSE_ALLOW_BLOCKING_DDL=1;
  - lock waits are capped (5 s per try) and retried, so it never queues the
    server behind a long transaction;
  - a statement over FUSE_MIGRATION_MAX_SECONDS (3600), or one running when the
    process is told to stop, is killed server-side (MariaDB rolls it back);
  - nothing is dropped, renamed or narrowed outside a step or an eligible cleanup.

Exit codes: 0 done, 75 busy (another upgrade or its DDL is running: retry),
78 refused (a permanent problem a restart cannot fix; the systemd unit does
not restart on it), 1 anything else (e.g. MariaDB not reachable yet).
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

from scripts import check_schema, init_db

ROOT = Path(__file__).resolve().parents[1]
EXIT_BUSY = 75
EXIT_REFUSED = 78
MIN_VERSION = (10, 5)
LOCK_WAIT = 5
NOT_ONLINE = {1845, 1846}          # LOCK=NONE / this ALGORITHM is not supported for the operation
LOCK_BUSY = {1205, 1213}           # lock wait timeout (metadata or row), deadlock
NO_RIGHTS = {1044, 1045, 1142, 1143, 1227}
STEP_PREFIX = "upgrade:step:"
CLEANUP_PREFIX = "upgrade:cleanup:"
HEALTH_KEY = "upgrade:health"
_KEY_COLS = re.compile(r"`([^`]+)`(?:\((\d+)\))?")


class Refused(Exception):
    """A problem a restart cannot fix: exit 78."""


class Busy(Exception):
    """Another upgrade (or its DDL) is running: exit 75."""


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "upgrade_db:", msg, flush=True)


def short(sql: str) -> str:
    return " ".join(sql.split())[:160]


def release_id() -> str | None:
    """This tree's commit (the release a rollback would return to is recorded
    by the app once it has run healthy), or None without git history."""
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True,
                             timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    sha = out.stdout.strip()
    return sha if out.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", sha) else None


# -- what schema.sql expects, and what the database has ----------------------------------

def key_spec(definition: str) -> dict:
    """{"unique", "cols": [(column, prefix or None)]} of a schema.sql KEY line."""
    # After the name only the column list has backticks (then USING HASH or nothing).
    body = definition[definition.index("`", definition.index("KEY `") + 5) + 1:]
    return {"unique": definition.startswith("UNIQUE "),
            "cols": [(name, int(n) if n else None) for name, n in _KEY_COLS.findall(body)]}


def is_plain(definition: str) -> bool:
    """A column phase A may add by name: not generated and not invisible."""
    return not check_schema._MIGRATION_ONLY.search(definition)


def live_schema(db) -> dict:
    """{table: {"columns": {name: info}, "keys": {name: spec}, "fks": set}}."""
    out: dict = {}
    for table, in db.query("SELECT table_name FROM information_schema.tables "
                           "WHERE table_schema=DATABASE() AND table_type='BASE TABLE'"):
        out[table] = {"columns": {}, "keys": {}, "fks": set()}
    for table, name, ctype, nullable, default, extra, generated in db.query(
            "SELECT table_name, column_name, column_type, is_nullable, column_default, extra, is_generated "
            "FROM information_schema.columns WHERE table_schema=DATABASE() ORDER BY table_name, ordinal_position"):
        if table in out:
            out[table]["columns"][name] = {"type": ctype.lower(), "null": nullable == "YES", "default": default,
                                           "extra": (extra or "").upper(), "generated": generated == "ALWAYS"}
    for table, name, non_unique, column, sub_part in db.query(
            "SELECT table_name, index_name, non_unique, column_name, sub_part FROM information_schema.statistics "
            "WHERE table_schema=DATABASE() AND index_name <> 'PRIMARY' ORDER BY table_name, index_name, seq_in_index"):
        if table in out:
            spec = out[table]["keys"].setdefault(name, {"unique": not int(non_unique), "cols": []})
            spec["cols"].append((column, int(sub_part) if sub_part is not None else None))
    for table, name in db.query("SELECT table_name, constraint_name FROM information_schema.table_constraints "
                                "WHERE table_schema=DATABASE() AND constraint_type='FOREIGN KEY'"):
        if table in out:
            out[table]["fks"].add(name)
    return out


def additions_a(expected: dict, live: dict) -> list[tuple[str, str]]:
    """Phase A: (table, statement) for missing tables, then missing plain columns
    (one ALTER per table, columns only, so an INSTANT add stays INSTANT)."""
    out = [(t, spec["create"]) for t, spec in expected.items() if t not in live]
    for table, spec in expected.items():
        if table not in live:
            continue
        cols = [d for c, d in spec["columns"].items() if c not in live[table]["columns"] and is_plain(d)]
        if cols:
            out.append((table, f"ALTER TABLE `{table}` " + ", ".join(f"ADD COLUMN {d}" for d in cols)))
    return out


def additions_b(expected: dict, live: dict) -> list[tuple[str, str]]:
    """Phase B: missing non-unique indexes whose columns all exist."""
    out = []
    for table, spec in expected.items():
        if table not in live:
            continue
        for name, definition in spec["keys"].items():
            want = key_spec(definition)
            if name in live[table]["keys"] or want["unique"]:
                continue
            cols = live[table]["columns"]
            # A TEXT column needs a prefix; one a step will narrow first (VARCHAR) waits for phase D.
            if all(col in cols and (prefix or not re.search(r"text|blob", cols[col]["type"]))
                   for col, prefix in want["cols"]):
                out.append((table, f"ALTER TABLE `{table}` ADD {definition}"))
    return out


def drifted_keys(expected: dict, live: dict) -> list[tuple[str, str, dict, dict]]:
    """(table, key, wanted, actual) for indexes schema.sql defines differently than the database."""
    out = []
    for table, spec in expected.items():
        for name, definition in spec["keys"].items():
            have = live.get(table, {}).get("keys", {}).get(name)
            want = key_spec(definition)
            if have and (have["unique"] != want["unique"] or have["cols"] != want["cols"]):
                out.append((table, name, want, have))
    return out


def additions_d(expected: dict, live: dict) -> list[tuple[str, str]]:
    """Phase D: changed non-unique indexes rebuilt under their name, remaining
    missing indexes and unique keys, then foreign keys."""
    out = []
    for table, name, want, _have in drifted_keys(expected, live):
        if not want["unique"]:
            out.append((table, f"ALTER TABLE `{table}` DROP INDEX `{name}`, ADD {expected[table]['keys'][name]}"))
    for table, spec in expected.items():
        if table not in live:
            continue
        for name, definition in spec["keys"].items():
            if name not in live[table]["keys"] and all(c in live[table]["columns"] for c, _ in key_spec(definition)["cols"]):
                out.append((table, f"ALTER TABLE `{table}` ADD {definition}"))
    for table, spec in expected.items():
        if table not in live:
            continue
        for name, definition in spec["constraints"].items():
            if name not in live[table]["fks"]:
                out.append((table, f"ALTER TABLE `{table}` ADD {definition}"))
    return out


_ZERO = {"tinyint": "0", "smallint": "0", "mediumint": "0", "int": "0", "bigint": "0", "decimal": "0",
         "float": "0", "double": "0", "char": "''", "varchar": "''", "tinytext": "''", "text": "''",
         "mediumtext": "''", "longtext": "''"}


def orphan_defaults(expected: dict, live: dict) -> list[tuple[str, str]]:
    """A column the code no longer names that is NOT NULL without a default
    fails every INSERT the code makes: give it a zero default (metadata only)."""
    out = []
    for table, spec in live.items():
        if table not in expected:
            continue
        for name, info in spec["columns"].items():
            if name in expected[table]["columns"] or info["null"] or info["generated"] or info["default"] is not None:
                continue
            zero = _ZERO.get(info["type"].split("(")[0].split(" ")[0])
            if zero is not None and "AUTO_INCREMENT" not in info["extra"]:
                out.append((table, f"ALTER TABLE `{table}` ALTER COLUMN `{name}` SET DEFAULT {zero}"))
    return out


def missing_after(expected: dict, live: dict) -> list[str]:
    gone = [t for t in expected if t not in live]
    for table, spec in expected.items():
        if table in live:
            gone += [f"{table}.{c}" for c in spec["columns"] if c not in live[table]["columns"]]
            gone += [f"{table}.{k}" for k in spec["keys"] if k not in live[table]["keys"]]
            gone += [f"{table}.{f}" for f in spec["constraints"] if f not in live[table]["fks"]]
    return gone


def column_drift(expected: dict, live: dict) -> list[str]:
    """table.column whose type or nullability differs (warned, never changed here)."""
    out = []
    for table, spec in expected.items():
        for name, definition in spec["columns"].items():
            info = live.get(table, {}).get("columns", {}).get(name)
            if not info:
                continue
            want_type = definition.split("`", 2)[2].strip().split(" ")[0].lower()
            want_null = "NOT NULL" not in definition
            # Integer display widths differ between MariaDB versions.
            norm = lambda t: re.sub(r"^(tinyint|smallint|mediumint|int|bigint)\(\d+\)", r"\1", t)
            if norm(info["type"].split(" ")[0]) != norm(want_type) or (info["null"] != want_null and not info["generated"]):
                out.append(f"{table}.{name}")
    return out


# -- rollback-safe cleanups -----------------------------------------------------------------

def rollback_target(health: dict, release: str | None) -> int | None:
    """The generation of the release a rollback from this one would restart: the
    last release recorded healthy other than this one. None when unknown."""
    if not release:
        return None
    current, previous = health.get("current") or {}, health.get("previous") or {}
    target = previous if current.get("release") == release else current
    gen = target.get("gen")
    return gen if isinstance(gen, int) else None


def mark_healthy(health: dict, release: str, gen: int, now: str) -> dict:
    """health after this release has run healthy (the app calls this after a
    while up). A new release shifts the last one to previous."""
    current = health.get("current") or {}
    if current.get("release") == release:
        return {**health, "current": {**current, "gen": gen, "at": now}}
    return {"current": {"release": release, "gen": gen, "at": now},
            "previous": current or health.get("previous") or None}


# -- the database connection, with the safety rules --------------------------------------

class Database:
    def __init__(self, url: str, *, lock_tries: int, max_seconds: int, blocking_max_mb: float, allow_blocking: bool):
        import pymysql

        self.pymysql = pymysql
        self.url = urlsplit(url)
        self.lock_tries, self.max_seconds = lock_tries, max_seconds
        self.blocking_max_mb, self.allow_blocking = blocking_max_mb, allow_blocking
        self.work = self._connect()
        self.control = self._connect()
        self._control_lock = threading.Lock()
        self._current = {"sql": None, "start": 0.0}
        self._done = threading.Event()
        self.executed: list[str] = []
        self.blocking: list[str] = []      # tables a change could not reach online (small ones only)
        threading.Thread(target=self._watchdog, daemon=True).start()

    def _connect(self):
        u = self.url
        return self.pymysql.connect(
            host=u.hostname or "127.0.0.1", port=u.port or 3306, user=unquote(u.username or ""),
            password=unquote(u.password or ""), database=u.path.strip("/"), charset="utf8mb4", autocommit=True,
            connect_timeout=10, read_timeout=None, write_timeout=60,
            init_command=("SET SESSION time_zone='+00:00', "
                          "SESSION sql_mode='STRICT_ALL_TABLES,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION', "
                          f"SESSION lock_wait_timeout={LOCK_WAIT}, SESSION innodb_lock_wait_timeout={LOCK_WAIT}, "
                          "SESSION tx_isolation='READ-COMMITTED'"))

    def close(self):
        self._done.set()
        for conn in (self.work, self.control):
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def query(self, sql, args=None, conn=None):
        with (conn or self.work).cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()

    def control_query(self, sql, args=None):
        with self._control_lock:
            return self.query(sql, args, conn=self.control)

    def kill_current(self):
        if self._current["sql"] is None:
            return
        try:
            self.control_query(f"KILL QUERY {int(self.work.thread_id())}")
            log(f"killed the running statement server-side; MariaDB rolls it back: {short(self._current['sql'])}")
        except Exception as exc:  # noqa: BLE001
            log(f"WARN: could not kill the running statement: {exc}")

    def _watchdog(self):
        while not self._done.wait(30):
            if self._current["sql"] is None:
                continue
            elapsed = time.monotonic() - self._current["start"]
            log(f"  still running after {elapsed:.0f}s: {short(self._current['sql'])}")
            if elapsed > self.max_seconds:
                log(f"  over FUSE_MIGRATION_MAX_SECONDS={self.max_seconds}: stopping it")
                self.kill_current()

    def execute(self, sql, args=None) -> int:
        """One statement on the work connection (autocommit): lock waits retried,
        killed server-side if this process is stopped while it runs."""
        for attempt in range(1, self.lock_tries + 1):
            self._current.update(sql=sql, start=time.monotonic())
            try:
                with self.work.cursor() as cur:
                    count = cur.execute(sql, args)
                self.executed.append(sql)
                return count
            except self.pymysql.MySQLError as exc:
                code = exc.args[0] if exc.args else None
                if code in LOCK_BUSY and attempt < self.lock_tries:
                    log(f"  lock busy ({code}); retry {attempt} in 3 s")
                    time.sleep(3)
                    continue
                if code in LOCK_BUSY:
                    raise Busy(f"tables stayed locked by another connection: {short(sql)}") from exc
                if code in NO_RIGHTS:
                    raise Refused(f"the database account lacks a privilege this needs ({exc}): {short(sql)}") from exc
                raise
            except BaseException:
                self.kill_current()
                raise
            finally:
                self._current["sql"] = None
        raise AssertionError("unreachable")

    def table_mb(self, table: str) -> float:
        row = self.query("SELECT (data_length + index_length) / 1048576 FROM information_schema.tables "
                         "WHERE table_schema=DATABASE() AND table_name=%s", (table,))
        return float(row[0][0] or 0) if row else 0.0

    def ddl(self, table: str, sql: str):
        """An ALTER TABLE, online. MariaDB refuses LOCK=NONE at once, before it
        copies anything, for an operation that would block writes: that one runs
        only on a small table, or when FUSE_ALLOW_BLOCKING_DDL=1 says so."""
        log(f"  {short(sql)}")
        started = time.monotonic()
        try:
            self.execute(sql + ", LOCK=NONE")
        except self.pymysql.MySQLError as exc:
            if not (exc.args and exc.args[0] in NOT_ONLINE):
                raise
            mb = self.table_mb(table)
            if mb > self.blocking_max_mb and not self.allow_blocking:
                raise Refused(
                    f"{table} is {mb:.0f} MB and this change cannot run online (it would rebuild the table and "
                    f"block its writes): {short(sql)}. Fuse is not serving yet, so it only delays this start: "
                    "set FUSE_ALLOW_BLOCKING_DDL=1 for one start and allow for the time it takes") from exc
            log(f"    not online; {table} is {mb:.0f} MB: running it blocking")
            self.blocking.append(table)
            self.execute(sql)
        log(f"    done in {time.monotonic() - started:.1f}s")


# -- the upgrade --------------------------------------------------------------------------

class Context:
    """What a step in scripts/sql/upgrades.py gets."""

    def __init__(self, db: Database, expected: dict):
        self.db, self.expected = db, expected
        self.live = live_schema(db)

    def refresh(self):
        self.live = live_schema(self.db)

    def has_table(self, table):
        return table in self.live

    def has_column(self, table, column):
        return column in self.live.get(table, {}).get("columns", {})

    def column(self, table, column):
        return self.live.get(table, {}).get("columns", {}).get(column)

    def has_key(self, table, key):
        return key in self.live.get(table, {}).get("keys", {})

    def has_fk(self, table, fk):
        return fk in self.live.get(table, {}).get("fks", set())

    def ddl(self, table, sql):
        self.db.ddl(table, sql)
        self.refresh()

    def dml(self, sql, args=None) -> int:
        log(f"  {short(sql)}")
        return self.db.execute(sql, args)

    def by_id_ranges(self, table: str, sql: str, step: int = 10000) -> int:
        """Run sql (with %s, %s for an id range) over table in id slices, each
        its own short transaction."""
        low, high = self.db.query(f"SELECT COALESCE(MIN(id), 0), COALESCE(MAX(id), -1) FROM `{table}`")[0]
        total = 0
        for start in range(int(low), int(high) + 1, step):
            total += self.db.execute(sql, (start, start + step - 1))
        log(f"  {short(sql)}: {total} row(s)")
        return total

    def query(self, sql, args=None):
        return self.db.query(sql, args)

    def native(self):
        """An object with native(sql, args) on the work connection, for code
        written against app.mysql_compat.Conn (scripts/rebuild_usage_rollups.apply)."""
        db = self.db

        class _Native:
            def native(self, sql, args=()):
                db.execute(sql, args or None)

        return _Native()

    def refuse(self, msg):
        raise Refused(msg)


def _meta(db, prefix) -> dict:
    return {k: json.loads(v) for k, v in db.query("SELECT `key`, value FROM schema_meta WHERE `key` LIKE %s",
                                                   (prefix + "%",))}


def _put_meta(db, key, value):
    db.execute("INSERT INTO schema_meta(`key`, value) VALUES (%s, %s) ON DUPLICATE KEY UPDATE value=VALUES(value)",
               (key, json.dumps(value)))


def eligible_cleanups(cleanups, health: dict, release: str | None, done: set) -> list:
    """Cleanups a start may run: not done, and no longer used by the release a
    rollback would restart (its generation is at least the cleanup's since)."""
    target = rollback_target(health, release)
    return [c for c in cleanups if c.id not in done and target is not None and target >= c.since]


def run(url: str, mode: str = "boot", *, expected_text: str | None = None, steps=None, cleanups=None,
        generation: int | None = None, release: str | None = None, lock_timeout: int | None = None,
        env=os.environ, executed: list | None = None, blocking: list | None = None) -> int:
    from scripts.sql import upgrades

    steps = upgrades.STEPS if steps is None else steps
    cleanups = upgrades.CLEANUPS if cleanups is None else cleanups
    generation = upgrades.GENERATION if generation is None else generation
    expected = check_schema.expected_schema(expected_text if expected_text is not None
                                            else check_schema.SCHEMA_SQL.read_text(encoding="utf-8"))
    plan = mode == "plan"
    db = Database(url, lock_tries=4 if mode == "boot" else 24,
                  max_seconds=int(env.get("FUSE_MIGRATION_MAX_SECONDS", "3600")),
                  blocking_max_mb=float(env.get("FUSE_BLOCKING_DDL_MAX_MB", "64")),
                  allow_blocking=env.get("FUSE_ALLOW_BLOCKING_DDL") == "1")
    locked = False
    try:
        version = db.query("SELECT VERSION()")[0][0]
        nums = tuple(int(n) for n in re.findall(r"\d+", version)[:2])
        if "mariadb" not in version.lower() or nums < MIN_VERSION:
            raise Refused(f"Fuse needs MariaDB {MIN_VERSION[0]}.{MIN_VERSION[1]} or newer; this server is {version}")
        if not plan:
            wait = lock_timeout if lock_timeout is not None else (30 if mode == "boot" else 600)
            got = db.control_query("SELECT GET_LOCK(CONCAT('fuse_upgrade:', DATABASE()), %s)", (wait,))[0][0]
            if got != 1:
                raise Busy(f"another upgrade of this database held its lock for {wait} s")
            locked = True
            ddl = db.query("SELECT id, time, LEFT(info, 120) FROM information_schema.processlist "
                           "WHERE db=DATABASE() AND command='Query' AND id NOT IN (CONNECTION_ID(), %s) "
                           "AND info REGEXP '^[[:space:]]*(alter|create|drop|rename|truncate|optimize)[[:space:]]'",
                           (db.control.thread_id(),))
            if ddl:
                raise Busy("a schema change is still running in this database (a stopped upgrade's?); waiting for "
                           "it to finish: " + "; ".join(f"id {i}, {t}s: {s}" for i, t, s in ddl))

        tables = {t for t, in db.query("SELECT table_name FROM information_schema.tables WHERE table_schema=DATABASE()")}
        if not tables or (("schema_meta" in tables) and init_db.install_in_progress(db.query)):
            if plan:
                log("empty database: a start would load scripts/sql/schema.sql")
                return 0
            if mode == "pre":
                log("empty database: nothing to do before the code swap")
                return 0
            log("loading scripts/sql/schema.sql: " + init_db.init(url))
        elif "schema_meta" not in tables or not db.query("SELECT 1 FROM schema_meta WHERE `key`=%s",
                                                         (init_db.SCHEMA_VERSION,)):
            raise Refused(f"the database holds {len(tables)} tables but is not a Fuse schema (no "
                          f"{init_db.SCHEMA_VERSION} marker); point DATABASE_URL at an empty database or this "
                          "install's own")

        ctx = Context(db, expected)
        records = _meta(db, STEP_PREFIX)
        # Each step decides once, against the schema as it was before this run
        # changes anything, whether this database needs it, and the decision is
        # stored before any change: a crash between "add the column" and "fill
        # it" still fills it next time, and a database that got the change
        # from its old scripts/sql/ file is never changed again.
        decided = {}
        for step in steps:
            key = STEP_PREFIX + step.id
            if key in records:
                continue
            state = "pending" if step.needed(ctx) else "found"
            decided[key] = {"state": state, "at": _now(db), "gen": generation}
            log(f"step {step.id}: " + ("needed" if state == "pending" else "already in place"))
        if not plan:
            for key, value in decided.items():
                _put_meta(db, key, value)
        records.update(decided)

        actions = additions_a(expected, ctx.live)
        if plan:
            return _print_plan(ctx, records, steps, cleanups, actions, release, generation)
        if actions:
            log(f"phase A: {len(actions)} table(s)/column group(s) to add")
        for table, sql in actions:
            if sql.startswith("CREATE TABLE"):
                log(f"  create {table}")
                # A new table may reference another new one; it is empty, so nothing goes unchecked.
                db.execute("SET FOREIGN_KEY_CHECKS=0")
                try:
                    db.execute(sql)
                finally:
                    db.execute("SET FOREIGN_KEY_CHECKS=1")
            else:
                db.ddl(table, sql)
        ctx.refresh()
        actions = additions_b(expected, ctx.live)
        if actions:
            log(f"phase B: {len(actions)} index(es) to add")
        for table, sql in actions:
            db.ddl(table, sql)
        ctx.refresh()
        if mode == "pre":
            log("pre phase done (additive only)")
            return 0

        for step in steps:
            key = STEP_PREFIX + step.id
            if records.get(key, {}).get("state") != "pending":
                continue
            log(f"phase C: step {step.id}")
            step.run(ctx)
            ctx.refresh()
            records[key] = {**records[key], "state": "done", "done_at": _now(db)}
            _put_meta(db, key, records[key])

        stranded = [f"{t}.{c}" for t, spec in expected.items() if t in ctx.live
                    for c, d in spec["columns"].items() if c not in ctx.live[t]["columns"] and not is_plain(d)]
        if stranded:
            raise Refused("schema.sql has generated or invisible columns no step creates: " + ", ".join(stranded)
                          + " (add a step to scripts/sql/upgrades.py)")
        actions = additions_d(expected, ctx.live) + orphan_defaults(expected, ctx.live)
        if actions:
            log(f"phase D: {len(actions)} change(s)")
        for table, sql in actions:
            try:
                db.ddl(table, sql)
            except db.pymysql.MySQLError as exc:
                code = exc.args[0] if exc.args else None
                if code in (1062, 1452, 1215, 1216, 1217):
                    raise Refused(f"{short(sql)} failed: {exc}. Rows break the key: a step in "
                                  "scripts/sql/upgrades.py must fix them first") from exc
                raise
        ctx.refresh()

        done = {k[len(CLEANUP_PREFIX):] for k in _meta(db, CLEANUP_PREFIX)}
        health = _meta(db, HEALTH_KEY).get(HEALTH_KEY) or {}
        for cleanup in eligible_cleanups(cleanups, health, release, done):
            if cleanup.needed(ctx):
                log(f"phase E: cleanup {cleanup.id}")
                cleanup.run(ctx)
                ctx.refresh()
            _put_meta(db, CLEANUP_PREFIX + cleanup.id, {"at": _now(db), "gen": generation})

        gone = missing_after(expected, ctx.live)
        if gone:
            raise Refused(f"the schema still lacks {len(gone)} of what the code expects: " + ", ".join(gone[:20]))
        for name in column_drift(expected, ctx.live):
            log(f"WARN: {name} differs from schema.sql (type or NULL); the code may still work, but a step "
                "should change it")
        for table, name, _want, _have in drifted_keys(expected, ctx.live):
            log(f"WARN: unique key {table}.{name} differs from schema.sql; a step should change it")
        log(f"database up to date ({len(db.executed)} statement(s) run)")
        return 0
    finally:
        if executed is not None:
            executed.extend(db.executed)
        if blocking is not None:
            blocking.extend(db.blocking)
        if locked:
            try:
                db.control_query("SELECT RELEASE_LOCK(CONCAT('fuse_upgrade:', DATABASE()))")
            except Exception:  # noqa: BLE001
                pass
        db.close()


def _now(db) -> str:
    return db.query("SELECT DATE_FORMAT(UTC_TIMESTAMP(), '%Y-%m-%dT%H:%i:%sZ')")[0][0]


def _print_plan(ctx, records, steps, cleanups, actions_a, release, generation) -> int:
    expected = ctx.expected
    print("plan (read-only; nothing was changed):")
    for table, sql in actions_a + additions_b(expected, ctx.live):
        print(f"  {table}: {short(sql)}")
    for step in steps:
        if records.get(STEP_PREFIX + step.id, {}).get("state") == "pending":
            print(f"  step {step.id}: would run")
    later = additions_d(expected, ctx.live) + orphan_defaults(expected, ctx.live)
    for table, sql in later:
        print(f"  {table}: {short(sql)} (after the steps)")
    done = {k[len(CLEANUP_PREFIX):] for k in _meta(ctx.db, CLEANUP_PREFIX)}
    health = _meta(ctx.db, HEALTH_KEY).get(HEALTH_KEY) or {}
    for cleanup in eligible_cleanups(cleanups, health, release, done):
        if cleanup.needed(ctx):
            print(f"  cleanup {cleanup.id}: would run")
    pending = [s.id for s in steps if records.get(STEP_PREFIX + s.id, {}).get("state") == "pending"]
    print(f"  {len(actions_a) + len(later)} schema change(s), {len(pending)} step(s); generation {generation}, "
          f"release {release or 'unknown'}")
    return 0


def main(argv=None) -> int:
    from app.config import settings

    args = list(sys.argv[1:] if argv is None else argv)
    mode = "boot"
    if args == ["--plan"]:
        mode = "plan"
    elif args == ["--phase", "pre"]:
        mode = "pre"
    elif args:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    url = settings.database_url.strip()
    if not url.startswith("mysql://"):
        log("DATABASE_URL must be mysql://user:password@host:port/database")
        return EXIT_REFUSED

    def stop(sig, _frame):
        raise KeyboardInterrupt(f"signal {sig}")

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    try:
        return run(url, mode, release=release_id())
    except Refused as exc:
        log(f"REFUSED: {exc}")
        return EXIT_REFUSED
    except Busy as exc:
        log(f"BUSY: {exc}")
        return EXIT_BUSY


if __name__ == "__main__":
    sys.exit(main())
