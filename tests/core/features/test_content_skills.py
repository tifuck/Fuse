"""Reads and competing writes wait until a failed skill swap has rolled back."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import skills
from app.skill_install import content_hash, skill_dir
from tests.core.helpers import quick_user, wait_until

from .test_skills import install, md


@pytest.mark.parametrize("operation", ["delete", "replace", "create", "read"])
def test_a_failed_install_cannot_undo_a_concurrent_change(fresh_db, skills_dir, monkeypatch, operation):
    uid = quick_user()
    if operation != "create":
        install(uid, files={"helper.py": b"approved"})
    swapped, waiting, release = threading.Event(), threading.Event(), threading.Event()
    upsert, lock_for = skills._upsert, skills._skill_lock

    def fail_once(*args, **kwargs):
        if not swapped.is_set():
            swapped.set()
            assert release.wait(5)
            raise RuntimeError("row write failed")
        return upsert(*args, **kwargs)

    def observe(user, slug):
        lock = lock_for(user, slug)
        if lock.locked():
            waiting.set()
        return lock

    monkeypatch.setattr(skills, "_upsert", fail_once)
    monkeypatch.setattr(skills, "_skill_lock", observe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(install, uid, files={"helper.py": b"uncommitted"})
        try:
            assert swapped.wait(5)
            if operation == "delete":
                second = pool.submit(skills.delete_skill, uid, "demo")
            elif operation == "read":
                second = pool.submit(skills.script_bundle, uid, "demo")
            else:
                second = pool.submit(install, uid, body="Winner.", replace=operation != "create")
            wait_until(lambda: waiting.is_set() or second.done())
            assert waiting.is_set() and not second.done()
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="row write failed"):
            first.result()
        result = second.result()

    path = skill_dir(uid, "demo")
    row = skills.get_row(uid, "demo")
    if operation == "delete":
        assert row is None and not path.exists()
    elif operation == "read":
        assert result[1] == {"helper.py": b"approved"}
    else:
        assert (path / "SKILL.md").read_bytes() == md(body="Winner.").encode()
        assert row["content_hash"] == content_hash({"SKILL.md": md(body="Winner.").encode()})
