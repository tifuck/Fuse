"""Backups see a scripted dump process, never a database or shell."""
import gzip
import hashlib
import io
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import backup_mariadb as backups


@pytest.fixture
def dump(monkeypatch):
    proc = Mock(stdout=io.BytesIO(b"fake dump"), stderr=io.BytesIO())
    proc.wait.return_value = proc.poll.return_value = 0
    fake = SimpleNamespace(Popen=Mock(return_value=proc), PIPE=-1)
    monkeypatch.setattr(backups, "subprocess", fake)
    monkeypatch.setattr(backups.settings, "database_url", "mysql://demo:example@db.invalid/fuse")
    return fake.Popen


def _previous(root, suffix, mtime):
    path = root / f"fuse-mariadb-20990101T000000Z-{suffix * 32}.sql.gz"
    path.write_bytes(b"old")
    os.utime(path, (mtime, mtime))
    path.with_suffix(".gz.sha256").write_text("old")
    return path


def test_restored_skill_files_must_match_the_database(tmp_path):
    from app.skill_install import content_hash
    from scripts.check_skill_files import verify

    files = {"SKILL.md": b"instructions", "scripts/demo.py": b"original"}
    rows = [(3, "demo", content_hash(files))]
    with pytest.raises(ValueError, match="Missing"):
        verify(tmp_path, rows)
    for name, content in files.items():
        path = tmp_path / "3" / "demo" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    verify(tmp_path, rows)
    (tmp_path / "3/demo/scripts/demo.py").write_bytes(b"different")
    with pytest.raises(ValueError, match="mismatched"):
        verify(tmp_path, rows)


def test_retention_keeps_this_dump_and_last_completed_not_uuid_order(tmp_path, monkeypatch, dump):
    monkeypatch.setenv("FUSE_BACKUP_RETAIN_DB", "2")
    old = _previous(tmp_path, "f", 2_000_000_000)
    newer = _previous(tmp_path, "a", 2_000_000_001)
    unrelated = tmp_path / "fuse-mariadb-manual.sql.gz"
    unrelated.touch()
    target = backups.backup(tmp_path)
    assert gzip.decompress(target.read_bytes()) == b"fake dump"
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    assert target.with_suffix(".gz.sha256").read_text() == f"{digest}  {target.name}\n"
    assert target.stat().st_mode & 0o777 == 0o600
    assert unrelated.exists() and newer.exists() and newer.with_suffix(".gz.sha256").exists()
    assert not old.exists() and not old.with_suffix(".gz.sha256").exists()
    assert "example" not in str(dump.call_args)


def test_overlapping_backup_cannot_dump_or_prune(tmp_path, monkeypatch, dump):
    monkeypatch.setenv("FUSE_BACKUP_RETAIN_DB", "1")
    old = _previous(tmp_path, "f", 2_000_000_000)

    def concurrent(*args, **kwargs):
        dump.side_effect = None
        with pytest.raises(RuntimeError, match="another backup"):
            backups.backup(tmp_path)
        assert old.exists()
        return dump.return_value

    dump.side_effect = concurrent
    target = backups.backup(tmp_path)
    assert dump.call_count == 1 and target.exists() and not old.exists()


def test_failed_dump_never_publishes_or_prunes(tmp_path, monkeypatch, dump):
    monkeypatch.setenv("FUSE_BACKUP_RETAIN_DB", "1")
    _previous(tmp_path, "a", 2_000_000_000)
    before = set(tmp_path.iterdir())
    dump.return_value.wait.return_value = 1
    with pytest.raises(RuntimeError, match="dump failed"):
        backups.backup(tmp_path)
    assert set(tmp_path.iterdir()) == before
