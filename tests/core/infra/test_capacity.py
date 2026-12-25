import asyncio
from pathlib import Path

import pytest

from app import code_mode
from scripts import launch_settings


@pytest.mark.parametrize('limits, expected', [
    ((1024, 524288), (4096, 9216)),
    ((1024, 1024), (256, 0)),
    ((65536, 65536), (4096, 0)),
])
def test_concurrency_and_descriptors_share_a_budget(monkeypatch, limits, expected):
    monkeypatch.setattr(launch_settings.resource, 'getrlimit', lambda _: limits)
    assert launch_settings._socket_budget(4096) == expected


def test_kernel_budget_uses_container_memory_not_host_ram(monkeypatch):
    files = {'meminfo': 'MemTotal: 8388608 kB\nMemAvailable: 2097152 kB\n'}

    def read(path):
        if path.name not in files:
            raise FileNotFoundError
        return files[path.name]

    monkeypatch.setattr(code_mode.os, 'sysconf', lambda key: 4096 if key == 'SC_PAGE_SIZE' else 32 << 20)
    monkeypatch.setattr(Path, 'read_text', read)
    assert code_mode._memory_bytes() == (8 << 30, 2 << 30)
    files.update({'memory.max': str(4 << 30), 'memory.current': str(4 << 30),
                  'memory.stat': f'inactive_file {1 << 30}\n'})
    assert code_mode._memory_bytes() == (4 << 30, 1 << 30)


def test_kernel_refuses_a_new_process_under_memory_pressure(monkeypatch):
    monkeypatch.setattr(code_mode, '_memory_bytes', lambda: (8 << 30, 512 << 20))
    monkeypatch.setattr(code_mode, '_pool', {})
    monkeypatch.setattr(code_mode._Kernel, 'start', lambda self: pytest.fail('worker started'))
    kernel, lost, error = asyncio.run(code_mode._kernel((1, 2, '')))
    assert kernel is None and error['kind'] == 'busy' and not code_mode._pool


@pytest.mark.parametrize('headers', [[], [(b'content-length', b'6')]])
def test_upload_budget_covers_chunked_and_known_lengths_and_releases_on_cancel(headers):
    from app.security import MaxBodyMiddleware

    async def go():
        entered = asyncio.Event()
        sent = []

        async def receive():
            return {'type': 'http.request', 'body': b'123456'}

        async def send(message):
            sent.append(message)

        async def app(scope, replay, send):
            assert (await replay())['body'] == b'123456'
            assert not entered.is_set()
            entered.set()
            await asyncio.Future()

        mw = MaxBodyMiddleware(app)
        mw.BUFFER_BUDGET = 10
        scope = {'type': 'http', 'method': 'POST', 'headers': headers}
        first = asyncio.create_task(mw(scope, receive, send))
        await asyncio.wait_for(entered.wait(), 1)
        await mw(scope, receive, send)
        assert sent[0]['status'] == 503 and mw.buffered == 6
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not mw.buffered

    asyncio.run(go())


def test_db_pressure_sheds_new_work_but_leaves_health_and_cancel(monkeypatch):
    from app import db, main, mysql_compat
    from tests.core.infra.test_pool import _Raw

    monkeypatch.setattr(mysql_compat, '_raw_connect', lambda parsed: _Raw())
    pool = mysql_compat.Pool(None, 12)
    monkeypatch.setattr(db, '_conn', pool)
    held = [pool.checkout(timeout=0) for _ in range(9)]
    assert db.saturated()
    probe = pool.checkout(timeout=0, health=True)
    assert probe not in held
    pool.release(probe)

    async def go():
        accepted, sent = [], []

        async def app(scope, receive, send):
            accepted.append(scope['path'])

        async def send(message):
            sent.append(message)

        edge = main.DatabaseAdmission(app)
        for path, method in [('/v1/health', 'GET'), ('/chat/runs/r/cancel', 'POST'), ('/v1/chat/completions', 'POST')]:
            await edge({'type': 'http', 'path': path, 'method': method}, None, send)
        assert accepted == ['/v1/health', '/chat/runs/r/cancel']
        assert sent[0]['status'] == 503
        for conn in held:
            pool.release(conn)
        assert not db.saturated()
        await edge({'type': 'http', 'path': '/usage.json', 'method': 'GET'}, None, send)
        assert accepted[-1] == '/usage.json' and edge.readers == 0

    asyncio.run(go())
    pool.close()
