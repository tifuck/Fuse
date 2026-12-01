"""A direct search_replace whose edits list misses on one edit is kept, so the
retry sends only that edit (again). Runs through tool_runner.run_tools with
workspace.execute on the fake SSH host (nothing reaches a real host)."""
import asyncio
import json
import posixpath
import re

from app import workspace
from app.chat_generation import tool_jobs, tool_runner


class _Connected:
    async def is_disconnected(self):
        return False


def one_call(h, user_id, **args):
    async def execute(name, arguments, **kw):
        return await workspace.execute(name, arguments, user_id=h.uid, bound_host_id=h.host_id, bound_cwd=h.root)

    async def go():
        call = {"id": "c0", "type": "function", "function": {"name": "search_replace", "arguments": json.dumps(args)}}
        async for item in tool_runner.run_tools(
                [call], user_id=user_id, allowed_urls=set(), request=_Connected(), completion_i=0, budgets={},
                execute_tool=execute, session={"coding": True, "bound_host_id": h.host_id, "bound_cwd": h.root}):
            if isinstance(item, list):
                return item[0], tool_jobs._tool_messages(item)[1]["content"]

    return asyncio.run(go())


def test_a_missed_edit_is_retried_alone_and_the_rest_are_reused(ssh_host):
    path = ssh_host.fs.write(posixpath.join(ssh_host.root, "k.txt"), "a\nb\nc\n")
    edits = [{"old_string": "a", "new_string": "A"}, {"old_string": "x", "new_string": "B"},
             {"old_string": "c", "new_string": "C"}]

    job, text = one_call(ssh_host, ssh_host.uid, path="k.txt", edits=edits)
    assert job.trace["status"] == "error" and "edit 2 of 3" in text
    kept = re.search(r"kept as (e[0-9a-f]+)", text).group(1)
    assert ssh_host.fs.read(path) == b"a\nb\nc\n"

    # The id is this user's alone.
    job, text = one_call(ssh_host, ssh_host.uid + 1, path="k.txt", again=kept, old_string="b", new_string="B")
    assert job.trace["status"] == "error" and "No edits are kept" in text

    job, text = one_call(ssh_host, ssh_host.uid, path="k.txt", again=kept, old_string="b", new_string="B")
    assert job.trace["status"] == "done"
    assert ssh_host.fs.read(path) == b"A\nB\nC\n"


def test_again_alone_drops_the_missed_edit(ssh_host):
    path = ssh_host.fs.write(posixpath.join(ssh_host.root, "d.txt"), "a\nc\n")
    job, text = one_call(ssh_host, ssh_host.uid, path="d.txt", edits=[
        {"old_string": "a", "new_string": "A"}, {"old_string": "gone", "new_string": "G"}])
    kept = re.search(r"kept as (e[0-9a-f]+)", text).group(1)

    job, _ = one_call(ssh_host, ssh_host.uid, path="d.txt", again=kept)
    assert job.trace["status"] == "done"
    assert ssh_host.fs.read(path) == b"A\nc\n"
