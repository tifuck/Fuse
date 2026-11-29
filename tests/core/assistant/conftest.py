"""Assistant-area fixtures: a fixture avatar catalog (the real one,
static/assistant/avatar/catalog.json, belongs to the avatar slice) and the
assistant_profiles table, which the source schema lacks until its migration
is applied there."""
import pytest

from app import assistant_avatar, db
from app.config import ROOT
from scripts import init_db

MIGRATION = ROOT / "scripts" / "sql" / "2026-11-29-assistant.sql"
_EXISTS = "SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='assistant_profiles'"

CATALOG = {
    "v": 1,
    "styles": ["dot", "cube", "bit", "bitpunk", "punk", "ansi", "typeset", "unicode"],
    "animals": [{"id": "cat"}, {"id": "fox"}, {"id": "frog"}, {"id": "ghost"}, {"id": "robot"}],
    "palettes": [{"id": "mint"}, {"id": "sunset"}, {"id": "custom"}],
    "accessories": ["none", "beanie", "crown"],
    "motions": ["lively", "calm", "still"],
    "favorites": {"animals": ["ghost", "frog", "cat"], "styles": ["dot", "bit", "cube"]},
    "names": ["Pip", "Mochi", "Biscuit", "Juniper"],
}


@pytest.fixture(autouse=True)
def catalog(monkeypatch):
    monkeypatch.setattr(assistant_avatar, "catalog", lambda: CATALOG)
    return CATALOG


@pytest.fixture(scope="session")
def _assistant_table(_core_schema):
    """Until the migration reaches the source schema, apply it (idempotent) to
    this worker's schema for the session and remove it afterwards."""
    with db.tx() as conn:
        created = not conn.native(_EXISTS).fetchone()
        if created:
            for statement in init_db.statements(MIGRATION.read_text(encoding="utf-8")):
                conn.native(statement)
    yield
    if created:
        with db.tx() as conn:
            conn.native("DROP TABLE IF EXISTS assistant_profiles")


@pytest.fixture
def adb(fresh_db, _assistant_table):
    return fresh_db


@pytest.fixture
def web(adb):
    from tests.core.auth._support import web_client

    with web_client() as client:
        yield client
