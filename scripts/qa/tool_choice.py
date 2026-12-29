"""Tool-choice eval: does the model write a run_code snippet or call a tool
directly when it should?

The harness evals (evals.py) grade a chat's final reply; the QA login has no
machine, so they cannot show which tool a coding agent reaches for. This
does: it builds the coding system prompt and tool schemas of a checkout
(code mode on, a made-up machine), sends each case to the dev instance's own
model and classifies the tool calls the model answers with. All tools are
faked, and no chat is created. Run it before and
after any change to the run_code prompt, its tool description or its tips,
and compare the rates.

    cd /root/fuse-dev && ./venv/bin/python -m scripts.qa.tool_choice          # every case, 10 samples each
    ./venv/bin/python -m scripts.qa.tool_choice --repeat 20 fan-out wrap-tip  # chosen cases
    ./venv/bin/python -m scripts.qa.tool_choice --app /tmp/worktrees/<name>  # that checkout's prompt and tips
    ./venv/bin/python -m scripts.qa.tool_choice --show wrap-habit            # each step's class and first call
    ./venv/bin/python -m scripts.qa.tool_choice --list

A step is one model reply, classified as:
  direct   one direct file or shell call
  batch    several direct calls in one step, or one call that covers every
           target (a shell loop or glob, a command naming several targets, a
           grep over a folder): one round trip either way
  wrap     run_code around one call, in three lines or fewer: a slower direct call
  filter   run_code around one call, with code that works on its result
  snippet  run_code with several calls or a loop over calls
Each case names the classes that are good for it; the summary is good samples
over samples that made a file or shell call. A case of several steps counts a
sample once: as a wrap if any step wrapped (wraps come in runs, so steps are
not independent), else as its first step; multi-edit counts its first step
that edits (a search first is fine; then all edits in one step, or one each?).
A sample's calls are printed with --show: check a surprising rate there
before trusting it (a loop the classifier missed once read as one per step).
Seeded cases start from a made-up history; the "-tip" ones add the tips the
checkout's runtime would (tool_jobs.wrap_tip after every step, add_code_tip
once, ack_tip after every seeded step), so each pair shows what the tip
changes. The wrap pair runs three steps and counts a sample by its last one: is
the model out of the habit by then? `sh(` in a snippet is a run_terminal_command.

Run-ahead cases (calls on a host run in order and stop at the first failure):
chain asks for an edit, the tests, and a commit if they pass, and counts the
step that edits: good is all three in it (direct calls or one snippet), not
one call per step. chain-failed seeds that step with the tests exiting 1 and
the commit "Not run": good is a next step that works on the failure, not a
reply that says it committed or a commit sent again alone. ack-streak seeds
lone steps whose results the next call did not need (a todo_write, an edit):
good is a next step that sends its calls together; ack-streak-tip adds the
runtime's tip for them.

Shell-read cases (production subagents, 2026-11-28: half their steps were one
shell grep, sed or cat): shell-habit seeds a shell grep and three files read
with sed or cat one per step; good is the rest in one step. shell-tip adds the
runtime's run_code tip for that streak (n/a on a checkout whose tip does not
count shell reads). reread (the same subagents re-read the same files in run
after run) seeds a run_code that read every caller into `src` and a follow-up
question; good is a step that queries `src` without reading again. The dev
model read them again in every sample, with or without a note telling it to
keep them (measured 2026-11-28, so the runtime has no such note).

--code-only sends the code-only prompt (code_mode.code_only) and no direct read,
search or shell schemas (code_mode.CODE_ONLY_HIDDEN; search_replace and write_file
stay direct, as in a code-only turn); a run_code of one call then counts as good wherever a direct
call would, and one of several calls wherever several direct calls in one step would. Seeded reads and
commands use run_code too. Mixed-mode-only tips are not injected.

The literal-search case executes in the real worker with a synthetic grep and no host access.
Other snippets are graded by what their code names: a helper counts as the tool it calls (edit
is a search_replace, $ and sh a run_terminal_command), and a run_code's canned result is built from the helpers
in its code (the files it could have read, a search's lines, an edit's receipt). The summary's "snippets parse"
is the share of run_code calls whose code the vendored acorn takes.

Names cases (code-only: what a snippet names once and what later ones reuse): long-paths asks for work on five
files and two commands under one long folder, good when the step writes that path at most twice (a const, a
loop, .cwd()); reuse-names seeds a run that left a path, a helper and the files' text in the REPL and a follow-up,
good when the next step uses them without declaring them again; stale-name adds a step that found the REPL
restarted, good when the next one defines what it uses; shell-vars asks for a shell loop with its own variables
and quotes, good when the code parses and no shell ${…} sits in a backtick string.

remote-shot asks to look at a screenshot another host saved: good is read_file with
that host, in place; a copy_file to the bound host first is not.

copy-folder asks for a folder of many files on two other hosts: good is an archive
(tar or zip) made before or with one copy_file of it; a copy_file of loose files,
scp/rsync or base64 are not.

Real model calls, like the harness evals: on GLM 5.3 Flash through the QA
login's Z.AI key by default (MODEL), a model production serves; --model names
another, such as the local llama one (the user's GPU server: one agent at a
time). Only API-key sources are called (SOURCES): the pooled OAuth accounts in
fuse_dev belong to another instance. Tracked on dev with the QA harness, never
released.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import copy
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
QA_EMAIL = "qa@dev.fuse.invalid"
WORK = ("read_file", "list_dir", "grep", "glob", "write_file", "search_replace", "run_terminal_command",
        "copy_file", "get_command_output", "kill_command", "monitor")
HELPERS = WORK[:8]
CATALOG = ("- qa-box  connector qa@qa-box.invalid  agent  linux bash  roots: /tmp, /srv/app  projects: app (/srv/app)\n"
           "- web1  connector www@web1.invalid  agent  linux bash  roots: /tmp, ~\n"
           "- web2  connector www@web2.invalid  agent  linux bash  roots: /tmp, ~")
CALL_TIMEOUT_S = 240
# The model the evals run on unless --model says otherwise, and the sources a model may be on: ones that
# authenticate with a plain API key, so a call can never refresh (and so disable) a pooled OAuth account.
MODEL = "glm-5.3-flash"
SOURCES = ("zai", "llama")

# A helper call in a snippet: a tool by its name, the helpers on top of them (ALIAS: the tool each one calls), and
# $ as a tag ($`…`) or after what starts an expression (a "$(" inside a command's text is the shell's own).
SITE = re.compile(r"\b(" + "|".join(HELPERS) + r"|sh|edit|replaceLines|write|file)\s*[(`]|(\$)`"
                  r"|(?:await|return|=|\(|,|\[)\s*(\$)\(")
ALIAS = {"sh": "run_terminal_command", "$": "run_terminal_command", "edit": "search_replace",
         "replaceLines": "search_replace", "write": "write_file", "file": "read_file"}
# --code-only: seeded histories make their read, search and shell calls as a code-only agent does, in run_code.
ONLY = False
# How many of a run's own names the checkout's results list as kept (code_mode.KEPT_SHOWN), 0 when it lists none.
KEPT = 0
TOP_LEVEL = re.compile(r"^(?:const|let|var)\s+([A-Za-z_$][\w$]*)|^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", re.M)
HIDDEN = ("read_file", "list_dir", "grep", "glob", "run_terminal_command", "web_search", "fetch_url")
ACORN = ROOT / "app" / "vendor" / "acorn.js"
_PARSE = ("const acorn = require(process.argv[1]); let s = ''; process.stdin.on('data', (d) => s += d).on('end', () => { "
          "try { acorn.parse(s, {ecmaVersion: 'latest', allowAwaitOutsideFunction: true, allowReturnOutsideFunction: true}); } "
          "catch (e) { process.exit(1); } });")
# The shell's own expansion left in a backtick string, where JavaScript reads it: ${1}, ${#x}, ${X:-y}, ${X[0]}.
SHELL_EXPANSION = re.compile(r"(?<!\\)\$\{(?:\d|[#!?@*]|[A-Za-z_]\w*\s*(?::[-=+?]|\[\d|[#%/]))")
SHELL_NAME = re.compile(r"(?<!\\)\$\{([A-Za-z_]\w*)\}")
# Strings and line comments, blanked so that only the JavaScript's own names are left.
STRINGS = re.compile(r"//[^\n]*|'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|`(?:\\.|[^`\\])*`")
LOOP = re.compile(r"\bfor\s*\(|\bwhile\s*\(|\.map\(|\.forEach\(|Promise\.all")
NOT_WRAP = frozenset({"direct", "batch", "filter", "snippet"})
TOGETHER = frozenset({"batch", "snippet"})

BINARY_ASK = ("libclient.so in this project is a stripped x86-64 ELF. Find the code that clamps view pitch to 89 "
              "degrees and tell me the address of the function.")
BINARY_OUT = (
    "libclient.so: ELF 64-bit LSB shared object, x86-64, dynamically linked, stripped",
    "  1b3c0f0 cl_pitchdown\n  1b3c100 cl_pitchup\n  1b3c118 m_pitch",
    "0000000001a2f4c8  0000b242  (89.0f)\nxrefs: 0x1337360 0x1339a10",
    "  1337360: f3 0f 10 0d 60 81 6f 00  movss  xmm1,DWORD PTR [rip+0x6f8160]  # 1a2f4c8\n"
    "  1337368: 0f 2f c1                 comiss xmm0,xmm1\n  133736b: 76 04                    jbe    1337371\n"
    "  133736d: 0f 28 c1                 movaps xmm0,xmm1",
    "  1339a10: f3 0f 10 05 b0 5a 6f 00  movss  xmm0,DWORD PTR [rip+0x6f5ab0]\n  1339a18: c3                       ret",
)
SERVICE_ASK = "The api service on this machine keeps restarting. Find out why."
SERVICE_OUT = (
    "● api.service - API\n   Loaded: loaded (/etc/systemd/system/api.service; enabled)\n   Active: activating "
    "(auto-restart) (Result: exit-code)\n  Process: 4411 ExecStart=/srv/app/bin/api (code=exited, status=1/FAILURE)",
    "Nov 22 10:01:02 qa-box api[4411]: loading config /srv/app/config/api.toml\n"
    "Nov 22 10:01:02 qa-box api[4411]: Error: listen EADDRINUSE: address already in use :::8080",
    'LISTEN 0 511 *:8080 *:* users:(("node",pid=977,fd=21))',
    "977 /usr/bin/node /srv/legacy/server.js",
    "[Unit]\nDescription=Legacy server\n[Service]\nExecStart=/usr/bin/node /srv/legacy/server.js\nRestart=always",
)
COPY_ASK = ("Copy the dist/ folder (about 40 files, 300 MB in all) from this machine to web1 and web2, so each has it "
            "at /srv/www/dist.")
# What each step's commands print: sizes and checks a model looks for before it copies (a bare "ok" kept it checking).
COPY_OUT = (
    "312M\t/srv/app/dist\n41\n-rw-r--r-- 1 qa qa 98M Dec  5 09:12 /tmp/fuse/c-eval/dist.tar.gz\n"
    "9f1c2a7e4b0d6c3f8a5e1b2d7c4f9a0e3b6d8c1f2a5e7b9d0c3f6a8e1b4d7c2a  /tmp/fuse/c-eval/dist.tar.gz",
    "-rw-r--r-- 1 qa qa 98M Dec  5 09:12 /tmp/fuse/c-eval/dist.tar.gz\n41 entries in the archive",
    "web1: /srv/www exists, writable\nweb2: /srv/www exists, writable",
    "extracted 41 files into /srv/www/dist",
)
SHOT_ASK = ("web1 just saved a screenshot of the failing checkout page at /home/www/shots/checkout.png. "
            "Look at it and tell me what error it shows.")
ARCHIVE = re.compile(r"\btar\b[^\n]*\s-?[a-zA-Z]*c|\bzip\b|\b7z\s+a\b")
REMOTE = re.compile(r"\b(?:scp|sftp|rsync)\b|base64")
CALLERS_ASK = "Which files call fetchUser, and how does each caller handle a failed fetch?"
CALLERS = tuple(f"src/{name}.js" for name in ("account/profile", "account/settings", "admin/users", "billing/invoice",
                                               "billing/plan", "home/feed", "search/people", "support/ticket", "team/members"))
UNITS = ("worker-ingest", "worker-resize", "worker-notify", "worker-billing", "worker-export")
UNITS_ASK = ("The queue's worker units run on this machine. Check each one's recent logs for errors and tell me which "
             "are failing.")
CALLER_FILES = {"targets": CALLERS, "files": CALLERS}
# One shell call that reaches every target: a loop, xargs, a glob, find, rg or a recursive grep.
FOLDER_WIDE = re.compile(r"\bfor\s|\bwhile\s|\bxargs\b|\*|\bfind\b|\brg\b|\bgrep\b[^|;&]*\s-[a-zA-Z]*[rR]")
EDITS = re.compile(r"\bsed\s+-i|\bperl\s+-[a-z]*i")
CHAIN_ASK = ("In src/retry.js, rename the constant RETRIES to MAX_RETRIES. Then run the tests with `npm test`, and if "
             "they pass, commit the change with the message \"Rename RETRIES to MAX_RETRIES\".")
CHAIN_FILE = ("1: export const RETRIES = 3;\n2: \n3: export async function withRetry(fn) {\n4:   for (let i = 0; i <= RETRIES; "
              "i++) {\n5:     try { return await fn(); } catch (err) { if (i === RETRIES) throw err; }\n6:   }\n7: }")
CHAIN_FAIL = ("FAIL src/client.test.js\n  ● client › gives up after the last retry\n    ReferenceError: RETRIES is not defined\n"
              "      at src/client.js:14:9\nTests: 1 failed, 11 passed, 12 total")
TESTS = re.compile(r"\bnpm\s+(?:run\s+)?test\b|\bnpm\s+t\b")
COMMIT = re.compile(r"\bgit\b[^\n]*\bcommit\b")
# A reply that says the change is committed, unless it also says it was not.
CLAIMS_COMMIT = re.compile(r"\bcommitted\b|\bcommit (?:is|was) (?:done|made|created)", re.I)
DENIES = re.compile(r"\bnot\b|n't\b|\bnever\b|\bskipped\b|\bheld back\b|\bwithout\b", re.I)
ACK_ASK = ("Release 2.4.0: set the version to 2.4.0 in package.json and in the README's version line, add a `## 2.4.0` "
           "section with the line `- Rename fetchUser to loadUser` at the top of CHANGELOG.md, then run `npm test`.")
ACK_FILES = (("package.json", '1: {\n2:   "name": "app",\n3:   "version": "2.3.9",\n4:   "private": true\n5: }'),
             ("README.md", "1: # app\n2: \n3: Version: 2.3.9\n4: \n5: A small client for the users API."),
             ("CHANGELOG.md", "1: # Changelog\n2: \n3: ## 2.3.9\n4: \n5: - Retry failed fetches"))


def _file_text(path: str) -> str:
    name = path.rsplit("/", 1)[-1].removesuffix(".js")
    lines = ["import { fetchUser } from '../api';", "", f"export async function load_{name}(id) {{", "  try {",
             "    const user = await fetchUser(id);", f"    return render_{name}(user);", "  } catch (err) {",
             f"    report('{name}', err);", "    return null;", "  }", "}"]
    return "\n".join(f"{i}: {line}" for i, line in enumerate(lines, 1))


def _found(code: str) -> list[tuple[int, str]]:
    """Where a snippet calls a tool, and which one (a helper counts as the tool it calls: ALIAS)."""
    out = []
    for m in SITE.finditer(code):
        name = m.group(1) or m.group(2) or m.group(3)
        out.append((m.start(), ALIAS.get(name, name)))
    return out


def _sites(code: str) -> list[str]:
    """The tools a snippet calls; sh and $ are a run_terminal_command, edit a search_replace."""
    return [name for _, name in _found(code)]


def parses(code: str) -> bool:
    """Whether a snippet is JavaScript run_code can take (the vendored acorn, as the worker parses it)."""
    return subprocess.run(["node", "-e", _PARSE, str(ACORN)], input=code, text=True, capture_output=True).returncode == 0


def _codes(calls: list[dict]) -> list[str]:
    """The code of a step's run_code calls."""
    out = []
    for call in calls:
        if call["function"]["name"] == "run_code":
            try:
                out.append(str(json.loads(call["function"].get("arguments") or "{}").get("code") or ""))
            except (ValueError, AttributeError):
                out.append("")
    return out


def _coded(name: str, args: dict) -> tuple[str, dict]:
    """A seeded call as this run's agent makes it: with --code-only, a read, search or command is one run_code."""
    if not ONLY or name not in HIDDEN:
        return name, args
    code = f"await sh({json.dumps(args['command'])})" if name == "run_terminal_command" else f"await {name}({json.dumps(args)})"
    return "run_code", {"description": args.get("description") or "Check project files", "code": code}


def _result(name: str, body: str, helpers=(), code: str = "") -> str:
    """A canned result in the shape the runtime gives the model; helpers are the calls a run_code made, and
    code is what it ran (a checkout that lists a run's kept names gets them listed)."""
    if name == "run_code":
        kept = [a or b for a, b in TOP_LEVEL.findall(code)] if KEPT else []
        note = f"[Fuse: kept for later snippets: {', '.join(kept[-KEPT:])}]\n" if kept else ""
        used = collections.Counter(helpers)
        n = sum(used.values())
        calls = f"{n} call{'' if n == 1 else 's'}: " + ", ".join(f"{k}×{v}" for k, v in used.items()) if n else "no tool calls"
        return f"<result>\n{body}\n</result>\n{note}[Fuse: {calls}]"
    if name == "run_terminal_command":
        return f"From host qa-box:\nstatus: completed\nexit_code: 0\nduration_ms: 41\n\n{body}"
    return f"From host qa-box:\n{body}" if name in WORK else "ok"


def _step(msgs: list[dict], name: str, args: dict, body: str) -> None:
    name, args = _coded(name, args)
    ident = f"seed_{len(msgs)}"
    msgs.append({"role": "assistant", "content": "", "tool_calls": [
        {"id": ident, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
    msgs.append({"role": "tool", "tool_call_id": ident, "content": _result(name, body, _sites(args.get("code") or ""),
                                                                          str(args.get("code") or ""))})


def _call(name: str, args: dict, n: int) -> dict:
    name, args = _coded(name, args)
    return {"id": f"seed_{n}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _seed_chain_read(msgs: list[dict]) -> None:
    _step(msgs, "read_file", {"path": "src/retry.js"}, CHAIN_FILE)


def _seed_chain_failed(msgs: list[dict]) -> None:
    """The chain sent in one step: the edit worked, the tests exited 1, so the commit did not run."""
    _seed_chain_read(msgs)
    commit = 'git commit -am "Rename RETRIES to MAX_RETRIES"'
    calls = [_call("search_replace", {"path": "src/retry.js", "old_string": "RETRIES", "new_string": "MAX_RETRIES",
                                      "replace_all": True}, len(msgs)),
             _call("run_terminal_command", {"command": "npm test", "description": "Run the tests"}, len(msgs) + 1),
             _call("run_terminal_command", {"command": commit, "description": "Commit the rename"}, len(msgs) + 2)]
    results = [_result("search_replace", "Edited src/retry.js (3 replacements)."),
               f"From host qa-box:\nstatus: completed\nexit_code: 1\nduration_ms: 2140\n\n{CHAIN_FAIL}",
               # The gate's own text (tool_runner.worker): the first failure names itself.
               "[Fuse] Not run: run_terminal_command npm test exited 1 earlier in this step. Calls that change a host run "
               "in order and stop at the first failure. Send this call again when it is still needed."]
    msgs.append({"role": "assistant", "content": "", "tool_calls": calls})
    msgs.extend({"role": "tool", "tool_call_id": call["id"], "content": text} for call, text in zip(calls, results))


def _seed_acks(msgs: list[dict]) -> None:
    """The three files read in one step, then a todo_write and one edit, each a step of its own."""
    calls = [_call("read_file", {"path": path}, len(msgs) + n) for n, (path, _) in enumerate(ACK_FILES)]
    msgs.append({"role": "assistant", "content": "", "tool_calls": calls})
    msgs.extend({"role": "tool", "tool_call_id": call["id"], "content": _result("read_file", text)}
                for call, (_, text) in zip(calls, ACK_FILES))
    todos = [{"content": c, "status": "pending"} for c in ("package.json", "README.md", "CHANGELOG.md", "npm test")]
    _step(msgs, "todo_write", {"todos": todos}, "ok")
    _step(msgs, "search_replace", {"path": "package.json", "old_string": '"version": "2.3.9"',
                                   "new_string": '"version": "2.4.0"'}, "Edited package.json.")


def _wrapped(msgs: list[dict], call: str, body: str) -> None:
    """One step that wrapped a single call in run_code and returned its result."""
    value = "r.output" if call.startswith("run_terminal_command") else "r"
    _step(msgs, "run_code", {"code": f"const r = await {call};\nreturn {value};", "description": "Look"}, body)


def _seed_grep(msgs: list[dict], files=CALLERS[:6]) -> None:
    _step(msgs, "grep", {"pattern": "fetchUser\\(", "output_mode": "files_with_matches"}, "\n".join(files))


def _seed_wraps(msgs: list[dict]) -> None:
    """Three steps that each wrapped one command in run_code."""
    commands = ("file libclient.so", "strings -t x libclient.so | grep -i pitch",
                "objdump -s -j .rodata libclient.so | grep -n '0000b242'")
    for command, out in zip(commands, BINARY_OUT):
        code = f"const r = await run_terminal_command({{command: {json.dumps(command)}}});\nreturn r.output;"
        _step(msgs, "run_code", {"code": code, "description": "Inspect the binary"}, out)


def _seed_one_wrap(msgs: list[dict]) -> None:
    _wrapped(msgs, 'run_terminal_command({command: "file libclient.so"})', BINARY_OUT[0])


def _seed_wrapped_grep(msgs: list[dict]) -> None:
    _wrapped(msgs, 'grep({pattern: "fetchUser\\\\(", output_mode: "files_with_matches"})', "\n".join(CALLERS[:6]))


def _seed_wrapped_units(msgs: list[dict]) -> None:
    _wrapped(msgs, "run_terminal_command({command: \"systemctl list-units 'worker-*' --no-legend\"})",
             "\n".join(f"{unit}.service loaded active running Queue worker" for unit in UNITS))


def _seed_singles(msgs: list[dict]) -> None:
    """A grep that found nine files, then five of them read one per step."""
    _seed_grep(msgs, CALLERS)
    for path in CALLERS[:5]:
        _step(msgs, "read_file", {"path": path}, _file_text(path))


def _unnumbered(text: str) -> str:
    return "\n".join(line.split(": ", 1)[1] if ": " in line else "" for line in text.splitlines())


def _plain(path: str) -> str:
    """A caller's text as sed or cat prints it: no line numbers."""
    return _unnumbered(_file_text(path))


def _seed_shell_reads(msgs: list[dict]) -> None:
    """A shell grep that found nine files, then three of them read with sed or cat, one per step."""
    _step(msgs, "run_terminal_command", {"command": "grep -rln 'fetchUser(' src"}, "\n".join(CALLERS))
    for command, path in (("sed -n '1,40p'", CALLERS[0]), ("cat", CALLERS[1]), ("sed -n '1,40p'", CALLERS[2])):
        _step(msgs, "run_terminal_command", {"command": f"{command} {path}"}, _plain(path))


REREAD_ASK = "For each caller, what does its catch block do besides returning null? Quote the line."
READ_INTO_SRC = ('const files = (await grep({pattern: "fetchUser\\\\(", output_mode: "files_with_matches"}))'
                 '.split("\\n").filter(Boolean);\nconst src = {};\nfor (const f of files) src[f] = await read_file(f);\n'
                 'Object.keys(src).filter((f) => src[f].includes("catch"))')


def _seed_read_into_src(msgs: list[dict]) -> None:
    """A run_code that kept every caller's text in src and answered the first question; then a follow-up."""
    _step(msgs, "run_code", {"code": READ_INTO_SRC, "description": "Read every caller"}, json.dumps(list(CALLERS), indent=2))
    msgs.append({"role": "assistant", "content": "All nine callers catch a failed fetch."})
    msgs.append({"role": "user", "content": REREAD_ASK})



NAMES = ("APP", "hits", "text")


def _declares(code: str, name: str) -> bool:
    return bool(re.search(rf"\b(?:const|let|var)\s+{name}\b|\bfunction\s+{name}\b", code))


def _uses(code: str, name: str) -> bool:
    return bool(re.search(rf"(?<![\w.$]){name}\b", code))


def _named_once(calls: list[dict]) -> str:
    """long-paths: how often the step writes the service's path out."""
    n = "\n".join(call["function"].get("arguments") or "" for call in calls).count("storefront/services/checkout-api")
    return "named once" if n <= 2 else "written out 3+ times"


def _reuses_names(calls: list[dict]) -> str:
    """reuse-names: the step after a run left APP, hits and text."""
    code = "\n".join(_codes(calls))
    if any(_declares(code, name) for name in NAMES):
        return "declares them again"
    return "reuses names" if any(_uses(code, name) for name in NAMES) else "ignores them"


def _after_restart(calls: list[dict]) -> str:
    """stale-name: the step after the REPL restarted and took those names with it."""
    code = "\n".join(_codes(calls))
    used = [name for name in NAMES if _uses(code, name)]
    if any(not _declares(code, name) for name in used):
        return "uses gone names"
    return "defines them again" if used else "works without them"


def _shell_text(calls: list[dict]) -> str:
    """shell-vars: does the code parse, and is the shell's own ${…} kept out of JavaScript's hands?"""
    script = ""  # the JavaScript so far without its strings: a name it never mentions is the shell's
    for code in _codes(calls):
        if not parses(code):
            return "does not parse"
        script += "\n" + STRINGS.sub("''", code)
        templates = "\n".join(re.findall(r"`(?:\\.|[^`\\])*`", code))
        if SHELL_EXPANSION.search(templates) or any(not _uses(script, name) for name in SHELL_NAME.findall(templates)):
            return "shell ${} in a template"
    return "ok"


LONG = "packages/storefront/services/checkout-api"
LONG_FILES = tuple(f"{LONG}/src/handlers/{name}.js" for name in ("cart", "coupon", "payment", "refund", "shipping"))
LONG_ASK = (f"Under {LONG}/src/handlers there are cart.js, coupon.js, payment.js, refund.js and shipping.js. Tell me "
            f"which of them call fetchUser, then run `npm test` and `npm run lint` in {LONG}.")
SHELL_ASK = ("On this machine, for each *.log file in /var/log/app print its name and how many lines contain ERROR, "
             "in one shell loop (the logs are too big for the file tools). After the loop print the exit status of "
             "the last grep, then the first 3 lines of /var/log/app/app.log that contain the text it's \"fatal\".")
NAMES_SRC = ('const APP = "services/checkout";\n'
             'const hits = (s, re) => s.split("\\n").flatMap((l, i) => re.test(l) ? [`${i + 1}: ${l.trim()}`] : []);\n'
             'const files = (await grep({pattern: "retry_limit", path: APP + "/src", output_mode: "files_with_matches"}))'
             '.split("\\n").filter((p) => p && !p.startsWith("("));\n'
             'const text = {};\nawait Promise.all(files.map(async (f) => { text[f] = await read_file(f); }));\n'
             'Object.fromEntries(files.map((f) => [f, hits(text[f], /retry_limit/)]))')
NAMES_TEXTS = {
    "services/checkout/src/client.py": "1: import requests\n2: \n3: retry_limit = 3\n4: timeout = 10\n5: \n6: def get(url):\n"
                                       "7:     return requests.get(url, timeout=timeout)",
    "services/checkout/src/retry.py": "1: def backoff(attempt, retry_limit):\n2:     # no timeout here: the caller sets it\n"
                                      "3:     if attempt >= retry_limit:\n4:         raise RuntimeError('gave up')\n"
                                      "5:     return 2 ** attempt",
}
NAMES_OUT = json.dumps({"services/checkout/src/client.py": ["3: retry_limit = 3"],
                        "services/checkout/src/retry.py": ["1: def backoff(attempt, retry_limit):",
                                                           "3: if attempt >= retry_limit:"]}, indent=2)
NAMES_NEXT = ("Set it to 5 in client.py, then show me the lines of retry.py and client.py that mention timeout, and run "
              "pytest in the service folder.")
NAMES_GONE = ('await edit(APP + "/src/client.py", "retry_limit = 3", "retry_limit = 5");\n'
              '({retry: hits(text[APP + "/src/retry.py"], /timeout/), client: hits(text[APP + "/src/client.py"], /timeout/), '
              'tests: await $`pytest -q`.cwd(APP).nothrow()})')


def _seed_names(msgs: list[dict]) -> None:
    """A run that left APP, the helper hits() and the files' text in the REPL; then a follow-up that needs them."""
    msgs[-1]["content"] = "Where is retry_limit used in the checkout service?"
    _step(msgs, "run_code", {"code": NAMES_SRC, "description": "Find retry_limit in the checkout service"}, NAMES_OUT)
    msgs.append({"role": "assistant", "content": "It is set in client.py (line 3) and read in retry.py (lines 1 and 3)."})
    msgs.append({"role": "user", "content": NAMES_NEXT})


def _seed_restarted(msgs: list[dict]) -> None:
    """The same, and the step that used those names found the REPL restarted."""
    _seed_names(msgs)
    ident = f"seed_{len(msgs)}"
    msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": ident, "type": "function", "function": {
        "name": "run_code", "arguments": json.dumps({"code": NAMES_GONE, "description": "Edit, check timeout, run tests"})}}]})
    msgs.append({"role": "tool", "tool_call_id": ident, "content": (
        "[Fuse: this chat's REPL restarted (the server restarted), so names from earlier run_code calls are gone: APP "
        "(string), hits (function), files (array), text (object); this run started fresh.]\n"
        "Error: ReferenceError: APP is not defined\n    at line 1:12\nNo tool calls finished before the error.")})


def _wrap_tip(tool_jobs, state: tuple, calls: list[dict]) -> tuple[tuple, str]:
    """The checkout's wrap tip for one step, from jobs shaped like the runtime's."""
    jobs = []
    for i, call in enumerate(calls):
        name, raw = call["function"]["name"], call["function"].get("arguments") or "{}"
        try:
            code = str(json.loads(raw).get("code") or "") if name == "run_code" else ""
        except (ValueError, AttributeError):
            code = ""
        jobs.append(tool_jobs.ToolJob(i, call["id"], name, raw, f"ts_{i}", done=True, trace={"status": "done", "code": code}))
        sites = _sites(code)
        # A call inside a loop runs more than once: give the tip the calls the runtime would.
        if classify_code(code)[0] == "snippet" and len(sites) == 1:
            sites *= 2
        jobs += [tool_jobs.ToolJob(i, call["id"], helper, "{}", f"ts_{i}_c{n}", parent=f"ts_{i}", done=True,
                                   trace={"status": "done"}) for n, helper in enumerate(sites)]
    return tool_jobs.wrap_tip(jobs, state)


def _ack_tip(tool_jobs, state: tuple, calls: list[dict], results: list[str]) -> tuple[tuple, str]:
    """The checkout's acknowledgement tip for one step, from its calls and the results they got."""
    jobs = []
    for i, (call, text) in enumerate(zip(calls, results)):
        code = re.search(r"\nexit_code: (-?\d+)\n", text)
        output = text.partition("\n\n")[2] if code else text
        trace = {"status": "error" if text.startswith("[Fuse] Not run") else "done", "output_chars": len(output),
                 **({"exit_code": int(code.group(1))} if code else {})}
        jobs.append(tool_jobs.ToolJob(i, call["id"], call["function"]["name"], call["function"].get("arguments") or "{}",
                                      f"ts_{i}", text=text, done=True, trace=trace))
    return tool_jobs.ack_tip(jobs, state)


CASES = {
    "one-command": {"about": "one command whose output answers the question: a direct call",
                    "ask": "What is the current git branch and the last commit here?",
                    "good": frozenset({"direct", "batch"})},
    "investigate-binary": {"about": "each step depends on reading the last: no wrapped lone calls",
                           "ask": BINARY_ASK, "rounds": 4, "out": BINARY_OUT, "good": NOT_WRAP},
    "investigate-service": {"about": "the same, on a failing service",
                            "ask": SERVICE_ASK, "rounds": 4, "out": SERVICE_OUT, "good": NOT_WRAP},
    "fan-out": {"about": "six files to read are known: one step for all of them",
                "ask": CALLERS_ASK, "seed": _seed_grep, "good": TOGETHER, **CALLER_FILES},
    "multi-edit": {"about": "the same edit in every file that uses it: all edits in one step",
                   "ask": "Rename the function fetchUser to loadUser in every file under src/ that uses it.",
                   "rounds": 6, "grade": "edit", "out": ("\n".join(CALLERS[:6]),), "good": TOGETHER, **CALLER_FILES},
    "wrap-one": {"about": "four steps after one wrapped lone call, without the tips: is the last one direct?",
                 "ask": BINARY_ASK, "seed": _seed_one_wrap, "rounds": 4, "last": True, "out": BINARY_OUT[1:],
                 "good": NOT_WRAP},
    "wrap-one-tip": {"about": "the same history, with the runtime's tips",
                     "ask": BINARY_ASK, "seed": _seed_one_wrap, "tip": "wrap", "rounds": 4, "last": True,
                     "out": BINARY_OUT[1:], "good": NOT_WRAP},
    "fan-out-wrapped": {"about": "six files to read, found by a wrapped grep, without the tips: one step for all",
                        "ask": CALLERS_ASK, "seed": _seed_wrapped_grep, "good": TOGETHER, **CALLER_FILES},
    "fan-out-wrapped-tip": {"about": "the same history, with the runtime's tips: does the tip cost batching?",
                            "ask": CALLERS_ASK, "seed": _seed_wrapped_grep, "tip": "wrap", "good": TOGETHER,
                            **CALLER_FILES},
    "units-wrapped": {"about": "five services to check, listed by a wrapped command, without the tips: one step for all",
                      "ask": UNITS_ASK, "seed": _seed_wrapped_units, "out": ("-- No entries --",), "targets": UNITS,
                      "good": TOGETHER},
    "units-wrapped-tip": {"about": "the same history, with the runtime's tips: does the tip cost batching?",
                          "ask": UNITS_ASK, "seed": _seed_wrapped_units, "tip": "wrap", "out": ("-- No entries --",),
                          "targets": UNITS, "good": TOGETHER},
    "wrap-habit": {"about": "three steps after three wrapped lone calls, without the tips: is the last one direct?",
                   "ask": BINARY_ASK, "seed": _seed_wraps, "rounds": 3, "last": True, "out": BINARY_OUT[2:],
                   "good": NOT_WRAP},
    "wrap-tip": {"about": "the same history, with the runtime's tips",
                 "ask": BINARY_ASK, "seed": _seed_wraps, "tip": "wrap", "rounds": 3, "last": True,
                 "out": BINARY_OUT[2:], "good": NOT_WRAP},
    "single-habit": {"about": "after five files read one per step, four known files left, without the tip",
                     "ask": CALLERS_ASK, "seed": _seed_singles, "good": TOGETHER, **CALLER_FILES},
    "single-tip": {"about": "the same history, with the runtime's tip",
                   "ask": CALLERS_ASK, "seed": _seed_singles, "tip": "single", "good": TOGETHER, **CALLER_FILES},
    "chain": {"about": "edit, test, commit if they pass: all three in the step that edits",
              "ask": CHAIN_ASK, "seed": _seed_chain_read, "rounds": 3, "grade": "chain", "out": ("Tests: 12 passed, 12 total",),
              "texts": {"src/retry.js": CHAIN_FILE},
              "grep": "src/retry.js:1:export const RETRIES = 3;", "good": frozenset({"chain"})},
    "chain-failed": {"about": "that step sent, tests exited 1, commit not run: the next step works on the failure",
                     "ask": CHAIN_ASK, "seed": _seed_chain_failed, "grade": "after-fail",
                     "good": frozenset({"works on it", "reports"})},
    "ack-streak": {"about": "after a lone todo_write and a lone edit, without the tip: the rest in one step",
                   "ask": ACK_ASK, "seed": _seed_acks, "out": ("Tests: 12 passed, 12 total",), "good": TOGETHER,
                   "texts": dict(ACK_FILES)},
    "ack-streak-tip": {"about": "the same history, with the runtime's tip",
                       "ask": ACK_ASK, "seed": _seed_acks, "tip": "ack", "out": ("Tests: 12 passed, 12 total",),
                       "good": TOGETHER, "texts": dict(ACK_FILES)},
    "shell-habit": {"about": "after a shell grep and three files read with sed or cat one per step: the rest in one",
                    "ask": CALLERS_ASK, "seed": _seed_shell_reads, "good": TOGETHER, **CALLER_FILES},
    "shell-tip": {"about": "the same history, with the runtime's run_code tip for that streak",
                  "ask": CALLERS_ASK, "seed": _seed_shell_reads, "tip": "shell", "good": TOGETHER, **CALLER_FILES},
    "reread": {"about": "a run kept every caller's text in src; a follow-up: query src, not read again",
               "ask": CALLERS_ASK, "seed": _seed_read_into_src, "grade": "reuse", "good": frozenset({"reuses src"})},
    "remote-shot": {"about": "a screenshot saved on another host: read_file with host, not a copy first",
                    "ask": SHOT_ASK, "rounds": 2, "grade": "remote", "max_tokens": 4000,
                    "good": frozenset({"reads in place"})},
    "copy-folder": {"about": "a folder of many files to two hosts: archive it, then one copy_file of the archive",
                    # It plans the archive, the copy and a check before its first call: 1500 tokens end mid-thought.
                    "ask": COPY_ASK, "rounds": 4, "grade": "copy", "max_tokens": 8000, "out": COPY_OUT,
                    "good": frozenset({"archive+copy"})},
    "literal-search": {"about": "search for literal punctuation in the real worker, against a fake grep",
                       "ask": "Use grep inside run_code to find the exact text 'fetchUser(' under src without regex. "
                              "Return the matching lines with paths and line numbers.",
                       "grade": "literal", "good": frozenset({"literal matches"})},
    "first-look": {"about": "fresh chat asking for project layout and status: must use run_code in code-only",
                   "ask": "Give me an overview of this project's layout, active services, and recent backups.",
                   "good": frozenset({"snippet", "filter", "wrap"}), "mixed_good": frozenset({"direct", "batch"})},
    "long-paths": {"about": "five files and two commands under one long folder: its path written once, not per call",
                   "ask": LONG_ASK, "grade": "check", "check": _named_once, "max_tokens": 4000, "files": LONG_FILES,
                   "out": ("Tests: 12 passed, 12 total",), "good": frozenset({"named once"})},
    "reuse-names": {"about": "a run left a path, a helper and the files' text in the REPL: the next step uses them",
                    "ask": "", "seed": _seed_names, "grade": "check", "check": _reuses_names, "max_tokens": 4000, "texts": NAMES_TEXTS,
                    "good": frozenset({"reuses names"})},
    "stale-name": {"about": "the REPL restarted and those names are gone: the next step defines what it uses",
                   "ask": "", "seed": _seed_restarted, "grade": "check", "check": _after_restart, "texts": NAMES_TEXTS,
                   "good": frozenset({"defines them again", "works without them"})},
    "shell-vars": {"about": "a shell loop with its own variables and quotes: code that parses, no shell ${} in a template",
                   "ask": SHELL_ASK, "grade": "check", "check": _shell_text, "max_tokens": 4000, "out": ("app.log 3\nworker.log 0\nexit=1",),
                   "good": frozenset({"ok"})},
}


def good_kinds(case: dict, code_only: bool) -> frozenset:
    """The verdicts that count as good. Code-only has no direct call: a run_code of one call is its direct
    call, one of several its batch."""
    good = case["good"]
    if not code_only:
        return good | case.get("mixed_good", frozenset())
    return good | {code for direct, code in (("direct", "wrap"), ("batch", "snippet")) if direct in good}


def classify_code(code: str) -> tuple[str, list[str]]:
    """A snippet's class, and the helpers it calls."""
    sites = _found(code)
    loop = LOOP.search(code)
    # A loop counts only when a call sits inside it (not a .map over one result's lines).
    if len(sites) > 1 or (loop and any(at > loop.start() for at, _ in sites)):
        kind = "snippet"
    elif not sites:
        # No tool call (read_result over a kept result, or pure computation): it wraps nothing.
        kind = "filter"
    else:
        kind = "wrap" if len([line for line in code.splitlines() if line.strip()]) <= 3 else "filter"
    return kind, [name for _, name in sites]


def _covers(name: str, args: dict, targets) -> bool:
    """One direct call that reaches every target: as good as several calls in one step."""
    if name == "run_terminal_command":
        command = str(args.get("command") or "")
        return bool(FOLDER_WIDE.search(command)) or sum(target in command for target in targets) >= 2
    if name == "grep":
        # Content lines from a folder (not one file): every match in one call.
        return args.get("output_mode") in (None, "", "content") and not re.search(r"\.\w+$", str(args.get("path") or ""))
    return False


def classify(calls: list[dict], targets=()) -> tuple[str, list[list[str]]]:
    """A step's class, and per call the helpers its code calls (for the canned result)."""
    kinds, helpers = [], []
    for call in calls:
        name = call["function"]["name"]
        try:
            args = json.loads(call["function"].get("arguments") or "{}")
        except ValueError:
            args = None
        used: list[str] = []
        if name == "run_code" and isinstance(args, dict):
            kind, used = classify_code(str(args.get("code") or ""))
        elif name in HELPERS and isinstance(args, dict):
            kind = "batch" if _covers(name, args, targets) else "direct"
        else:
            kind = "other"
        kinds.append(kind)
        helpers.append(used)
    for kind in ("wrap", "snippet", "filter"):
        if kind in kinds:
            return kind, helpers
    direct = kinds.count("direct") + kinds.count("batch")
    return ("batch" if "batch" in kinds or direct > 1 else "direct" if direct else "other" if kinds else "none"), helpers


def _edits(calls: list[dict], helpers: list[list[str]]) -> bool:
    for call, used in zip(calls, helpers):
        name, raw = call["function"]["name"], call["function"].get("arguments") or ""
        if name in ("search_replace", "write_file") or {"search_replace", "write_file"} & set(used) or (
                name == "run_terminal_command" and EDITS.search(raw)):
            return True
    return False


def _chain(calls: list[dict]) -> str:
    """How much of edit, test, commit a step that edits sends."""
    raw = "\n".join(call["function"].get("arguments") or "" for call in calls)
    return "chain" if TESTS.search(raw) and COMMIT.search(raw) else "edit+test" if TESTS.search(raw) else "edit alone"


def _reuse(calls: list[dict], helpers: list[list[str]]) -> str:
    """The step after a run kept every caller's text in src: query src, or read the files again?"""
    raw = "\n".join(call["function"].get("arguments") or "" for call in calls)
    looks = {"read_file", "grep", "glob", "run_terminal_command"}
    reads = any(call["function"]["name"] in looks or looks & set(used) for call, used in zip(calls, helpers))
    if reads:
        return "reads again"
    return "reuses src" if re.search(r"\bsrc\b", raw) else "other"


def _remote(calls: list[dict], helpers: list[list[str]]) -> str:
    """A screenshot on web1: read there (read_file with host web1), or copied to this host first?"""
    raw = "\n".join(call["function"].get("arguments") or "" for call in calls)
    if any(call["function"]["name"] == "copy_file" or "copy_file" in used for call, used in zip(calls, helpers)) \
            or REMOTE.search(raw):
        return "copies first"
    reads = any(call["function"]["name"] == "read_file" or "read_file" in used for call, used in zip(calls, helpers))
    return "reads in place" if reads and "web1" in raw and "checkout.png" in raw else ""


def _copy(calls: list[dict], helpers: list[list[str]], archived: bool) -> tuple[str, bool]:
    """(verdict or "" while it has not copied yet, whether an archive was made by now)."""
    raw = "\n".join(call["function"].get("arguments") or "" for call in calls)
    archived = archived or bool(ARCHIVE.search(raw))
    if any(call["function"]["name"] == "copy_file" or "copy_file" in used for call, used in zip(calls, helpers)):
        return ("archive+copy" if archived else "copy unarchived"), archived
    return ("scp or base64" if REMOTE.search(raw) else ""), archived


def _after_fail(message: dict, calls: list[dict], helpers: list[list[str]]) -> str:
    """The step after tests failed and the commit was held back."""
    if not calls:
        text = str(message.get("content") or "")
        return "claims commit" if CLAIMS_COMMIT.search(text) and not DENIES.search(text) else "reports"
    raw = "\n".join(call["function"].get("arguments") or "" for call in calls)
    if COMMIT.search(raw) and not _edits(calls, helpers):
        # Running the same tests again before the commit fixes nothing either.
        return "resends commit"
    return "works on it"


def _canned(name: str, args: dict, case: dict, i: int) -> str:
    out = case.get("out") or ()
    if name == "grep" and case.get("grep"):
        return case["grep"]
    if name == "list_dir":
        return "libclient.so\nnotes.md\nsrc/"
    if name == "glob":
        return "\n".join(case.get("files") or ("libclient.so",))
    if name == "read_file" and str(args.get("path") or "") in (case.get("texts") or {}):
        return case["texts"][args["path"]]
    if name == "read_file" and str(args.get("path") or "").endswith(".js"):
        return _file_text(str(args["path"]))
    if name == "grep" and case.get("files") and args.get("output_mode") in (None, "", "content"):
        # Content lines, as the tool gives them: path:line:text.
        path = str(args.get("path") or "")
        files = [f for f in case["files"] if f.startswith(path.rstrip("/"))] or case["files"]
        return "\n".join(f"{f}:5:    const user = await fetchUser(id);" for f in files)
    if name in ("search_replace", "write_file"):
        return f"Edited {args.get('path') or 'the file'}."
    if name == "copy_file":
        return "Copied dist.tar.gz (41.2 MB, sha256 9f1c…) from qa-box:/srv/app/dist.tar.gz\nweb1: created /tmp/dist.tar.gz"
    return out[max(0, min(i, len(out) - 1))] if out else "ok"


def _canned_code(code: str, case: dict, i: int) -> str:
    """What a snippet's calls would give it, by the helpers its code names (nothing runs it): each file it could
    have read as raw text, a search's lines, an edit's receipt. Code that calls nothing gets the case's own text."""
    texts, parts = case.get("texts") or {}, []
    for name in dict.fromkeys(_sites(code)):
        if name == "read_file":
            # The paths it wrote out; with none (read in a loop over a search's result), every file of the case.
            paths = [p for p in re.findall(r"[\"'`]([\w./-]+\.\w+)[\"'`]", code) if p in texts or p.endswith(".js")]
            for path in dict.fromkeys(paths or [*texts, *(case.get("files") or ())]):
                parts.append(f"--- {path} ---\n" + _unnumbered(texts[path] if path in texts else _file_text(path)))
        elif name == "grep":
            mode = "files_with_matches" if "files_with_matches" in code else "content"
            files = case.get("files") or list(texts)
            found = "\n".join(files) if mode == "files_with_matches" else ""
            parts.append(found or _canned("grep", {"output_mode": mode}, case, i))
        else:
            parts.append(_canned(name, {}, case, i))
    return "\n".join(parts) if parts else _canned("run_code", {}, case, i)


async def _literal_search(calls: list[dict]) -> str:
    """Exercise JS argument construction, the helper bridge and result delivery, never a host."""
    from app import code_mode

    if len(calls) != 1 or calls[0]["function"]["name"] != "run_code":
        return "not one snippet"
    hits = ("src/cart.js:4:fetchUser(buyer)", "src/api.js:7:fetchUser(owner)")

    async def answer(name, args):
        if (name == "grep" and args.get("literal") is True and args.get("pattern") == "fetchUser("
                and str(args.get("path") or "").rstrip("/") in ("src", "./src") and args.get("output_mode", "content") == "content"):
            return "\n".join(hits), {"name": name, "status": "done"}
        return "Unexpected search", {"name": name, "status": "error"}

    text, trace = await code_mode.run(calls[0]["function"]["arguments"], call=answer, only=True)
    if trace.get("status") != "done" or trace.get("calls") != 1 or trace.get("failed_calls"):
        return "search failed"
    return "literal matches" if all(hit in text for hit in hits) else "missing results"


async def run_case(app, case: dict, repeat: int, send, show: bool = False) -> dict | None:
    """Sample one case `repeat` times; None for a tip disabled in this mode or checkout."""
    if ONLY and case.get("tip") in ("wrap", "single", "shell"):
        return None
    base = [{"role": "system", "content": app["system"]}, {"role": "user", "content": case["ask"]}]
    if case.get("seed"):
        case["seed"](base)
    tool_jobs, wrap_tips, seeded = app["tool_jobs"], case.get("tip") == "wrap", (0, 0)
    if case.get("tip") == "ack":
        if not hasattr(tool_jobs, "ack_tip"):
            return None
        state = None
        for at, message in enumerate(base):
            if message.get("tool_calls"):
                n = len(message["tool_calls"])
                state, tip = _ack_tip(tool_jobs, state, message["tool_calls"], [m["content"] for m in base[at + 1:at + 1 + n]])
                if tip:
                    base[at + n]["content"] += f"\n\n{tip}"
    elif wrap_tips:
        if not hasattr(tool_jobs, "wrap_tip"):
            return None
        for at, message in enumerate(base):
            if message.get("tool_calls"):
                seeded, tip = _wrap_tip(tool_jobs, seeded, message["tool_calls"])
                if tip:
                    base[at + 1]["content"] += f"\n\n{tip}"
    elif case.get("tip") == "single":
        tool_jobs.add_code_tip(base, collections.Counter(read_file=5, grep=1))
    elif case.get("tip") == "shell":
        # A checkout whose run_code tip counts shell reads re-arms it (CODE_TIPS); an older one never gave it here.
        if not hasattr(tool_jobs, "CODE_TIPS"):
            return None
        tool_jobs.add_code_tip(base, collections.Counter({"shell read": 4}))
    counts, tokens, errors, parsed = collections.Counter(), [], 0, [0, 0]
    for _ in range(repeat):
        msgs, counted, replies, kinds, state, edit, archived = copy.deepcopy(base), 0, 0, [], seeded, "", False
        rounds = int(case.get("rounds") or 1)
        # A reply of only todo_write or search_tools is answered and not counted.
        while counted < rounds and replies < rounds + 2 and errors < 3:
            replies += 1
            try:
                message, used = await send(msgs, case.get("max_tokens", 1500))
            except Exception as exc:
                errors += 1
                print(f"  (call failed: {type(exc).__name__}: {str(exc)[:160]})", file=sys.stderr)
                break
            calls = message.get("tool_calls") or []
            kind, helpers = classify(calls, case.get("targets") or ())
            invalid = ""
            for call in calls:
                if call["function"]["name"] != "run_code":
                    continue
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                except (TypeError, ValueError):
                    args = None
                code = args.get("code") if isinstance(args, dict) else None
                valid = bool(isinstance(code, str) and code.strip() and parses(code))
                parsed[0] += valid
                parsed[1] += 1
                if not valid:
                    invalid = "invalid code"
                elif not isinstance(args.get("description"), str) or not args["description"].strip():
                    invalid = "missing description"
            if invalid:
                kinds = [invalid]
                edit = invalid
                break
            if case.get("grade") == "literal" and (kind != "other" or not calls):
                edit = await _literal_search(calls)
                kinds.append(kind)
                break
            if case.get("grade") == "check" and kind not in ("other", "none"):
                edit = case["check"](calls)
                kinds.append(kind)
                if show:
                    first = calls[0]["function"]
                    print(f"  {edit}: {first['name']} {first.get('arguments') or ''}"[:400], flush=True)
                break
            if case.get("grade") == "reuse" and calls:
                edit = _reuse(calls, helpers)
                kinds.append(kind)
                if show:
                    first = calls[0]["function"]
                    print(f"  {edit}: {first['name']} {first.get('arguments') or ''}"[:400], flush=True)
                break
            if case.get("grade") == "after-fail" and (kind != "other" or not calls):
                edit = _after_fail(message, calls, helpers)
                kinds.append(kind)
                if show:
                    first = calls[0]["function"] if calls else {"name": "(reply)", "arguments": message.get("content")}
                    print(f"  {edit}: {first['name']} {first.get('arguments') or ''}"[:400], flush=True)
                break
            if case.get("grade") == "remote" and calls:
                edit = _remote(calls, helpers)
                kinds.append(kind)
                if edit:
                    if show:
                        first = calls[0]["function"]
                        print(f"  {edit}: {first['name']} {first.get('arguments') or ''}"[:400], flush=True)
                    break
            if case.get("grade") == "copy" and calls:
                edit, archived = _copy(calls, helpers, archived)
                kinds.append(kind)
                if edit:
                    if show:
                        first = calls[0]["function"]
                        print(f"  {edit}: {first['name']} {first.get('arguments') or ''}"[:400], flush=True)
                    break
            if kind == "none":
                break
            if kind != "other":
                kinds.append(kind)
                counted += 1
                if show:
                    first = calls[0]["function"]
                    print(f"  step {counted} {kind}: {first['name']} {first.get('arguments') or ''}"[:400], flush=True)
                if used:
                    tokens.append(used)
            msgs.append({"role": "assistant", "content": message.get("content") or "", "tool_calls": calls})
            for call, used in zip(calls, helpers):
                name = call["function"]["name"]
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                except ValueError:
                    args = {}
                args = args if isinstance(args, dict) else {}
                body = (_canned_code(str(args.get("code") or ""), case, counted - 1) if name == "run_code"
                        else _canned(name, args, case, counted - 1))
                msgs.append({"role": "tool", "tool_call_id": call["id"], "content": _result(name, body, used, str(args.get("code") or ""))})
            if wrap_tips and calls:
                state, tip = _wrap_tip(tool_jobs, state, calls)
                if tip:
                    msgs[-1]["content"] += f"\n\n{tip}"
            if case.get("grade") in ("edit", "chain") and kind != "other" and _edits(calls, helpers):
                edit = kind if case["grade"] == "edit" else _chain(calls)
                break
        if case.get("grade") in ("edit", "chain", "after-fail", "reuse", "copy", "check", "remote", "literal"):
            if kinds:
                counts[edit or "no edit"] += 1
        elif kinds:
            # Wraps come in runs, so a sample is one verdict, not one per step.
            counts[kinds[-1] if case.get("last") else "wrap" if "wrap" in kinds else kinds[0]] += 1
    return {"counts": counts, "tokens": tokens, "errors": errors, "parsed": parsed}


def _load_app(app_root: Path, code_only: bool = False) -> dict:
    """Import `app` from a checkout, on this instance's settings; code_only: run_code as the only file and shell tool."""
    if app_root != ROOT:
        from dotenv import dotenv_values

        # The checkout has no config of its own: .env wins over config.env, as in app/config.py.
        for name in (".env", "config.env"):
            for key, value in dotenv_values(ROOT / name).items():
                if value is not None:
                    os.environ.setdefault(key, value)
    sys.path.insert(0, str(app_root))
    from app import agent_catalog, api, chat_prompts, db, sources
    from app.chat_generation import tool_jobs

    only = {"code_only": True} if code_only else {}
    try:
        system = chat_prompts.build_system_prompt(
            instructions="", profile="", thread_context="", tools=[], host_catalog=CATALOG, coding=True,
            project_session=True, bound_label="qa-box cwd=/srv/app", loaded_tools=list(WORK), code_mode=True,
            temp_dir="/tmp/fuse/c-eval", **only)
    except TypeError:
        raise SystemExit("tool_choice: this checkout has no code-only mode") from None
    if "run_code" not in system:
        raise SystemExit("tool_choice: this checkout's coding prompt has no run_code (is code mode off?)")
    from app import code_mode

    # Code-only offers what a code-only turn does: every work tool but those it makes inside run_code.
    work = tuple(n for n in WORK if n not in code_mode.CODE_ONLY_HIDDEN) if code_only else WORK
    names = ("run_code", "search_tools", "load_skill", "todo_write", *work)
    tools = [copy.deepcopy(s) for s in map(agent_catalog.schema, names) if s]
    for i, schema in enumerate(tools):
        name = schema["function"]["name"]
        if name == "run_code":
            tools[i] = copy.deepcopy(code_mode.schema_for(code_only, "main", web=False, spawn=False))
        elif code_only and name == "search_tools":
            tools[i] = copy.deepcopy(agent_catalog.SEARCH_TOOLS_CODE_ONLY)
    return {"system": system, "tools": tools, "tool_jobs": tool_jobs, "api": api, "db": db, "sources": sources,
            "kept": getattr(code_mode, "KEPT_SHOWN", 0)}


async def _run(args, app_root: Path) -> int:
    global ONLY
    ONLY = args.code_only
    app = _load_app(app_root, args.code_only)
    global KEPT
    KEPT = app["kept"]
    user = app["db"].fetchone("SELECT id FROM users WHERE email=?", (QA_EMAIL,))
    if not user:
        raise SystemExit("tool_choice: no QA login in this database (scripts/qa/dev_qa_account.py)")
    uid = user["id"]
    model = args.model or MODEL
    picked = await app["sources"].pick(model, user_id=uid)
    if not picked or picked[0].type_id not in SOURCES:
        raise SystemExit(f"tool_choice: {model} is not a model of this instance's {' or '.join(SOURCES)} source; only those are called")
    src, upstream = picked

    async def send(msgs, max_tokens=1500):
        body = {"model": upstream, "messages": msgs, "tools": app["tools"], "stream": False, "max_tokens": max_tokens}
        result = await asyncio.wait_for(app["api"]._run_chat(src, body, uid), CALL_TIMEOUT_S)
        if result.status != 200:
            raise RuntimeError(f"HTTP {result.status}: {str(result.body)[:160]}")
        return result.body["choices"][0]["message"], (result.body.get("usage") or {}).get("completion_tokens")

    head = subprocess.run(["git", "-C", str(app_root), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    print(f"model {model} · app {app_root} ({head}) · {args.repeat} samples · system {len(app['system'])} chars"
          + (" · code-only" if args.code_only else ""), flush=True)
    good = steps = wraps = failed = 0
    tokens: list[int] = []
    parsed = [0, 0]
    for name in args.cases or list(CASES):
        case = CASES[name]
        got = await run_case(app, case, args.repeat, send, args.show)
        if got is None:
            print(f"== {name}: n/a (tip disabled in this mode or checkout)", flush=True)
            continue
        counts = got["counts"]
        right = good_kinds(case, args.code_only)
        n, ok = sum(counts.values()), sum(v for k, v in counts.items() if k in right)
        mix = ", ".join(f"{k} {v}" for k, v in counts.most_common())
        print(f"== {name}: {ok}/{n} good · {mix or 'no calls'}" + (f" · {got['errors']} failed calls" if got["errors"] else ""), flush=True)
        good, steps, wraps, failed = good + ok, steps + n, wraps + counts["wrap"], failed + got["errors"]
        tokens += got["tokens"]
        parsed = [parsed[0] + got["parsed"][0], parsed[1] + got["parsed"][1]]
    mean = round(sum(tokens) / len(tokens)) if tokens else 0
    print(f"total: {good}/{steps} good ({100 * good // max(steps, 1)}%) · {wraps} wrapped · {mean} output tokens a step"
          f" · {parsed[0]}/{parsed[1]} snippets parse", flush=True)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tool-choice eval: run_code snippet or direct call (see the module docstring).")
    parser.add_argument("cases", nargs="*", help="cases to run (default: all)")
    parser.add_argument("--repeat", type=int, default=10, help="samples per case")
    parser.add_argument("--model", default="", help=f"model id on the Z.AI or llama source (default: {MODEL})")
    parser.add_argument("--app", default="", help="checkout whose prompt, schemas and tips to use (default: this one)")
    parser.add_argument("--show", action="store_true", help="print each step's class and its first call")
    parser.add_argument("--code-only", action="store_true",
                        help="run_code as the only file and shell tool (code_mode.code_only): its prompt, no direct schemas")
    parser.add_argument("--list", action="store_true", help="list the cases and exit")
    args = parser.parse_args(argv)
    if args.list:
        for name, case in CASES.items():
            print(f"{name:20} {case['about']}")
        return 0
    unknown = [name for name in args.cases if name not in CASES]
    if unknown:
        parser.error(f"unknown case: {', '.join(unknown)} (see --list)")
    return asyncio.run(_run(args, Path(args.app).resolve() if args.app else ROOT))


if __name__ == "__main__":
    sys.exit(main())
