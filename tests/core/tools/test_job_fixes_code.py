"""Batch gating when validation refuses a mutation before the tool runner."""
import asyncio
import json

import pytest

from app import code_mode
from tests.core.tools.test_code_mode import Runner, value_of


@pytest.mark.parametrize("bad, why, bound", [
    ('write_file({host: [" BOX "], path: "a"})', "needs content", "elsewhere"),
    ('write_file("a")', "takes one argument object", "box"),
    ('write_file({path: "a", content: "x".repeat(400001), host: "box"})', "arguments are over", "elsewhere"),
    ('write_file({path: "a", content: "x".repeat(400001)})', "arguments are over", "box"),
    ('run_terminal_command({command: "check", dir: "src"})', "has no argument dir", "box"),
])
def test_refused_change_holds_only_same_batch_and_host(bad, why, bound):
    runner = Runner()
    code = """
const r = await Promise.allSettled([
    %s,
    write_file({path: 'held', content: 'a', host: 'box'}),
    read_file('read'),
    write_file({path: 'other', content: 'b', host: 'elsewhere'})]);
await write_file({path: 'retry', content: 'c', host: 'box'});
return r.map(x => x.reason?.message || 'ran');""" % bad
    text, trace = asyncio.run(code_mode.run(json.dumps({"code": code, "description": "Check the batch"}),
                                            call=runner, bound=bound))
    assert trace["status"] == "done", text
    refused, held, read, other = json.loads(value_of(text))
    assert why in refused and held.startswith("Not run: ")
    assert read == other == "ran"
    assert sorted(args["path"] for _, args in runner.calls) == ["other", "read", "retry"]
