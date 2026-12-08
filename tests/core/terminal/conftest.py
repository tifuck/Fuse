import pytest

from app import agent_hub, ssh_pool, terminal
from tests.core.terminal._support import FakePty


@pytest.fixture(autouse=True)
def terminals(fresh_db):
    """An empty registry over a schema with terminal_sessions."""
    terminal._sessions.clear()
    yield
    terminal._sessions.clear()
    agent_hub._ptys.clear()
    agent_hub._orphan_cancels.clear()


@pytest.fixture
def ssh_ptys(monkeypatch):
    """ssh_pool.open_pty answers with FakePty channels, kept in this list."""
    made: list[FakePty] = []

    async def open_pty(user_id, host_id, *, cols, rows, command=None):
        made.append(FakePty(cols, rows, command))
        return made[-1]

    monkeypatch.setattr(ssh_pool, "open_pty", open_pty)
    return made
