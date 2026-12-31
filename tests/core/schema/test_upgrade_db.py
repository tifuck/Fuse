"""scripts/upgrade_db.py: every database a release ever shipped reaches today's
schema.sql at startup, and does it safely.

- each snapshot in snapshots/ (schema.sql as released on that date, from the
  2026-10-14 floor to the release production runs) upgrades to schema.sql
  definition for definition, keeps and fixes its rows, and a second start
  changes nothing;
- a start killed after any statement, then started again, ends the same;
- only chat compression needs a maintenance window on production's large tables;
- the previous release's code still finds every table and column it uses and
  can insert into every table it knows (new columns have defaults): rollback;
- cleanups wait until the release a rollback would restart no longer uses
  what they drop;
- the guards: another upgrade's lock, a MariaDB too old, a change that would
  block a large table, a half-finished first install."""
import json
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app.config import settings
from app.mysql_compat import _raw_connect
from scripts import check_schema, init_db, upgrade_db
from scripts.sql import upgrades
from tests.core.schema._support import admin, run, scratch_schema, show_create

SNAPSHOTS = Path(__file__).parent / "snapshots"
EXPECTED_TEXT = check_schema.SCHEMA_SQL.read_text(encoding="utf-8")
EXPECTED = check_schema.expected_schema(EXPECTED_TEXT)
PRODUCTION = "2026-12-05"
COMPRESSION = "2026-12-31-compress-chat-columns"
# Production's tables over the 64 MB guard (2026-12-06).
LARGE = {"chat_runs": 2345, "chat_events": 754, "chat_threads": 746, "chat_images": 616, "command_jobs": 251,
         "usage_events": 148}


@pytest.fixture
def production_sizes(monkeypatch):
    monkeypatch.setattr(upgrade_db.Database, "table_mb", lambda self, table: float(LARGE.get(table, 0)))
# What a start leaves until its cleanup is eligible (CLEANUPS), and what old
# releases created that the code ignores: harmless.
LEFTOVER_TABLES = {"bug_reports", "usage_hourly",
                   # Kept on purpose (2026-11-22-secret-protect): the only map from
                   # stand-ins back to values in chats the removed secret swap touched.
                   "secret_thread_uses", "secret_tokens"}


def _query(url, sql, args=None):
    raw = _raw_connect(urlsplit(url))
    try:
        with raw.cursor() as cur:
            cur.execute(sql, args)
            rows = cur.fetchall()
        raw.commit()
        return rows
    finally:
        raw.close()


@contextmanager
def old_database(name):
    """A scratch schema holding snapshots/<name>.sql, marked as a Fuse schema."""
    text = (SNAPSHOTS / f"{name}.sql").read_text(encoding="utf-8")
    with scratch_schema() as (url, schema):
        run(url, *init_db.statements(text))
        run(url, f"INSERT INTO schema_meta(`key`, value) VALUES ('{init_db.SCHEMA_VERSION}', '{{}}')")
        yield url, schema


def upgrade(url, mode="boot", **kw):
    kw.setdefault("lock_timeout", 5)
    kw.setdefault("env", {})
    return upgrade_db.run(url, mode, **kw)


def seed(url, table, **values):
    """Insert one row: values given, every other NOT NULL column without a
    default filled with a zero value. Foreign keys are not checked."""
    cols = _query(url, "SELECT column_name, is_nullable, column_default, data_type, extra, is_generated "
                       "FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name=%s", (table,))
    row = dict(values)
    for name, nullable, default, dtype, extra, generated in cols:
        if name in row or nullable == "YES" or default is not None or "auto_increment" in extra or generated == "ALWAYS":
            continue
        row[name] = 0 if dtype in ("bigint", "int", "tinyint", "smallint", "decimal", "double", "float") else "x"
    names = ", ".join(f"`{n}`" for n in row)
    raw = _raw_connect(urlsplit(url))
    try:
        with raw.cursor() as cur:
            cur.execute("SET FOREIGN_KEY_CHECKS=0")
            cur.execute(f"INSERT INTO `{table}` ({names}) VALUES ({', '.join(['%s'] * len(row))})", list(row.values()))
        raw.commit()
    finally:
        raw.close()


def structure(schema):
    with admin() as conn:
        return check_schema.expected_schema(";\n".join(show_create(conn, schema).values()) + ";\n")


def _fk(definition):
    return definition.replace(" ON UPDATE NO ACTION", "").replace(" ON DELETE RESTRICT", "")


def assert_matches_schema_sql(schema):
    """Definition for definition (column order aside: ADD COLUMN appends)."""
    live = structure(schema)
    assert set(EXPECTED) <= set(live), sorted(set(EXPECTED) - set(live))
    assert set(live) - set(EXPECTED) <= LEFTOVER_TABLES, sorted(set(live) - set(EXPECTED))
    for table, spec in EXPECTED.items():
        have = live[table]
        assert {c: have["columns"].get(c) for c in spec["columns"]} == spec["columns"], table
        assert {k: have["keys"].get(k) for k in spec["keys"]} == spec["keys"], table
        assert {n: _fk(have["constraints"].get(n, "")) for n in spec["constraints"]} == \
               {n: _fk(d) for n, d in spec["constraints"].items()}, table
    return live


def _seed_old_rows(url):
    """Rows every data step must fix or keep, on a database from 2026-10-14."""
    seed(url, "users", id=1, email="a@example.invalid")
    seed(url, "user_hosts", id=1, user_id=1)
    for _ in range(2):  # a host-wide grant stored twice (thread_id NULL)
        seed(url, "chat_permission_grants", user_id=1, thread_id=None, host_id=1, kind="path", value="/srv")
    seed(url, "chat_permission_grants", user_id=1, thread_id=None, host_id=99, kind="path", value="/gone")
    seed(url, "artifacts", public_id="pub1", user_id=1, visibility="public")
    seed(url, "artifacts", public_id="priv1", user_id=1, visibility="private")
    seed(url, "sources", id=7, type="openai", name="o")
    seed(url, "usage_events", user_id=1, source_id=7, source_type="", created_at="2026-10-01T10:15:00Z",
         prompt_tokens=10, total_tokens=10)
    seed(url, "pool_sessions", kind="k", session_id="s", credential_id=99)
    seed(url, "chat_schedules", public_id="sc1", user_id=1, next_fire_at="2026-10-01T10:00:00Z")
    seed(url, "chat_threads", id=1, user_id=1)
    seed(url, "chat_runs", id="run1", user_id=1, thread_id=1, provider_messages='[{"role":"user"}]')


def _assert_old_rows_fixed(url):
    assert _query(url, "SELECT host_id, value FROM chat_permission_grants") == ((1, "/srv"),)
    assert dict(_query(url, "SELECT public_id, share_token FROM artifacts")) == {"pub1": "pub1", "priv1": None}
    assert all(v for v, in _query(url, "SELECT viewed_at FROM artifacts"))
    assert _query(url, "SELECT source_type FROM usage_events") == (("openai",),)
    assert _query(url, "SELECT hour, source_type, requests FROM usage_rollup_hourly") == (("2026-10-01T10:00:00Z", "openai", 1),)
    assert _query(url, "SELECT COUNT(*) FROM pool_sessions") == ((0,),)
    assert _query(url, "SELECT next_fire_at FROM chat_schedules") == (("2026-10-01T10:00:00Z",),)
    assert _query(url, "SELECT provider_messages, provider_base, provider_tail FROM chat_runs") == \
        (('[{"role":"user"}]', '[{"role":"user"}]', None),)


def _steps(url):
    return {k[len(upgrade_db.STEP_PREFIX):]: json.loads(v)["state"] for k, v in
            _query(url, "SELECT `key`, value FROM schema_meta WHERE `key` LIKE 'upgrade:step:%%'")}


@pytest.mark.parametrize("snapshot", sorted(p.stem for p in SNAPSHOTS.glob("*.sql")))
def test_every_released_schema_upgrades_to_schema_sql_and_a_second_start_changes_nothing(snapshot, capsys):
    with old_database(snapshot) as (url, schema):
        assert upgrade(url) == 0
        assert_matches_schema_sql(schema)
        assert set(_steps(url)) == {s.id for s in upgrades.STEPS}
        assert set(_steps(url).values()) <= {"done", "found"}
        assert "differs from schema.sql" not in capsys.readouterr().out
        executed = []
        assert upgrade(url, executed=executed) == 0
        assert executed == [], executed
        assert "database up to date (0 statement(s) run)" in capsys.readouterr().out


def test_the_oldest_release_keeps_and_fixes_its_rows():
    with old_database("2026-10-14") as (url, schema):
        _seed_old_rows(url)
        assert upgrade(url) == 0
        _assert_old_rows_fixed(url)
        assert_matches_schema_sql(schema)


class _Crash(Exception):
    pass


def _fingerprint(url):
    tables = [t for t, in _query(url, "SHOW TABLES")]
    shape = _query(url, "SELECT table_name, column_name, column_type, extra FROM information_schema.columns "
                        "WHERE table_schema=DATABASE() ORDER BY 1, 2")
    keys = _query(url, "SELECT table_name, index_name, column_name FROM information_schema.statistics "
                       "WHERE table_schema=DATABASE() ORDER BY 1, 2, 3")
    sums = _query(url, "CHECKSUM TABLE " + ", ".join(f"`{t}`" for t in tables)) if tables else ()
    return shape, keys, sums


# Hundreds of starts, each planning the whole schema again: ~20 s.
@pytest.mark.timeout(120)
def test_a_start_killed_after_any_statement_ends_the_same_when_started_again(monkeypatch):
    real = upgrade_db.Database.execute
    budget = {"left": 1}

    def execute(self, sql, args=None):
        if sql.startswith("SET "):  # session settings change nothing to stop after
            return real(self, sql, args)
        if budget["left"] <= 0:
            raise _Crash(sql)
        count = real(self, sql, args)
        budget["left"] -= 1
        return count

    monkeypatch.setattr(upgrade_db.Database, "execute", execute)
    with old_database("2026-10-14") as (url, schema):
        _seed_old_rows(url)
        starts, allowed, last = 0, 1, None
        while True:
            # Each start dies right after one statement that changes the
            # database. A start that left it as it was only re-ran a rerunnable
            # prefix, or died inside a transaction that rolled back: the next
            # one gets one statement more.
            budget["left"] = allowed
            starts += 1
            assert starts < 600
            try:
                assert upgrade(url) == 0
                break
            except _Crash:
                now = _fingerprint(url)
                allowed = allowed + 1 if now == last else 1
                last = now
        monkeypatch.setattr(upgrade_db.Database, "execute", real)
        assert upgrade(url) == 0
        _assert_old_rows_fixed(url)
        assert_matches_schema_sql(schema)
        assert starts > 50


def test_production_compression_refuses_boot_without_a_maintenance_window(production_sizes, monkeypatch, capsys):
    with old_database(PRODUCTION) as (url, _schema):
        monkeypatch.setattr(settings, "database_url", url)
        monkeypatch.setattr(upgrade_db, "release_id", lambda: None)
        monkeypatch.setattr(upgrade_db.signal, "signal", lambda *args: None)
        monkeypatch.delenv("FUSE_ALLOW_BLOCKING_DDL", raising=False)
        monkeypatch.delenv("FUSE_BLOCKING_DDL_MAX_MB", raising=False)
        assert upgrade_db.main([]) == upgrade_db.EXIT_REFUSED == 78
        assert "REFUSED: chat_threads is 746 MB and this change cannot run online" in capsys.readouterr().out
        assert _steps(url)[COMPRESSION] == "pending"


def test_production_pre_is_additive_and_only_compression_blocks_large_tables(production_sizes, capsys):
    with old_database(PRODUCTION) as (url, schema):
        executed, blocking = [], []
        assert upgrade(url, "pre", executed=executed, blocking=blocking) == 0
        assert _steps(url) == {s.id: "pending" if s.id == COMPRESSION else "found" for s in upgrades.STEPS}
        changes = [s for s in executed if not s.startswith(("INSERT INTO schema_meta", "SET "))]
        # Additions only: new columns, new indexes, and new tables.
        assert changes and all(s.startswith("CREATE TABLE") or s.startswith("ALTER TABLE")
                               and (" ADD COLUMN " in s or " ADD KEY " in s) for s in changes), changes
        # users has a hashed unique key, so even ADD COLUMN pauses its writes: fine while it is small.
        assert not set(blocking) & set(LARGE), blocking
        assert "phase C" not in capsys.readouterr().out

        executed, blocking = [], []
        assert upgrade(url, env={"FUSE_ALLOW_BLOCKING_DDL": "1"}, executed=executed, blocking=blocking) == 0
        assert blocking == ["chat_threads", "chat_runs"]
        changes = [s for s in executed if not s.startswith("INSERT INTO schema_meta")]
        # Phase A already added display_legs compressed; don't modify it again.
        assert [s.count("LONGTEXT COMPRESSED") for s in changes] == [2, 3]
        assert "display_legs" not in changes[1]
        assert _steps(url)[COMPRESSION] == "done"
        assert_matches_schema_sql(schema)


def test_compression_preserves_chat_json_and_generated_columns():
    with old_database(PRODUCTION) as (url, schema):
        run(url, "ALTER TABLE chat_runs ADD COLUMN display_legs LONGTEXT DEFAULT NULL")
        seed(url, "users", id=1, email="a@example.invalid")
        messages = json.dumps([{"content": "hello" * 1000}])
        seed(url, "chat_threads", id=1, user_id=1, messages=messages, retained_history='{"revision":1}')
        request = '{"agent":{"background":1}}'
        seed(url, "chat_runs", id="run1", user_id=1, thread_id=1, parent_run_id="parent", status="completed",
             request=request, message=messages, provider_base='["a"]', provider_tail='["b"]', display_legs='[1]')
        assert upgrade(url) == 0
        assert_matches_schema_sql(schema)
        assert _query(url, "SELECT messages, retained_history, j.content FROM chat_threads "
                           "CROSS JOIN JSON_TABLE(messages, '$[*]' COLUMNS(content LONGTEXT PATH '$.content')) AS j") == \
            ((messages, '{"revision":1}', "hello" * 1000),)
        row = _query(url, "SELECT request, message, provider_base, display_legs, provider_messages, wake_pending, "
                          "message_digest, MD5(message), request_digest, MD5(request) FROM chat_runs")[0]
        assert row[:6] == (request, messages, '["a"]', '[1]', '["a","b"]', 1)
        assert row[6] == row[7] and row[8] == row[9]


def test_plan_changes_nothing(capsys):
    with old_database(PRODUCTION) as (url, schema):
        before = structure(schema)
        assert upgrade(url, "plan") == 0
        out = capsys.readouterr().out
        assert "plan (read-only" in out and out.count("would run") == 1
        assert f"step {COMPRESSION}: would run" in out
        assert structure(schema) == before
        assert _steps(url) == {}


def test_plan_lists_each_index_once_including_those_waiting_for_a_step(capsys):
    with old_database("2026-10-14") as (url, schema):
        assert upgrade(url, "plan") == 0
        out = capsys.readouterr().out
        assert out.count("ADD KEY `artifacts_public_id_lookup`") == 1
        assert out.count("ADD KEY `chat_runs_wake`") == 1
        assert _steps(url) == {}


def test_the_pre_phase_only_adds_and_still_lets_boot_fill_what_it_added():
    with old_database("2026-11-14") as (url, schema):
        seed(url, "artifacts", public_id="pub1", user_id=1, visibility="public")
        assert upgrade(url, "pre") == 0
        # The column came in the pre phase; the step that fills it was decided before.
        assert _steps(url)["2026-11-18-viewed-at"] == "pending"
        assert _query(url, "SELECT viewed_at FROM artifacts") == (("",),)
        assert upgrade(url) == 0
        assert _query(url, "SELECT viewed_at FROM artifacts")[0][0] != ""
        assert_matches_schema_sql(schema)


def test_the_previous_release_still_runs_on_the_upgraded_schema():
    old_text = (SNAPSHOTS / f"{PRODUCTION}.sql").read_text(encoding="utf-8")
    old = check_schema.expected_schema(old_text)
    with old_database(PRODUCTION) as (url, schema):
        assert upgrade(url) == 0
        live = structure(schema)
        assert check_schema.missing({t: s["columns"] for t, s in old.items()},
                                    {t: set(s["columns"]) for t, s in live.items()}) == []
        # Every table takes a row written with only the columns the old code knows.
        for table in old:
            seed(url, table, **({"key": "rollback-probe"} if table == "schema_meta" else {}))


def test_cleanups_wait_for_a_healthy_release_that_no_longer_uses_them():
    with old_database("2026-10-14") as (url, _schema):
        assert upgrade(url, release="b" * 40) == 0
        tables = {t for t, in _query(url, "SHOW TABLES")}
        assert {"bug_reports", "usage_hourly"} <= tables  # nothing recorded healthy yet
        health = upgrade_db.mark_healthy({}, "b" * 40, upgrades.GENERATION, "2026-12-06T00:00:00Z")
        run(url, f"INSERT INTO schema_meta(`key`, value) VALUES ('{upgrade_db.HEALTH_KEY}', '{json.dumps(health)}')")
        assert upgrade(url, release="b" * 40) == 0  # a restart of the same release: rollback target unknown
        assert {"bug_reports", "usage_hourly"} <= {t for t, in _query(url, "SHOW TABLES")}
        assert upgrade(url, release="c" * 40) == 0  # the next release: rollback restarts b, which is clean
        tables = {t for t, in _query(url, "SHOW TABLES")}
        assert not {"bug_reports", "usage_hourly"} & tables
        keys = {k for k, in _query(url, "SELECT index_name FROM information_schema.statistics WHERE "
                                        "table_schema=DATABASE() AND table_name='chat_permission_grants'")}
        assert "sqlite_autoindex_chat_permission_grants_1" not in keys


def test_rollback_target_and_health_records():
    assert upgrade_db.rollback_target({}, "a") is None
    assert upgrade_db.rollback_target({"current": {"release": "a", "gen": 1}}, None) is None
    h = upgrade_db.mark_healthy({}, "a", 1, "t1")
    assert upgrade_db.rollback_target(h, "a") is None
    assert upgrade_db.rollback_target(h, "b") == 1
    h = upgrade_db.mark_healthy(h, "b", 2, "t2")
    assert h["previous"]["release"] == "a" and upgrade_db.rollback_target(h, "b") == 1
    assert upgrade_db.mark_healthy(h, "b", 2, "t3")["previous"]["release"] == "a"
    late = upgrades.Cleanup("x", 2, None, None)
    assert upgrade_db.eligible_cleanups([late], h, "b", set()) == []
    assert upgrade_db.eligible_cleanups([late], h, "c", set()) == [late]
    assert upgrade_db.eligible_cleanups([late], h, "c", {"x"}) == []


def test_an_empty_database_gets_schema_sql_and_every_step_counts_as_in_place():
    with scratch_schema() as (url, schema):
        assert upgrade(url) == 0
        with admin() as conn:
            assert show_create(conn, schema) == {t: s["create"] for t, s in EXPECTED.items()}
        assert set(_steps(url).values()) == {"found"} and len(_steps(url)) == len(upgrades.STEPS)


def test_a_first_install_that_stopped_midway_is_finished():
    meta = EXPECTED["schema_meta"]["create"]
    with scratch_schema(meta, EXPECTED["users"]["create"]) as (url, schema):
        run(url, f"INSERT INTO schema_meta(`key`, value) VALUES ('{init_db.IN_PROGRESS}', '1')")
        assert upgrade(url) == 0
        with admin() as conn:
            assert set(show_create(conn, schema)) == set(EXPECTED)
        assert not _query(url, f"SELECT 1 FROM schema_meta WHERE `key`='{init_db.IN_PROGRESS}'")


def test_a_foreign_database_is_refused():
    with scratch_schema("CREATE TABLE other (id INT PRIMARY KEY)") as (url, _schema):
        with pytest.raises(upgrade_db.Refused, match="not a Fuse schema"):
            upgrade(url)


def test_another_upgrade_holding_the_lock_makes_it_busy(monkeypatch):
    with old_database(PRODUCTION) as (url, schema):
        holder = _raw_connect(urlsplit(url))
        try:
            with holder.cursor() as cur:
                cur.execute("SELECT GET_LOCK(%s, 0)", (f"fuse_upgrade:{schema}",))
            with pytest.raises(upgrade_db.Busy):
                upgrade(url, lock_timeout=0)
            monkeypatch.setattr(settings, "database_url", url)
            monkeypatch.setattr(upgrade_db, "run", lambda *a, **k: (_ for _ in ()).throw(upgrade_db.Busy("held")))
            assert upgrade_db.main([]) == upgrade_db.EXIT_BUSY
        finally:
            holder.close()


def test_a_mariadb_older_than_10_5_is_refused(monkeypatch):
    real = upgrade_db.Database.query

    def query(self, sql, args=None, conn=None):
        return (("10.4.32-MariaDB",),) if sql == "SELECT VERSION()" else real(self, sql, args, conn)

    monkeypatch.setattr(upgrade_db.Database, "query", query)
    with scratch_schema() as (url, _schema):
        with pytest.raises(upgrade_db.Refused, match="MariaDB 10.5"):
            upgrade(url)


def test_a_change_that_would_block_a_large_table_is_refused_unless_allowed(production_sizes):
    # Before 2026-11-20 chat_runs had no stored digests: adding them rebuilds the table.
    with old_database("2026-11-14") as (url, schema):
        with pytest.raises(upgrade_db.Refused, match=r"(chat_runs|chat_threads) is \d+ MB and this change cannot run online"):
            upgrade(url)
        assert upgrade(url, env={"FUSE_ALLOW_BLOCKING_DDL": "1"}) == 0
        assert_matches_schema_sql(schema)


def test_a_dropped_not_null_column_gets_a_default_so_inserts_keep_working():
    with old_database(PRODUCTION) as (url, _schema):
        run(url, "ALTER TABLE users ADD COLUMN retired_flag BIGINT NOT NULL")
        assert upgrade(url) == 0
        seed(url, "users", email="b@example.invalid")
        assert _query(url, "SELECT retired_flag FROM users WHERE email='b@example.invalid'") == ((0,),)
