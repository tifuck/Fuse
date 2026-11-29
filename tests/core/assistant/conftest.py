"""Assistant-area fixtures: a fixture avatar catalog (the real one,
static/assistant/avatar/catalog.json, belongs to the avatar slice) and the
assistant tables, which the source schema lacks until their migrations are
applied there."""
import pytest

from app import assistant_avatar, db
from app.config import ROOT
from scripts import init_db

# The table each migration is checked by, its file, and the tables it makes.
MIGRATIONS = [
    ("assistant_profiles", ROOT / "scripts" / "sql" / "2026-11-29-assistant.sql", ["assistant_profiles"]),
    ("assistant_messages", ROOT / "scripts" / "sql" / "2026-11-29-assistant-memory.sql",
     ["assistant_messages", "assistant_memory"]),
]
_EXISTS = "SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name=%s"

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
    """Until the migrations reach the source schema, apply them (idempotent) to
    this worker's schema for the session and remove them afterwards."""
    created = []
    with db.tx() as conn:
        for table, path, tables in MIGRATIONS:
            if not conn.native(_EXISTS, (table,)).fetchone():
                created = tables + created
                for statement in init_db.statements(path.read_text(encoding="utf-8")):
                    conn.native(statement)
    yield
    if created:
        with db.tx() as conn:
            for table in created:
                conn.native(f"DROP TABLE IF EXISTS {table}")


@pytest.fixture
def adb(fresh_db, _assistant_table):
    return fresh_db


@pytest.fixture
def web(adb):
    from tests.core.auth._support import web_client

    with web_client() as client:
        yield client
