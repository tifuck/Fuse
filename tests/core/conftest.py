"""Core suite fixtures: one MariaDB schema per test process, emptied per test.

Ask for ``fresh_db`` in any test that touches the database, or ``fresh_db_fk``
for one that needs the real foreign keys (cascades, ON DELETE rules). The schema is a
persistent fuse_fixture_core_* (tests/mariadb_fixture.persistent_database), so
it is rebuilt only after the dev schema changes; between tests every table
is emptied in a few milliseconds. Core tests never use SQLite.
"""
import asyncio
import os
import sqlite3

import pytest

from tests.mariadb_fixture import persistent_database, persistent_schema, reset_tables

# app.main mounts data/desktop-releases at import (runtime data, gitignored).
# The tree is read-only in the sandbox: scripts/test.sh creates it before the
# run starts.
from app.config import ROOT

if not (ROOT / "data" / "desktop-releases").is_dir():
    raise RuntimeError("data/desktop-releases is missing: run tests through scripts/test.sh, which creates it")


@pytest.fixture(autouse=True, scope="session")
def _no_sqlite():
    def refuse(*_args, **_kwargs):
        raise RuntimeError("core tests run on MariaDB: use the fresh_db fixture, not SQLite")

    real = sqlite3.connect
    sqlite3.connect = refuse
    yield
    sqlite3.connect = real


@pytest.fixture(autouse=True, scope="session")
def _cheap_password_hashes():
    """A real password hash costs ~300 ms of CPU, paid at every sign-up and
    sign-in: tests hash with cheap params. tests/core/auth/test_crypto.py
    checks the real ones."""
    from app import crypto

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(crypto, "PASSWORD_SCRYPT", (2**10, 8, 1))
        yield


@pytest.fixture(autouse=True)
def _no_board_timers(monkeypatch):
    """assistant.board goes out on a timer thread that would fire after its
    test, into the next test's schema; tests of the board event patch
    _schedule themselves."""
    from app import assistant_brain

    monkeypatch.setattr(assistant_brain, "_schedule", lambda delay, fn: None)
    assistant_brain._board_pending.clear()
    assistant_brain._board_last.clear()
    assistant_brain._profiles.clear()


@pytest.fixture(autouse=True)
def _kernels_end_with_their_loop(monkeypatch):
    """run_code kernels belong to the loop that started them: a test's
    asyncio.run ends them before the loop closes (code_mode.close_kernels)."""
    from app import code_mode

    real = asyncio.run

    def run(main, **kwargs):
        async def body():
            try:
                return await main
            finally:
                await code_mode.close_kernels()

        return real(body(), **kwargs)

    monkeypatch.setattr(asyncio, "run", run)


@pytest.fixture(scope="session")
def _core_schema():
    from app import db

    db._conn = None
    with persistent_database(slot=os.environ.get("PYTEST_XDIST_WORKER", "main")) as schema:
        yield schema


@pytest.fixture
def fresh_db(_core_schema):
    """The attached core schema, empty, with process caches tied to it cleared."""
    from app import chat_runs, chat_store, chat_titles, context_meter, notices

    notices.flush()  # a notice queued by the last test must not land in this one
    reset_tables()
    context_meter.forget_stored()  # stored windows belong to the tables just emptied
    chat_store.invalidate_committed_cursors()
    chat_titles._due.clear()
    chat_titles._inflight.clear()
    chat_runs._stopping = False
    yield _core_schema


@pytest.fixture(scope="session")
def _core_fk_schema(_core_schema):
    """A second persistent schema carrying every foreign key of the source."""
    slot = os.environ.get("PYTEST_XDIST_WORKER", "main") + "_fk"
    with persistent_schema(slot, foreign_keys=True) as (url, schema):
        yield url, schema


@pytest.fixture
def fresh_db_fk(_core_fk_schema):
    """Like fresh_db, on a schema with real foreign keys: inserts need their
    parent rows, and deletes cascade as in production."""
    from app import chat_runs, chat_store, chat_titles, db
    from app.config import settings
    from app.mysql_compat import connect

    url, schema = _core_fk_schema
    # A pool opens all its connections at once: one per test, not per worker,
    # so workers that ran a cascade test do not each keep it open beside the
    # main pool (the dev instance shares the server's max_connections).
    pool = connect(url, max_connections=4)
    saved = db._conn, settings.database_url
    db._conn, settings.database_url = pool, url
    try:
        reset_tables()
        chat_store.invalidate_committed_cursors()
        chat_titles._due.clear()
        chat_titles._inflight.clear()
        chat_runs._stopping = False
        yield schema
    finally:
        chat_store.invalidate_committed_cursors()
        db._conn, settings.database_url = saved
        pool.close()
