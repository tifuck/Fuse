"""Wire round trips and integrity checks, using the in-memory connector."""
import asyncio
import hashlib
import json

import pytest

from app import agent_hub, db, workspace
from tests.core.tools.test_file_tools import call, put, raw_read


def current(monkeypatch):
    monkeypatch.setattr(agent_hub, "connector_version", lambda uid, hid: "1.19.0")


def test_text_continuation_carries_byte_position_and_version(agent_host, monkeypatch):
    current(monkeypatch)
    first = "hello\r\nπ\n"
    seen = []

    def read(args):
        seen.append(args)
        end = bool(args.get("cursor"))
        text = "end" if end else first
        return {"ok": True, "out": json.dumps({"identity": "v1", "cursor": len((first + ("end" if end else "")).encode()),
                                              "text": text, "eof": end})}

    agent_host.connector.overrides["read"] = read
    assert raw_read(agent_host, path="file", limit=3)[0] == first + "end"
    assert len(seen) == 2 and seen[0]["page"] and "cursor" not in seen[0]
    assert seen[1]["cursor"] == len(first.encode()) and seen[1]["identity"] == "v1" and seen[1]["limit"] == 1
    seen.clear()
    assert "offset=3" in call(agent_host, "read_file", path="file", limit=2)[0]
    assert len(seen) == 1


@pytest.mark.parametrize("bad", [{"cursor": 0}, {"identity": "different"}, {"text": "", "eof": False}])
def test_inconsistent_page_is_not_combined_with_earlier_text(agent_host, monkeypatch, bad):
    current(monkeypatch)

    def read(args):
        page = {"identity": "v1", "cursor": 2, "text": "a\n", "eof": False}
        if "cursor" in args:
            page.update({"cursor": 4, "eof": True, **bad})
        return {"ok": True, "out": json.dumps(page)}

    agent_host.connector.overrides["read"] = read
    _, rec = raw_read(agent_host, path="file")
    assert rec["status"] == "error" and len(agent_host.connector.calls) == 2


def test_legacy_raw_pages_keep_the_smaller_limit(agent_host):
    text = ("x" * 99 + "\n") * 3200
    put(agent_host, "long", text)
    assert raw_read(agent_host, path="long")[0] == text
    limits = [args["limit"] for op, args in agent_host.connector.calls if op == "read"]
    assert limits[:3] == [2000, 1000, 500] and set(limits[3:]) == {500}


def test_mutations_use_the_writers_receipt_without_a_shell_or_reread(agent_host, monkeypatch):
    current(monkeypatch)
    agent_host.connector.overrides.update(
        write={"ok": True, "out": json.dumps({"existed": True, "old_size": 100})},
        replace={"ok": True, "out": json.dumps({"count": 1, "sample": "a\nnew\nb\n"})},
    )
    assert "was 100 bytes" in call(agent_host, "write_file", path="file", content="abc")[0]
    assert "2: new" in call(agent_host, "search_replace", path="file", old_string="old", new_string="new")[0]
    assert [(op, args["receipt"]) for op, args in agent_host.connector.calls] == [("write", True), ("replace", True)]


@pytest.mark.parametrize('version', ['1.19.0', '1.20.0'])
@pytest.mark.parametrize('op, body, end', [('write', '', 0), ('replace', 'é\r\nold\r\n', 1)])
def test_replace_lines_checks_the_version_at_the_connector(agent_host, monkeypatch, version, op, body, end):
    from tests.core.tools.test_code_mode import one_round

    monkeypatch.setattr(agent_hub, 'connector_version', lambda uid, hid: version)
    path = put(agent_host, 'file', body)
    page = dict(text=body, identity='v1', cursor=len(body.encode()), eof=True)
    agent_host.connector.overrides['read'] = {'ok': True, 'out': json.dumps(page)}

    def concurrent_edit(args):
        put(agent_host, 'file', 'other\n' + body)
        if args.get('expected_sha256') != hashlib.sha256(agent_host.fs.read(path)).hexdigest():
            return {'ok': False, 'error': 'file changed during edit; read it again'}
        raise AssertionError('accepted stale edit')

    agent_host.connector.overrides[op] = concurrent_edit
    text, _, _ = one_round(agent_host, f"await replaceLines('file', 1, {end}, 'new')")
    if version == '1.19.0':
        assert 'needs connector 1.20.0' in text and 'changed between' not in text
        assert [name for name, _ in agent_host.connector.calls] == ['exec', 'read', 'exec']
        assert agent_host.fs.read(path) == body.encode()
    else:
        assert 'changed on disk' in text
        assert [name for name, _ in agent_host.connector.calls] == ['exec', 'read', 'exec', op]
        assert agent_host.connector.calls[-1][1]['expected_sha256'] == hashlib.sha256(body.encode()).hexdigest()
        assert agent_host.fs.read(path) == ('other\n' + body).encode()


def test_binary_reads_overlap_after_probing_and_keep_order(agent_host, monkeypatch):
    current(monkeypatch)
    chunk = workspace._BINARY_CHUNK
    text = "a" * chunk + "b" * chunk + "c" * 19
    path = put(agent_host, "doc", text)
    original = agent_host.connector.op_read_binary
    later = asyncio.Event()

    async def read(args, callback):
        if args["offset"] == chunk:
            await asyncio.wait_for(later.wait(), 2)
        if args["offset"] == 2 * chunk:
            later.set()
        return await original(args, callback)

    monkeypatch.setattr(agent_host.connector, "op_read_binary", read)
    assert asyncio.run(workspace._image_read(agent_host.uid, agent_host.host_id, "pc", path, {}, text_only=True)) == text


def test_instruction_probe_checks_all_names_in_one_request(agent_host):
    put(agent_host, "CLAUDE.md", "last")
    put(agent_host, "agent.md", "first")
    chosen = asyncio.run(workspace._probe_instruction_names(agent_host.uid, agent_host.host_id, agent_host.root, False))
    assert chosen == "agent.md"
    assert [op for op, _ in agent_host.connector.calls] == ["exec"]


def test_env_scan_reuses_one_host_row_and_preserves_file_order(agent_host, monkeypatch):
    reads = []
    original = db.fetchone

    def fetch(sql, args=()):
        if "FROM user_hosts" in sql:
            reads.append(sql)
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()
        return original(sql, args)

    monkeypatch.setattr(db, "fetchone", fetch)
    names = [f"sub{i}/.env" for i in range(5)]
    for name in names:
        put(agent_host, name, name)
    _, result = asyncio.run(workspace.read_env_files(agent_host.uid, agent_host.host_id, agent_host.root,
                                                     pick=None, depth=1, max_chars=100, known=names))
    assert result == [(n, n) for n in names] and len(reads) == 1


def test_paged_read_keeps_enoent_and_enotdir_distinct_from_is_a_directory(agent_host, monkeypatch):
    from tests.core.tools.test_code_mode import one_round

    current(monkeypatch)
    errors = {
        f"{agent_host.root}/missing": "No such file or directory",
        f"{agent_host.root}/file/child": "Not a directory",
        f"{agent_host.root}/folder": "Is a directory",
    }
    agent_host.connector.overrides["read"] = lambda args: {
        "ok": False, "exit": 1, "out": "", "err": "", "error": errors[args["path"]],
    }
    miss_text, miss_rec = raw_read(agent_host, path="missing")
    assert miss_rec["status"] == "error" and "No such file or directory" in miss_text and "use list_dir" not in miss_text
    notdir_text, notdir_rec = raw_read(agent_host, path="file/child")
    assert notdir_rec["status"] == "error" and "Not a directory" in notdir_text and "use list_dir" not in notdir_text
    dir_text, dir_rec = raw_read(agent_host, path="folder")
    assert dir_rec["status"] == "error" and "path is a directory; use list_dir to list it" in dir_text

    text, _, _ = one_round(
        agent_host,
        'JSON.stringify([await file("missing").exists(), await file("folder").exists()])',
    )
    assert text.startswith("[false,true]")
