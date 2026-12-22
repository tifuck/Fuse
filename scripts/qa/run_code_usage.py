"""run_code usage per model, from the chats an instance stored: read-only.

How often each model wraps a single call in run_code, beside its direct file
and shell calls, for replies that ended in a date window. Use it to compare a
window before a change to the run_code prompt or tips with one after it
(scripts/qa/tool_choice.py measures the same choice on the dev model).

    cd /root/fuse-dev && ./venv/bin/python -m scripts.qa.run_code_usage --since 2026-11-08 --until 2026-11-22

It only reads (SELECT) and prints counts, never chat text. Releases leave
scripts/qa/ out, so on an instance without it pipe the file to that
instance's python from its own folder:

    cd /root/fuse && ./venv/bin/python - --since 2026-11-23 < run_code_usage.py

Columns: direct file and shell calls; run_code runs that worked; runs that made
one call (and the share of runs), of them shell commands, and pass-throughs (one
call, three lines of code or fewer, what the wrap tip counts); runs of several
calls and their mean calls (the run_code trace's own calls count where it has
one); failed runs, and of them runs whose sh command failed (kind
command_failed); the longest row of one-call runs in one reply;
the share of steps that carry one call (a step is the calls whose trace ids
share their ts_<round>_ prefix; calls with a parent are run_code's own);
steps that were one call whose result the next call did not need (a
todo_write, an edit or write that worked, a command that exited 0
with under 120 characters of output: what tool_jobs.ack_tip counts); calls the
step gate held back (kind not_run); runs whose result came from the
background (bg) and calls the permission gate refused inside runs (refsd); the
share of run_code calls refused for arguments that were not a valid JSON object
(kind invalid_arguments, %badA); get_command_output calls on a run_code moved to
the background (a job of kind code: gco), and of them the ones in the same reply
at most POLL_STEPS steps after the move (poll).

A second block says how each model writes its snippets, from the code the chats
kept: runs with code, mean characters of code a run, the share of runs that read
a top-level name an earlier run of the chat declared (reuse%: by the names'
text, names of one letter left out, so an estimate), and the share that write a
folder of 20 characters or more out three times or more (long%: a path the code
could have named once; code_mode.long_literal). Tracked on dev with the QA
harness, never released.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys

WORK = {"read_file", "list_dir", "grep", "glob", "write_file", "search_replace", "run_terminal_command", "copy_file"}
CALLS = re.compile(r"^\[Fuse: \d+ calls?: .*$", re.M)
COUNT = re.compile(r"(\w+)×(\d+)")
# A pass-through as tool_jobs.wrap_tip counts one: nothing done to the result (its _STRINGS and _WORKS).
STRINGS = re.compile(r"'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|`(?:\\.|[^`\\])*`")
WORKS = re.compile(r"(?<!console)(?<!\.)\.(?!output\b)[A-Za-z_$]|[=!]==?|(?<!=)[<>]")
STEP = re.compile(r"ts_(\d+)_(\d+)")
# A get_command_output this many steps or fewer after its run_code moved to the background, in the same reply, polls it.
POLL_STEPS = 2
# A code job's command (tool_runner.code_background launch).
CODE_JOB = "run_code: "
# A snippet's top-level declarations (they stay in the chat's REPL), and the words its code reads.
DECL = re.compile(r"^(?:const|let|var)\s+(?:([A-Za-z_$][\w$]+)|[\[{]([^\]}=]*)[\]}])|^(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]+)", re.M)
WORD = re.compile(r"(?<![\w$.])[A-Za-z_$][\w$]+")
PATHISH = re.compile(r"(?:[\w.~-]*/){3,}[\w.-]*")


def declared(code: str) -> set:
    out = set()
    for one, many, fn in DECL.findall(code):
        out |= {one, fn} | {name.strip().split(":")[-1].strip() for name in many.split(",")}
    return {name for name in out if len(name) > 1}


def long_literal(code: str) -> bool:
    """As app/code_mode.py long_literal (an instance this is piped to may not have it yet)."""
    dirs = collections.Counter(m.rsplit("/", 1)[0] for m in PATHISH.findall(code))
    return any(len(d) >= 20 and n >= 3 for d, n in dirs.items())


def acknowledged(t: dict) -> bool:
    """A step's one call whose result the next call did not need (tool_jobs._ack_call)."""
    if t.get("status") != "done":
        return False
    if t.get("name") in ("todo_write", "search_replace", "write_file"):
        return True
    chars = t.get("output_chars") if type(t.get("output_chars")) is int else len(str(t.get("output") or ""))
    return t.get("name") == "run_terminal_command" and t.get("exit_code") == 0 and chars < 120


def tally(messages: list, since: str, until: str, stats: dict, streaks: dict) -> None:
    jobs = {}  # code job id -> (reply index, step) of the run_code that moved to the background
    held: set = set()  # the top-level names the chat's earlier snippets declared
    for at, m in enumerate(messages):
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        tools = [t for t in (m.get("tools") or []) if isinstance(t, dict)]
        if not since <= str(m.get("endedAt") or "") < until:
            for t in tools:
                if t.get("name") == "run_code" and not t.get("parent") and t.get("kind") != "not_run":
                    held |= declared(str(t.get("code") or ""))
            continue
        model = str(m.get("model") or "?")[:40]
        made = collections.defaultdict(list)
        for t in tools:
            if t.get("parent"):
                made[t["parent"]].append(t.get("name"))
        c, row = stats[model], 0
        steps = collections.defaultdict(dict)
        for t in tools:
            name = t.get("name")
            c["held"] += t.get("kind") == "not_run"
            if t.get("parent"):
                continue
            step = STEP.match(str(t.get("id") or ""))
            if step:
                # A host list split per host keeps one entry: the ids share the call's.
                steps[step.group(1)].setdefault(step.group(2), t)
            if name == "get_command_output":
                job = str(t.get("child_id") or t.get("command_id") or "")
                if job in jobs or str(t.get("command") or "").startswith(CODE_JOB):
                    c["gco"] += 1
                    moved = jobs.get(job)
                    c["poll"] += bool(moved and step and moved[0] == at and 0 < int(step.group(1)) - moved[1] <= POLL_STEPS)
                continue
            if name in WORK:
                c["direct"] += 1
                continue
            if name != "run_code":
                continue
            if t.get("kind") == "not_run":
                # Held back by the step gate (counted in held): it never ran.
                continue
            c["code_calls"] += 1
            c["bad_args"] += t.get("kind") == "invalid_arguments"
            if t.get("job_id") and step:
                jobs[str(t["job_id"])] = (at, int(step.group(1)))
            # Runs since the run_code trace carries them: which lane its result came on, refused calls.
            c["bg"] += t.get("lane") == "background"
            c["refused"] += t.get("refused_calls") or 0
            code = str(t.get("code") or "")
            if code:
                names = declared(code)
                c["coded"] += 1
                c["code_chars"] += len(code)
                c["long"] += long_literal(code)
                c["reuse"] += bool((held - names) & set(WORD.findall(STRINGS.sub("''", code))))
                held |= names
            if t.get("status") != "done":
                c["failed"] += 1
                c["cmd_failed"] += t.get("kind") == "command_failed"
                continue
            # Rows past the first 40 reads are not stored; the result's calls line counts them all.
            calls = made.get(t.get("id")) or []
            # The run's own calls line is the last: a returned read_result page can hold an earlier run's.
            found = CALLS.findall(str(t.get("output") or ""))
            n = max(len(calls), sum(int(k) for name, k in COUNT.findall(found[-1]) if name != "read_result") if found else 0)
            if type(t.get("calls")) is int:
                n = t["calls"]
            c["runs"] += 1
            if n == 1:
                c["one"] += 1
                c["one_shell"] += calls[:1] == ["run_terminal_command"]
                lines = [line for line in str(t.get("code") or "").splitlines() if line.strip()]
                c["pass"] += len(lines) <= 3 and not WORKS.search(STRINGS.sub("''", "\n".join(lines)))
                row += 1
                streaks[model] = max(streaks[model], row)
            elif n > 1:
                c["multi"] += 1
                c["multi_calls"] += n
                row = 0
        for calls in steps.values():
            c["steps"] += 1
            if len(calls) == 1:
                c["lone"] += 1
                c["ack"] += acknowledged(next(iter(calls.values())))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="run_code usage per model (read-only; see the module docstring).")
    parser.add_argument("--since", required=True, help="first day, YYYY-MM-DD (UTC)")
    parser.add_argument("--until", default="9999", help="day after the last, YYYY-MM-DD (default: now)")
    parser.add_argument("--min", type=int, default=20, help="leave out models with fewer file, shell and run_code calls")
    args = parser.parse_args(argv)
    sys.path.insert(0, os.getcwd())
    from app import db

    stats, streaks = collections.defaultdict(collections.Counter), collections.defaultdict(int)
    ids = [r["id"] for r in db.fetchall("SELECT id FROM chat_threads WHERE updated_at >= ? AND messages LIKE ?",
                                        (args.since, '%"run_code"%'))]
    direct_only = db.fetchall("SELECT id FROM chat_threads WHERE updated_at >= ? AND messages NOT LIKE ?",
                              (args.since, '%"run_code"%'))
    for tid in ids + [r["id"] for r in direct_only]:
        row = db.fetchone("SELECT messages FROM chat_threads WHERE id=?", (tid,))
        try:
            tally(json.loads(row["messages"]), args.since, args.until, stats, streaks)
        except (ValueError, TypeError):
            continue
    print(f"replies ended {args.since} .. {args.until}: {len(ids)} chats with run_code, {len(direct_only)} without")
    head = ("model", "direct", "runs", "1call", "%1", "shell", "pass", "multi", "avgN", "fail", "shF", "row", "1step",
            "ack", "held", "bg", "refsd", "%badA", "gco", "poll")
    print("%-28s %7s %6s %6s %4s %6s %5s %6s %5s %5s %4s %4s %5s %5s %4s %4s %5s %5s %4s %4s" % head)
    total = collections.Counter()
    line = "%-28s %7d %6d %6d %3d%% %6d %5d %6d %5.1f %5d %4d %4s %4d%% %5d %4d %4d %5d %4.1f%% %4d %4d"
    for model, c in sorted(stats.items(), key=lambda kv: -kv[1]["runs"]):
        total.update(c)
        if c["runs"] + c["direct"] < args.min:
            continue
        print(line % (
            model[:28], c["direct"], c["runs"], c["one"], 100 * c["one"] // max(c["runs"], 1), c["one_shell"], c["pass"],
            c["multi"], c["multi_calls"] / max(c["multi"], 1), c["failed"], c["cmd_failed"], streaks[model],
            100 * c["lone"] // max(c["steps"], 1), c["ack"], c["held"], c["bg"], c["refused"],
            100 * c["bad_args"] / max(c["code_calls"], 1), c["gco"], c["poll"]))
    print(line % (
        "all models", total["direct"], total["runs"], total["one"], 100 * total["one"] // max(total["runs"], 1),
        total["one_shell"], total["pass"], total["multi"], total["multi_calls"] / max(total["multi"], 1), total["failed"],
        total["cmd_failed"], "", 100 * total["lone"] // max(total["steps"], 1), total["ack"], total["held"], total["bg"],
        total["refused"], 100 * total["bad_args"] / max(total["code_calls"], 1), total["gco"], total["poll"]))
    print("\n%-28s %7s %9s %7s %6s" % ("model", "coded", "chars/run", "reuse%", "long%"))
    for model, c in [*sorted(stats.items(), key=lambda kv: -kv[1]["runs"]), ("all models", total)]:
        if c["coded"] and (model == "all models" or c["runs"] + c["direct"] >= args.min):
            print("%-28s %7d %9d %6d%% %5d%%" % (model[:28], c["coded"], c["code_chars"] // c["coded"],
                                                 100 * c["reuse"] // c["coded"], 100 * c["long"] // c["coded"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
