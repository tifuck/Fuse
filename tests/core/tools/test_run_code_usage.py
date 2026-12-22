from __future__ import annotations

import collections

from scripts.qa.run_code_usage import tally


def _reply(tools: list[dict], ended: str = "2026-11-20T10:00:00Z") -> dict:
    return {"role": "assistant", "model": "m", "endedAt": ended, "tools": tools}


def test_usage_counts_bad_arguments_and_polls_of_a_backgrounded_run():
    moved = {"name": "run_code", "id": "ts_1_0", "status": "done", "job_id": "job1", "calls": 2, "code": "x"}
    bad = {"name": "run_code", "id": "ts_2_0", "status": "error", "kind": "invalid_arguments"}
    poll = {"name": "get_command_output", "id": "ts_3_0", "status": "running", "child_id": "job1",
            "command": "run_code: build"}
    late = {"name": "get_command_output", "id": "ts_9_0", "status": "done", "child_id": "job1",
            "command": "run_code: build"}
    shell = {"name": "get_command_output", "id": "ts_4_0", "status": "done", "child_id": "cmd1", "command": "make"}
    # A later reply's join on the same job is no poll.
    later = {"name": "get_command_output", "id": "ts_1_0", "status": "done", "child_id": "job1",
             "command": "run_code: build"}
    stats, streaks = collections.defaultdict(collections.Counter), collections.defaultdict(int)
    tally([_reply([moved, bad, poll, shell, late]), _reply([later], "2026-11-20T11:00:00Z")],
          "2026-11-01", "9999", stats, streaks)
    c = stats["m"]
    assert (c["code_calls"], c["bad_args"], c["failed"]) == (2, 1, 1)
    assert (c["gco"], c["poll"]) == (3, 1)


def test_usage_counts_copies_and_names_declared_before_the_window():
    def run(code):
        return {"name": "run_code", "id": "ts_1_0", "status": "done", "code": code}

    early = _reply([run("const files = await glob('*.py');")], "2026-10-31T10:00:00Z")
    copy = {"name": "copy_file", "id": "ts_2_0", "status": "done"}
    stats, streaks = collections.defaultdict(collections.Counter), collections.defaultdict(int)
    tally([early, _reply([run("files.length"), copy])], "2026-11-01", "9999", stats, streaks)
    c = stats["m"]
    assert (c["code_calls"], c["reuse"], c["direct"]) == (1, 1, 1)
