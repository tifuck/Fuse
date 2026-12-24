"""Raw read windows and search contracts on recording transports only."""
import asyncio
import json
import shlex

import pytest

from app import agent_catalog, workspace
from tests.core.tools._support import make_host
from tests.core.tools.test_code_mode import one_round, value_of
from tests.core.tools.test_file_tools import raw_read
from tests.core.tools.test_search_tools import answer, run


@pytest.mark.parametrize("host", ["agent_host", "ssh_host"])
def test_raw_read_fills_the_requested_window_across_short_pages(request, host):
    h = request.getfixturevalue(host)
    window = "".join(str(i) * 24000 + "\r\n" for i in range(4))
    h.fs.write(f"{h.root}/big.txt", "before\n" + window + "after\n")
    text, rec = raw_read(h, path="big.txt", offset=2, limit=4)
    assert rec["status"] == "done" and text == window
    if host == "agent_host":
        assert [(a["offset"], a["limit"]) for op, a in h.connector.calls if op == "read"] == [(2, 4), (2, 2), (4, 2)]


def test_raw_read_byte_fallback_uses_only_the_remaining_lines(agent_host):
    window = "first\n" + "x" * 70000 + "\nlast\n"
    agent_host.fs.write(f"{agent_host.root}/big.txt", window + "after\n")
    text, rec = raw_read(agent_host, path="big.txt", limit=3)
    assert rec["read_fallback"] and text == window


def test_grep_literal_is_escaped_for_both_posix_backends(ssh_host):
    props = agent_catalog.SCHEMAS["grep"]["function"]["parameters"]["properties"]
    assert props["literal"]["type"] == "boolean"
    pattern = r"print( [x].*+?^$|{}\n #&-~"
    escaped = shlex.quote(r"print\( \[x\]\.\*\+\?\^\$\|\{\}\\n #&-~")
    answer(ssh_host, f"./a:1:{pattern}\n")
    text, _, _ = one_round(ssh_host, 'await grep(' + json.dumps({"pattern": pattern, "literal": True}) + ')')
    assert value_of(text) == f"a:1:{pattern}"
    command = ssh_host.shell.asked[-1]
    assert f'-- {escaped} "$TGT"' in command and f"-e {escaped} --" in command


def test_unlisted_argument_names_still_work(ssh_host):
    from app import chat_tools

    grep, search = (s["function"]["parameters"] for s in (agent_catalog.SCHEMAS["grep"], chat_tools.SCHEMAS["web_search"]))
    assert "glob" not in grep["properties"] and "query" not in search["properties"] and search["required"] == ["queries"]
    assert chat_tools.merge_queries({"query": "one"}) == chat_tools.merge_queries({"queries": ["one"]}) == ["one"]
    commands = []
    for key in ("include", "glob"):
        answer(ssh_host, "./a.py:1:x\n")
        run(ssh_host, "grep", pattern="x", **{key: "*.py"})
        commands.append(ssh_host.shell.asked[-1])
    assert commands[0] == commands[1] and "*.py" in commands[0]


def test_grep_defaults_to_regex(ssh_host):
    answer(ssh_host, "./a:1:print\n")
    _, rec = run(ssh_host, "grep", pattern="pr.*t")
    assert "-- 'pr.*t'" in ssh_host.shell.asked[-1] and not rec["truncated"]


@pytest.fixture
def windows_search(agent_host):
    h = agent_host
    host = make_host(h.uid, "win", default_cwd=r"C:\proj", auth_type="agent", agent_os="windows", agent_version="1.9.0")

    def search(name, out, *, raw=True, **args):
        h.connector.overrides[name] = {"ok": True, "out": out}
        text, rec = asyncio.run(workspace.execute(name, json.dumps(args), user_id=h.uid, bound_host_id=host, raw=raw))
        assert rec["status"] == "done", text
        return text, rec, h.connector.calls[-1][1]

    return search


@pytest.mark.parametrize("tool,pattern", [("grep", "match"), ("glob", "*.py")])
def test_windows_search_forwards_ignore_choice(windows_search, tool, pattern):
    for choice in (False, True):
        _, _, req = windows_search(tool, "", pattern=pattern, no_ignore=choice)
        assert req["no_ignore"] is choice


def test_direct_windows_grep_literal_keeps_case_flag_and_original_pattern(windows_search):
    text, rec, req = windows_search("grep", "a:1:PRINT(\n", raw=False, pattern="print(", literal=True, case_insensitive=True)
    assert req["pattern"] == r"(?i)print\(" and rec["pattern"] == "print("
    assert "a:1:PRINT(" in text and not rec["truncated"]


def test_code_grep_reports_the_windows_walk_cap(windows_search):
    hits = "".join(f"a:{i}:hit\n" for i in range(1, 201))
    text, rec, req = windows_search("grep", hits, pattern="hit", max_matches=1000)
    assert req["max_matches"] == 200 and "showing the first 200 matches" in text
    assert "1000" not in text and rec["truncated"]


def test_code_glob_reports_the_windows_walk_cap(windows_search):
    paths = "".join(f"a{i}.py\n" for i in range(400))
    text, rec, _ = windows_search("glob", paths, pattern="*.py")
    assert "showing the first 400 paths" in text and rec["truncated"]


def test_grep_reports_clipped_lines(ssh_host):
    answer(ssh_host, "./a:1:" + "x" * 600 + "\n")
    text, rec = run(ssh_host, "grep", pattern="x")
    assert "line clipped" in text and rec["truncated"]


def test_glob_reports_output_clipping_before_the_path_cap(ssh_host):
    answer(ssh_host, "".join(f"./{'x' * 100}{i}.py\n" for i in range(220)))
    text, rec = run(ssh_host, "glob", pattern="*.py")
    assert "output clipped" in text and rec["truncated"]
