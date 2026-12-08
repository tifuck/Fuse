"""Assistant-area fixtures: a fixture avatar catalog (the real one,
static/assistant/avatar/catalog.json, belongs to the avatar slice)."""
import pytest

from app import assistant_avatar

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


@pytest.fixture
def adb(fresh_db):
    return fresh_db


@pytest.fixture
def web(adb):
    from tests.core.auth._support import web_client

    with web_client() as client:
        yield client
