"""run_code kernel: one chat's JavaScript context in a disposable V8 isolate.

argv[1] is the isolate heap limit in MB. stdin/stdout carry JSON lines. Once
sandboxed the worker answers {"ready": true}; the parent then sends runs:
{"run": n, "code": ..., "budget": chars, "part": chars, "shells": {host: "bash" |
"powershell"}}. Each helper call goes out as {"call": k, "run": n, "name":
..., "args": "<json>", "pending": [...]} and waits for {"reply": k, "body":
"<json>"}. For a change, pending lists the run's earlier changes still without
replies; otherwise it is empty. A run ends with {"done": <outcome>, "run": n},
whose "kind" (memory) and "held" (the top-level names
the context holds after it, __fuse_held) only the worker sets,
{"parsed": n} says V8 took a run's code (it parsed and started), and
{"end": n} tells the worker a run the parent ended is over (code it left
going cannot call tools). Runs share
one context, so top-level declarations persist from run to run
(__fuse_transform) and a run moved to the background goes on beside the
next. The worker has no tools of its own: the parent runs every call as a
real tool job. It starts with an empty environment; once V8 is loaded it
leaves the network (a new network namespace), moves into an empty root
(CODE_ROOT), sets no_new_privs and gives up root, and once its isolate exists
it may not start a process or thread, before it runs any code. If any of that fails, or the server is not root (no
uid to drop to), it runs nothing and answers {"done": ...} with SANDBOX_FAILED
and kind unavailable, unless the parent set FUSE_CODE_UNCONFINED
(app/code_mode.py UNCONFINED).
"""
from __future__ import annotations

import asyncio
import codecs
import ctypes
import json
import os
import re
import resource
import stat
import sys
import time
from pathlib import Path

HISTORY_HELPERS = ("find_chat", "search_chats", "read_chat")
BACKGROUND_HELPERS = ("read_file", "list_dir", "grep", "glob", "write_file", "search_replace", "run_terminal_command",
                      "copy_file", "web_search", "fetch_url", *HISTORY_HELPERS)
AGENT_HELPERS = ("spawn_subagent", "get_subagent_output", "kill_subagent", "list_subagents", "search_models")
HELPERS = (*BACKGROUND_HELPERS, *AGENT_HELPERS, "monitor", "get_command_output", "kill_command",
           "search_tools", "load_skill", "read_transcript", "propose_skill", "propose_task", "todo_write",
           "remember", "recall", "forget", "create_artifact", "update_artifact", "read_artifact", "edit_artifact")
# Host changes only: the parent gates them against pending changes. Other persistent effects (including
# acknowledging a job on join) need recovery checkpoints too, but must not gate unrelated host writes.
MUTATING = ("write_file", "search_replace", "run_terminal_command", "copy_file", "monitor")
CHECKPOINTED = frozenset((*MUTATING, "kill_command", "get_command_output", "spawn_subagent", "get_subagent_output", "kill_subagent",
                          "load_skill", "propose_skill", "propose_task", "todo_write", "remember", "forget",
                          "create_artifact", "update_artifact", "edit_artifact"))
# The argument a bare string stands for: read_file("a.py"), grep("TODO").
_STRING_ARG = {"read_file": "path", "list_dir": "path", "grep": "pattern", "glob": "pattern",
               "run_terminal_command": "command", "web_search": "query", "fetch_url": "url",
               "get_subagent_output": "id", "find_chat": "query", "search_chats": "query", "read_chat": "chat",
               "get_command_output": "id", "kill_command": "id", "kill_subagent": "id", "search_models": "query",
               "search_tools": "query", "load_skill": "name", "read_artifact": "identifier", "forget": "name"}
# Every name a run's code gets from its helpers. A top-level declaration of
# one of these stays local to its run instead of replacing the helper for good.
LOCAL = (*HELPERS, "sh", "read_result", "$", "edit", "replaceLines", "write", "file", "preview", "sleep", "log", "self",
         "console")
# One call's arguments, as for a direct call (chat_generation.parsing._ARG_LIMIT_FILE).
ARG_CHARS = 400_000
# A line the worker sends: a call's arguments (JSON-escaped) or the outcome.
# Sent as UTF-8, so ARG_CHARS characters take at most 4 bytes each.
MESSAGE_LIMIT = 4 * 1024 * 1024
# A line the parent sends: a helper's result (read_file returns up to 2 MB).
REPLY_LIMIT = 64 * 1024 * 1024
# What the outcome carries back: the shaped value is within the run's budget;
# the uncut one (kept for read_result) and the console output stop here. Even
# escaped as \u pairs, a value this long still fits one MESSAGE_LIMIT line.
RESULT_CHARS = 300_000
LOG_CHARS = 10_000
# Of the code's names the outcome lists (kept, used, held), how many and how long (app/code_mode.py HELD_MAX, _HELD_NAME).
NAMES = 200
NAME_CHARS = 64
# The output an sh failure carries: its tail, so its message and stack fit LOG_CHARS.
SH_TAIL = 8_000
# What a failed run keeps of its calls' results for the next run (lastCalls), in characters.
LAST_CALLS_CHARS = 8_000_000
# CPU seconds per run (overlapping runs share an allowance), and for the
# kernel's whole life: past that it ends and the chat's next run starts fresh.
CPU_SECONDS = 120
KERNEL_CPU_SECONDS = 1800
ACORN = Path(__file__).with_name("vendor") / "acorn.js"
SOURCE = "code.js"
# What __fuse_transform puts before a last expression, on its line.
RETURN = "return ("
_FIX = "Fix the code and call run_code again."
SANDBOX_FAILED = "run_code unavailable: sandbox could not be set up"
# The worker's root once confined: an empty directory only root may change.
CODE_ROOT = "/run/fuse-code-root"

PRELUDE = r"""(() => {
// Strict: a stack trace hands the code no function of ours.
"use strict";
// The code may replace any of these for its whole REPL: what follows keeps the ones the context started with.
const {Array, Boolean, Error, Map, Math, Number, Object, Promise, RangeError, Set, String, Symbol, TypeError, WeakMap, WeakSet} = globalThis;
const JSON = {parse: globalThis.JSON.parse, stringify: globalThis.JSON.stringify};
const then = Promise.prototype.then;
const mapEntries = Map.prototype.entries;
const call = globalThis.__fuse_call;
delete globalThis.__fuse_call;
const acorn = globalThis.acorn;
delete globalThis.acorn;
for (const name of ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Atomics", "SharedArrayBuffer", "WebAssembly"]) {
  try { delete globalThis[name]; } catch (_) {}
  globalThis[name] = undefined;
}
globalThis.require = (name) => {
  throw new Error(`require(${JSON.stringify(String(name))}) is not available: run_code is not Node.js. ` +
    "Read files with `const text = await read_file(\"src/app.py\")` (and list_dir, glob, grep, write_file, search_replace, " +
    "run_terminal_command, copy_file, sh and $ the same way). %FIX%");
};
const HELPERS = %HELPERS%;
const LOCAL = new Set(%LOCAL%);
const RETURN = %RETURN%;
const plain = (v) => v !== null && typeof v === "object" && [Object.prototype, null].includes(Object.getPrototypeOf(v));
const isText = (x) => typeof x === "string" && x.includes("\n");

class ShellOutput {
  constructor(r, command, note) {
    this.stdout = String(r.output || "");
    this.exitCode = typeof r.exit_code === "number" ? r.exit_code : null;
    this.exit_code = this.exitCode;
    this.status = String(r.status || "");
    if (r.id) this.id = r.id;
    if (this.status === "running") this.running = {id: r.id};
    if (note) this.note = note;
    this.output = this.stdout + (this.exitCode ? `\n[exit ${this.exitCode}]` : "") + (note ? `\n[${note}]` : "");
  }
  text() { return this.stdout; }
  lines() { const l = this.stdout.split("\n"); if (l.length && l[l.length - 1] === "") l.pop(); return l; }
  json() { return JSON.parse(this.stdout); }
  toJSON() { return this.output; }
  // In a template, as the shell's own $(…) gives it: without its last newline.
  toString() { return this.stdout.replace(/\n$/, ""); }
}
const flat = (x) => x instanceof ShellOutput ? x.output : x;

// One JSON form for the return value and console.log, for what JSON drops or refuses.
let settlingPromise = false;
const isThenable = (v) => v !== null && typeof v === "object" && typeof v.then === "function";
const mapJson = (v) => {
  const items = [...mapEntries.call(v)];
  return items.every(([mk]) => typeof mk === "string") ? Object.fromEntries(items) : items;
};
const json = (k, v) => isThenable(v) ? (settlingPromise = true, "[object Promise]")
  : v instanceof Error ? String(v) : v instanceof Map ? mapJson(v)
  : v instanceof Set ? [...v] : typeof v === "bigint" ? String(v) : v;
// An object's entries as [label, text, key, multi-line]; keys JSON leaves out (undefined, functions) are left out.
const fields = (v) => Object.entries(v).map(([k, x]) => isText(x) ? [`--- ${k} ---\n`, x, k, true] : [`${k}: `, JSON.stringify(x, json), k, false])
  .filter((f) => f[1] !== undefined);
// The returned value as text: an object holding multi-line text shows one entry
// per line, that text raw under a --- key --- line; anything else is JSON.
const textParts = (v) => plain(v) && Object.values(v).some(isText) ? fields(v) : null;
const render = (v, parts = textParts(v)) => {
  if (typeof v === "string") return v;
  if (!parts) return JSON.stringify(v, json, 2);
  return parts.map((f) => f[0] + f[1]).join("\n");
};
// Head and tail of a text over n characters, with a marker where the middle went
// that says which characters those are: one slice of a variable holding the text
// (sliceable: the part is that text itself, not its JSON) gets exactly them.
const cut = (s, n, key, sliceable) => {
  if (s.length <= n) return s;
  const keep = Math.max(0, n - 210 - (key === undefined ? 0 : key.length));
  let head = Math.ceil(keep * 0.6), end = s.length - (keep - head);
  // Leave whole surrogate pairs inside the missing slice; the pipe replaces lone halves with U+FFFD.
  if (head && s.codePointAt(head - 1) > 0xffff) head--;
  if (s.codePointAt(end - 1) > 0xffff) end++;
  const from = key === undefined ? "" : ` from ${key}`;
  const how = sliceable ? `a variable holding this text has them as .slice(${head}, ${end}); return that slice in one snippet`
    : "filter or slice the data in its variable and return less of it";
  return s.slice(0, head) + `\n[… characters ${head}-${end} of ${s.length} cut${from}: ${how} instead of reading it again …]\n` + s.slice(end);
};
// Only a top-level string gets the whole budget to itself. Plain objects
// with multi-line text share it fairly across keys, each capped at `part`.
// Other JSON results count as one part, even when they contain strings.
const shape = (v, budget, part) => {
  const parts = textParts(v), full = render(v, parts);
  if (full === undefined) return [full, full];
  if (typeof v === "string") return [cut(full, budget, undefined, true), full];
  if (!parts) return [cut(full, Math.min(budget, part)), full];
  if (full.length <= budget && parts.every((p) => p[1].length <= part)) return [full, full];
  const order = parts.map((_, i) => i).sort((a, b) => parts[a][1].length - parts[b][1].length);
  let left = budget, out = 0;
  const share = [];
  order.forEach((i, k) => {
    const [label, text, key] = parts[i], s = Math.min(text.length, part, Math.floor(left / (order.length - k)) - label.length - 1);
    // A cut to under 200 characters of its own is mostly marker: the part is left out and counted instead.
    if (s < text.length && s < 410 + key.length) { share[i] = -1; out += 1; } else { share[i] = s; left -= s + label.length + 1; }
  });
  const shown = parts.flatMap((p, i) => share[i] < 0 ? [] : [p[0] + cut(p[1], share[i], p[2], p[3])]);
  if (out) shown.push(`[… ${out} of ${parts.length} keys left out to fit the budget: return fewer keys, or filter the data in its variable …]`);
  return [shown.join("\n"), full];
};

// Exit 1 that means "no match" or "they differ": only for one pipeline whose last
// command is one of these (or after one simple `cd <dir> &&` when cd did not fail).
// After any other && or ; an exit 1 may be an earlier command's.
const NO_MATCH = /^(?:grep|egrep|fgrep|rg|diff|test|\[|git\s+(?:diff|grep))(?:\s|$)/;
const CD_PREFIX = /^cd\s+(?:\S+)\s*&&\s*/;
const CD_ERR = /\bcd:|no such file|not a directory|cannot find/i;
const ROBOCOPY = /^robocopy(?:\.exe)?(?:\s|$)/i;
// The command with each quoted or escaped character (quotes included) as "_", by bash's rules:
// what is left is what bash reads as operators.
const unquoted = (s) => {
  let out = "", q = "";
  for (let i = 0; i < s.length; i++) {
    const c = s[i];
    if (q) { if (c === q) q = ""; else if (q === '"' && c === "\\") { i++; out += "_"; } out += "_"; }
    else if (c === "\\" && s[i + 1] === "\n") i++;
    else if (c === "\\") { i++; out += "__"; }
    else if (c === "#" && (!out || /[ \t\n;|&()<>]/.test(out.at(-1)))) {
      while (i + 1 < s.length && s[i + 1] !== "\n") i++;
    } else if (c === "'" || c === '"') { q = c; out += "_"; }
    else out += c;
  }
  return out;
};
const stripSafeCd = (top, out) => {
  const m = CD_PREFIX.exec(top.trimStart());
  return m && !CD_ERR.test(String(out || "")) ? top.trimStart().slice(m[0].length) : top;
};
const noMatch = (top) => {
  if (/&&|\|\||[;&\n]/.test(top)) return false;
  if (/^!(?:\s|$)/.test(top.trimStart())) return false;
  const parts = top.split("|").map((s) => s.trim()).filter(Boolean);
  const last = (parts.length ? parts[parts.length - 1] : "").replace(/^(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*/, "");
  return NO_MATCH.test(last);
};
const okExitNote = (command, code, out) => {
  if (typeof code !== "number" || code < 1 || code > 7) return "";
  // Bash also exits 1 when opening a redirect fails, before the search starts.
  const clean = unquoted(String(command)).replace(/>(?:&[012]|[ \t]*\/dev\/null)(?=$|[\s|;&<>])/g, "");
  if (/[<>`]|\$\(/.test(clean)) return "";
  const top = stripSafeCd(clean, out);
  if (code === 1 && noMatch(top)) return "exit 1 here means no match (or a difference), not an error";
  if (!/[;&\n|]/.test(top) && ROBOCOPY.test(top.trimStart())) {
    return `robocopy exit ${code} means success (files copied/checked), not an error`;
  }
  return "";
};
// Text $`…` splices as written: only $.raw(s), never a value that merely has a raw key.
class Raw { constructor(s) { this.s = String(s); } }
// PowerShell also takes the curly quotes for its own.
const PS_SINGLE = "'\u2018\u2019\u201A\u201B", PS_DOUBLE = '"\u201C\u201D\u201E';
// Where a template's text leaves PowerShell: outside quotes (""), in '…' or in "…", whether it ends in
// a ` that escapes what comes next, and whether in a bare $ within "…".
const quoteState = (text, state) => {
  let i = 0, dollar = false, variable = -1;
  for (; i < text.length; i++) {
    const c = text[i];
    dollar = state === '"' && c === "$";
    if (dollar) variable = i;
    if (state === "'") { if (PS_SINGLE.includes(c)) { if (PS_SINGLE.includes(text[i + 1])) i++; else state = ""; } }
    else if (state === '"') { if (c === "`") i++; else if (PS_DOUBLE.includes(c)) { if (PS_DOUBLE.includes(text[i + 1])) i++; else state = ""; } }
    else if (c === "`") i++;
    else if (PS_SINGLE.includes(c)) state = "'";
    else if (PS_DOUBLE.includes(c)) state = '"';
  }
  const tail = variable < 0 ? "" : text.slice(variable + 1);
  return [state, i > text.length, dollar, state === '"' && /^(?:[\p{L}\p{N}_]+:)?[\p{L}\p{N}_?]+$/u.test(tail) ? tail : ""];
};
// A value as literal text where it lands: a quoted word of its own outside quotes,
// escaped for the quote (or the unquoted heredoc, "<<") it sits in otherwise.
const ESCAPE = {
  bash: {"": (s) => "'" + s.replace(/'/g, "'\\''") + "'", "'": (s) => s.replace(/'/g, "'\\''"),
         '"': (s) => s.replace(/[\\"$`]/g, "\\$&"), "$'": (s) => s.replace(/[\\']/g, "\\$&"),
         "<<": (s) => s.replace(/[\\$`]/g, "\\$&")},
  powershell: {"": (s) => "'" + s.replace(/['\u2018\u2019\u201A\u201B]/g, "$&$&") + "'",
               "'": (s) => s.replace(/['\u2018\u2019\u201A\u201B]/g, "$&$&"),
               '"': (s) => s.replace(/[`"$\u201C\u201D\u201E]/g, "`$&")},
};
const refuse = (why) => { throw new TypeError("cannot interpolate into this $`...` shell command: " + why); };
const powershellText = () => {
  let state = "", escaped = false, dollar = false, variable = "";
  const place = (s, out) => {
    if (escaped) refuse("the ` right before the value would escape the value's quoting. Write `` for a literal `, or make it part of the value.");
    // A bare $ before the value would make it a name or a $(…).
    if (dollar) out = out.slice(0, -1) + "`$";
    if (variable && (!s || /^[\p{L}\p{N}_?:]/u.test(s))) out = out.slice(0, -variable.length) + "{" + variable + "}";
    dollar = false;
    return out + ESCAPE.powershell[state](s);
  };
  return {read: (text) => { [state, escaped, dollar, variable] = quoteState(text, state); }, place};
};
// Bash drops each \<newline> before it reads on, but not in '…', $'…', a comment or a quoted heredoc: the first index
// from i that is not in one.
const joined = (text, i) => {
  while (text[i] === "\\" && text[i + 1] === "\n") i += 2;
  return i;
};
// The same as powershellText for bash, as a stack of what is open where the text ends, innermost last. at: "" a command (sub: up to its
// ")", tick: up to its "`"), "'", '"' and "$'" quotes, "${" (within "…": '"${'), "((" arithmetic, "#" a comment,
// "<<" the bodies of docs, the heredocs its line opened.
const command = (more) => Object.assign({at: "", word: "", depth: 0, cases: 0, docs: []}, more);
const bashText = () => {
  const open = [command()];
  // The text so far ends in a bare $ (any \<newline> after it aside), in a heredoc's delimiter, or in a \ that escapes
  // what comes next.
  let dollar = false, naming = false, escaped = false, variable = "";
  const heredoc = (docs, text, i) => {
    i = joined(text, i);
    const doc = {word: "", literal: false, tabs: text[i] === "-"};
    if (doc.tabs) i = joined(text, i + 1);
    while (text[i] === " " || text[i] === "\t") i = joined(text, i + 1);
    for (; i < text.length && !/[\s;|&()<>]/.test(text[i]); i++) {
      const c = text[i];
      if (c === "'" || c === '"') {
        const at = text.indexOf(c, i + 1), end = at < 0 ? text.length : at;
        const quoted = text.slice(i + 1, end);
        doc.word += c === '"' ? quoted.replace(/\\\n/g, "") : quoted;
        i = end;
      } else if (c === "\\" && text[i + 1] === "\n") { i++; continue; }
      else if (c === "\\") doc.word += text[++i] || "";
      else { if (c !== "$" || !/['"]/.test(text[joined(text, i + 1)])) doc.word += c; continue; }
      doc.literal = true;
    }
    naming = i >= text.length;
    docs.push(doc);
    return i - 1;
  };
  // A piece of a heredoc's body; returns its last index. Bash looks for the delimiter in the lines as they stand.
  const body = (top, text, i, value) => {
    const doc = top.docs[0], c = text[i];
    // Within $(…) the delimiter also ends it with the closing ) right behind.
    if (c === "\n" || (c === ")" && open[open.length - 2].sub)) {
      if ((doc.tabs ? top.line.replace(/^\t+/, "") : top.line) === doc.word) {
        if (top.mixed || value) refuse(`a line of a value is ${doc.word}, which would end the heredoc there. Use another delimiter, or write the text to a file.`);
        top.docs.shift();
        top.live = false;
        if (!top.docs.length || c === ")") { open.pop(); return c === ")" ? i - 1 : i; }
      }
      if (c === "\n") { top.line = ""; top.mixed = false; return i; }
    }
    if (value) top.mixed = true;
    if (!doc.literal && c === "\\") {
      if (text[i + 1] !== "\n") top.line += text.slice(i, i + 2);
      return i + 1;
    }
    if (!doc.literal && (c === "`" || c === "$")) {
      const on = joined(text, i + 1);
      if (c === "`" || /[({[]/.test(text[on])) top.live = true;
      else dollar = on === text.length;
      top.line += c;
      return i;
    }
    let end = i + 1;
    while (end < text.length && !(doc.literal ? /[\n)]/ : /[\n)\\`$]/).test(text[end])) end++;
    top.line += text.slice(i, end);
    return end - 1;
  };
  const read = (text, value = false) => {
    let variableAt = -1;
    if (text) dollar = naming = false;
    let i = 0;
    for (; i < text.length; i++) {
      const c = text[i];
      let on = i + 1, next = text[on];
      if (c === "`" || c === "\\") {
        // The first bare ` ends `…`, whatever is open inside it.
        const tick = open.findLastIndex((f) => f.tick);
        if (tick >= 0 && c === "`") { open.length = tick; continue; }
        // The shell takes these \ off before it reads the command, so what is open after one is not known here.
        if (tick >= 0 && (next === undefined || /["$`\\]/.test(next))) open[tick].unsure = true;
        if (tick >= 0 && /[$`\\]/.test(next)) { i++; continue; }
      }
      let top = open[open.length - 1];
      if (top.at === "#") {
        if (c !== "\n") continue;
        open.pop();
        top = open[open.length - 1];
      }
      const at = top.at, double = at === '"' || at === '"${';
      if (at === "<<") { i = body(top, text, i, value); continue; }
      if (at === "'") { if (c === "'") open.pop(); continue; }
      if (c === "\\" && next === "\n" && at !== "$'") { i++; continue; }
      // The character bash reads after this one, and its index.
      if (c !== "\\") { on = joined(text, on); next = text[on]; }
      const ends = at === "" && /[\s;|&()<>]/.test(c);
      if (c === "#" && at === "" && !top.word) { open.push({at: "#"}); continue; }
      if (at === "" && !ends) top.word += c;
      if (c === "\\") i++;
      else if (at === "$'") { if (c === "'") open.pop(); }
      else if (c === "$") {
        if (next === "$") i = on;
        else if (next === "(") {
          const inner = joined(text, on + 1), sum = text[inner] === "(";
          open.push(sum ? {at: "((", depth: 0, sub: true} : command({sub: true}));
          i = sum ? inner : on;
        } else if (next === "{") { open.push({at: double ? '"${' : "${"}); i = on; }
        else if (next === "'" && !double) { open.push({at: "$'"}); i = on; }
        else {
          dollar = next === undefined;
          if (double && /^[A-Za-z_]$/.test(next)) variableAt = on;
        }
      } else if (c === "`") open.push(command({tick: true}));
      else if (c === '"') { if (at === '"') open.pop(); else open.push({at: '"'}); }
      else if (c === "'" && !double) open.push({at: "'"});
      else if (at === "${" || at === '"${') { if (c === "}") open.pop(); }
      else if (at === "((") {
        if (c === "(") top.depth++;
        else if (c === ")" && top.depth) top.depth--;
        else if (c === ")") {
          open.pop();
          if (next === ")") i = on;
          // No arithmetic but a ( … ) that starts with another: one of the two is still open.
          else if (top.sub) open.push(command({sub: true}));
          else open[open.length - 1].depth++;
        }
      } else if (ends) {
        const word = top.word;
        top.word = "";
        // The ) of a case's pattern closes nothing.
        if (word === "case") top.choosing = true;
        else if (word === "in" && top.choosing) { top.cases++; top.choosing = false; }
        else if (word === "esac" && top.cases) top.cases--;
        if (/[;|&]/.test(c)) top.choosing = false;
        if (c === "\n" && top.docs.length) { open.push({at: "<<", docs: top.docs, line: "", mixed: false, live: false}); top.docs = []; }
        else if (c === "(" && next === "(" && !word) { open.push({at: "((", depth: 0}); i = on; }
        else if (c === "(") top.depth++;
        else if (c === ")" && top.depth) top.depth--;
        else if (c === ")" && top.sub && !top.cases) open.pop();
        else if (c === "<" && next === "<") {
          const third = joined(text, on + 1);
          i = text[third] === "<" ? third : heredoc(top.docs, text, third);
        }
      }
    }
    variable = variableAt < 0 ? "" : text.slice(variableAt).replace(/\\\n/g, "");
    escaped = i > text.length;
  };
  const place = (s, out) => {
    const top = open[open.length - 1], at = top.at;
    if (naming) refuse("a value cannot be a heredoc's delimiter. Write the delimiter out.");
    if (open.some((f) => f.tick) && (dollar || /[`\\"]/.test(s) || (s.includes("$") && ['"', '"${', "<<"].includes(at)))) {
      refuse("inside `…` the shell reads a value's \", \\, $ and ` again. Use $(…).");
    }
    if (open.some((f) => f.unsure)) refuse("inside `…` the shell reads the \\ before the value again, which can undo the value's quoting. Use $(…).");
    if (escaped) refuse("the \\ right before the value would escape the value's quoting. Write \\\\ for a literal \\, or make it part of the value.");
    if (open.findLast((f) => ["", "((", "<<", "#"].includes(f.at)).at === "((" && !/^\s*-?\d+\s*$/.test(s)) {
      refuse("the shell would evaluate the value as arithmetic. Only a whole number can go there.");
    }
    if (at === '"${' && s.includes("'")) refuse("the shell reads a value's ' as a quote within \"${…}\". Set a variable to it first.");
    if (at === "#" && s.includes("\n")) refuse("the value's second line would end the comment and run.");
    if (at === "<<" && top.live) {
      refuse("this heredoc has a $(…), ${…} or `…` before the value, so the shell may run the value. Write the text to a "
        + "file, or quote the delimiter (<<'EOF'): that body is literal and takes a value as it is.");
    }
    const own = at === "((" || (at === "<<" && top.docs[0].literal) ? s
      : ESCAPE.bash[at === '"${' ? '"' : at === "${" || at === "#" ? "" : at](s);
    // A bare $ before the value would make it a name, a $(…) or a $'…'.
    if (dollar) out = out.replace(/\$((?:\\\n)*)$/, (_, gap) => "\\$" + gap);
    // Close and reopen double quotes so a suffix cannot extend $NAME.
    if (/^\w+$/.test(variable) && (!s || /^\w/.test(s))) out += '""';
    dollar = false;
    if (at === "") top.word += "'";
    if (at === "<<") read(own, true);
    return out + own;
  };
  return {read, place};
};
// A $`…` template as the command for this shell: the text as written, each value as literal text.
const fill = (texts, values, kind) => {
  const shell = kind === "powershell" ? powershellText() : bashText();
  let out = "", text = "";
  const add = (v) => {
    if (v instanceof Raw) { text += v.s; return; }
    if (v === undefined) throw new TypeError("cannot interpolate undefined into $`...` shell command; define the variable or check it first.");
    if (isThenable(v)) throw new TypeError("cannot interpolate an unawaited Promise into $`...` shell command; await it first.");
    if (Array.isArray(v)) { v.forEach((x, i) => { if (i) text += " "; add(x); }); return; }
    shell.read(text);
    out = shell.place(String(v), out + text);
    text = "";
  };
  texts.forEach((s, i) => { text += s; if (i < values.length) add(values[i]); });
  shell.read(text);
  return out + text;
};
const shError = (command, what, out) => {
  let line = String(command).split(/\s+/).join(" ").trim();
  if (line.length > 80) line = line.slice(0, 80) + "…";
  const cutOut = out.length > %SH_TAIL%;
  const e = new Error(`sh ${line}: ${what}\n` + (!out ? "(no output)" : cutOut
    ? `--- output, last %SH_TAIL% of ${out.length} characters ---\n` + out.slice(-%SH_TAIL%) : "--- output ---\n" + out));
  e.__fuse_sh = true;
  return e;
};

// sh waits for chained options and Promise.all consumes a lazy $ through a thenable job.
// Reserve their places now. After those jobs, send started calls together (the parent
// gates them by host and pending replies); an unused $ never starts or blocks the rest.
const reserve = () => {
  const slot = Object.create(null);
  slot.reply = (async () => {
    await null;
    await null;
    slot.closed = true;
    if (slot.start) return slot.start();
  })();
  return slot;
};
const shell = (send, getState, track) => {
  const shellOf = (host, st = getState()) => {
    const shells = st.shells;
    return (shells[String(host || "").trim().toLowerCase()] || shells[""]) === "powershell" ? "powershell" : "bash";
  };
  class ShellPromise {
    #state;
    #slot;
    constructor(build, opts) {
      this.build = build; this.opts = Object.assign({}, opts); this.throwing = true; this.started = null;
      this.stack = stackNow(20);
      this.#state = getState();
      this.#slot = reserve();
      this.#state.unstarted.add(this);
    }
    preview() {
      try { return String(this.build(shellOf(this.opts.host, this.#state))).split(/\s+/).join(" ").trim().slice(0, 120); } catch (_) { return "$(...)"; }
    }
    nothrow() { this.throwing = false; return this; }
    throws(on) { this.throwing = on !== false; return this; }
    quiet() { return this; }
    timeout(ms) { this.opts.timeout = ms; return this; }
    cwd(dir) { this.opts.cwd = dir; return this; }
    host(name) { this.opts.host = name; return this; }
    env(names) { this.opts.env = names; return this; }
    background() { this.opts.background = true; return this; }
    start() {
      if (!this.started) {
        this.#state.unstarted.delete(this);
        this.started = track(() => (async () => {
          const command = this.build(shellOf(this.opts.host, this.#state));
          // nothrow goes with the call: the parent then lets the commands sent beside it run after a non-zero exit.
          const args = Object.assign({}, this.opts, {command}, this.throwing ? {} : {nothrow: true});
          const r = await send("run_terminal_command", args, this.#state, this.#slot);
          const code = typeof r.exit_code === "number" ? r.exit_code : null;
          const note = r.status === "running"
            ? `moved to the background as ${r.id} and has not finished; do not run it again: its result arrives later as a command result`
            : okExitNote(command, code, r.output);
          const out = new ShellOutput(r, command, note);
          if (r.status === "running" || code === 0 || note || !this.throwing) return out;
          const e = shError(command, code === null ? `ended with status ${r.status} and no exit code` : `exited ${code}`, out.stdout);
          Object.assign(e, {stdout: out.stdout, exitCode: code});
          throw e;
        })(), this.stack, this.#state);
      }
      return this.started;
    }
    then(a, b) { return this.start().then(a, b); }
    catch(b) { return this.start().catch(b); }
    finally(f) { return this.start().finally(f); }
    text() { return this.then((o) => o.text()); }
    lines() { return this.then((o) => o.lines()); }
    json() { return this.then((o) => o.json()); }
  }
  const $ = (first, ...rest) => {
    if (Array.isArray(first) && Array.isArray(first.raw)) {
      return new ShellPromise((kind) =>
        fill(first.raw.map((s) => s.replace(/\\`/g, "`").replace(/\\\$\{/g, "${")), rest, kind), {});
    }
    const opts = typeof rest[0] === "number" ? {timeout: rest[0]} : Object.assign({}, rest[0] || {});
    return new ShellPromise(() => String(first), opts);
  };
  $.escape = (s) => ESCAPE[shellOf("")][""](String(s));
  $.raw = (s) => new Raw(s);
  return $;
};

// Runs whose code has not settled, and per-run mutable state so helper functions defined in an earlier run
// record logs/results/failures on the calling run.
const live = new Set(), states = new Map();
const __fuse_end = (run) => { live.delete(run); states.delete(run); };
// Each run's script is its own source to V8 (run-N/%SOURCE%): the newest live run whose code is on the
// (async) stack made this call, even through a function an earlier run defined and left behind.
// Deferred shell work can lose that stack, so it keeps the state from invocation until dispatch.
const StackError = Error;
const stackNow = (depth) => {
  const limit = StackError.stackTraceLimit, prepare = StackError.prepareStackTrace;
  try {
    StackError.stackTraceLimit = depth;
    StackError.prepareStackTrace = undefined;
    return String(new StackError().stack);
  } finally {
    StackError.stackTraceLimit = limit;
    StackError.prepareStackTrace = prepare;
  }
};
// V8 follows a pending promise's sole reaction when building an async stack.
// Give retained promises a separate reaction so a later await cannot lend its
// run to abandoned work. Leave the original promise (and all aliases) intact.
const NESTED_DEPTH = 2, apart = new WeakSet();
const ignore = () => {};
const setApart = (holder, depth, scanned) => {
  // A shallower alias can reach promises beyond the first visit's depth limit.
  const previous = scanned.get(holder);
  if (previous !== undefined && previous <= depth) return;
  scanned.set(holder, depth);
  // Walk small arrays directly; a sparse array can have billions of holes.
  const array = Array.isArray(holder);
  const keys = !array ? Object.keys(holder) : holder.length <= 1000 ? null : Object.getOwnPropertyNames(holder);
  const count = keys ? keys.length : holder.length;
  for (let i = 0; i < count; i++) {
    const key = keys ? keys[i] : i;
    if (array && key === "length") continue;
    try {
      const d = Object.getOwnPropertyDescriptor(holder, key), v = d && d.value;
      if (v === null || typeof v !== "object" || apart.has(v)) continue;
      if (Object.getPrototypeOf(v) === Promise.prototype) {
        then.call(v, ignore, ignore);
        apart.add(v);
      } else if (depth < NESTED_DEPTH && (Array.isArray(v) || plain(v))) setApart(v, depth + 1, scanned);
    } catch (_) {}
  }
};
const owner = () => {
  const runs = [...stackNow(200).matchAll(/\brun-(\d+)\/%SOURCE_RE%:/g)].map((m) => Number(m[1])).filter((n) => live.has(n));
  return runs.length ? Math.max(...runs) : undefined;
};
// A helper call's promise: then(), which await, Promise.all/allSettled/race, .catch and .finally all reach,
// marks it handled, so a call that failed with no handler can be named when its run ends.
// Awaiting one runs through its then(), off V8's async stack, so its error gets the frames of the code that
// made the call (once: an edit's search_replace failure is the edit's too).
const seen = new WeakSet(), sited = new WeakSet(), parentOf = new WeakMap();
const mark = (p) => { for (let x = p; x && !seen.has(x); x = parentOf.get(x)) seen.add(x); };
const site = (e, stack) => {
  if (e instanceof Error && !sited.has(e)) {
    sited.add(e);
    try { e.stack = String(e.stack) + stack.slice(stack.indexOf("\n")); } catch (_) {}
  }
  return e;
};
class Tracked extends Promise {
  static get [Symbol.species]() { return Promise; }
  then(a, b) {
    if (typeof b === "function") { mark(this); return super.then(a, b); }
    const next = new Tracked((res, rej) => super.then(a).then(res, rej));
    parentOf.set(next, this);
    return next;
  }
}
// Runs that turned a promise into text ("[object Promise]" in a string or a call's arguments): a missing await.
const coerced = new Set();
Object.defineProperty(Promise.prototype, Symbol.toPrimitive, {value() {
  const run = owner() ?? Math.max(-1, ...live);
  if (run >= 0) coerced.add(run);
  return "[object Promise]";
}});
const helpers = (run, shells) => {
  live.add(run);
  // A call from a run that has ended goes with the live run whose code is on its stack (a function an
  // earlier run defined, called now); with none, it is code that run left going and it stops with it,
  // here, without a round trip: never as whichever run is going now.
  const ownState = {run, logs: [], results: [], kept: 0, failed: [], unstarted: new Set(), shells: shells || {}};
  states.set(run, ownState);
  // Fast path: when only this run is live, skip stack inspection; otherwise route through the calling run.
  const activeState = () => {
    if (live.size === 1 && live.has(run)) return ownState;
    return states.get(owner()) || ownState;
  };
  const say = (...parts) => {
    activeState().logs.push(parts.map((p) => p instanceof ShellOutput ? p.output : p !== null && typeof p === "object" && !(p instanceof Error)
      ? JSON.stringify(p, json) : String(p)).join(" "));
  };
  const issue = (st, name, raw, hint, slot) => {
    // A $ first awaited in a later batch joins that batch, not its expired slot.
    if (!slot || slot.closed) slot = reserve();
    slot.start = () => {
      if (!live.has(st.run)) throw new Error("Stopped: the run_code call that made it has ended: code it left running cannot call tools (await every call).");
      return call(st.run, name, raw, hint);
    };
    return slot.reply;
  };
  // The results of this run's tool calls as they finish: kept as lastCalls when the code then throws, so the
  // retry reuses them instead of calling again. Values past LAST_CALLS_CHARS are not kept.
  const subject = (a) => String(typeof a === "string" ? a : !plain(a) ? "" : a.path || a.pattern || a.command || a.query
    || (Array.isArray(a.queries) ? a.queries.join("; ") : "") || a.url || a.task_id || a.id || a.prompt || "").slice(0, 200);
  const send = async (name, args, st = activeState(), slot, meta) => {
    // Record the dispatched fields, not the caller's object after an await.
    const sent = Object.create(null);
    let bad, root, queries;
    let raw = JSON.stringify(args === undefined ? {} : args, function(k, v) {
      if (isThenable(v)) { bad ??= k || "argument"; return undefined; }
      if (root === undefined) root = v;
      else if (this === root) {
        if (k === "queries" && Array.isArray(v)) { queries = v; sent.queries = []; }
        else sent[k] = v;
      } else if (this === queries) sent.queries.push(v);
      return v;
    });
    const label = bad === undefined ? subject(typeof root === "string" ? root : sent) : "";
    if (bad !== undefined) {
      const host = plain(args) && !isThenable(args.host) ? args.host : undefined;
      raw = JSON.stringify(host === undefined ? {unawaited: true} : {host, unawaited: true});
    }
    const hint = raw?.length > %ARG_CHARS% ? JSON.stringify({host: plain(args) ? args.host : undefined}) : "";
    const rawReply = await issue(st, name, raw, hint, slot);
    const reply = JSON.parse(rawReply);
    if (bad !== undefined) throw new TypeError(`${name}: ${bad} is an unawaited Promise; await it first`);
    if (!reply.ok) throw new Error(reply.error);
    const value = reply.value;
    if (meta && typeof reply.sha256 === "string") meta.sha256 = reply.sha256;
    // $'s result has exit_code and exitCode, so this one takes both too (exitCode left out of its JSON).
    const withExitCode = (obj) => {
      if (["run_terminal_command", "get_command_output", "monitor"].includes(name) && plain(obj)) {
        Object.defineProperty(obj, "exitCode", {value: obj.exit_code, writable: true, configurable: true});
      }
      return obj;
    };
    withExitCode(value);
    if (name !== "sleep" && name !== "exists") {
      // Bound kept results across both string and object payloads; store raw JSON lazily so the happy path
      // skips deep-cloning every call result into the 64 MB V8 heap.
      if (st.kept + rawReply.length <= %LAST_CALLS_CHARS%) {
        st.kept += rawReply.length;
        const entry = {call: name, subject: label};
        if (value !== null && typeof value === "object") entry._raw = rawReply;
        else entry.value = value;
        st.results.push(entry);
      } else {
        st.results.push({call: name, subject: label, value: undefined, dropped: true});
      }
    }
    return value;
  };
  const h = {__logs: ownState.logs, log: say, console: {log: say, info: say, warn: say, error: say, debug: say}};
  // The raw bridge, as __h.__call(name, argsJson): the parent checks every call it gets, so this reaches nothing
  // the helpers do not (the tests send malformed calls through it).
  h.__call = async (name, raw) => issue(activeState(), String(name), String(raw), "");
  // What an earlier failed run kept (lastCalls): this run clears it when it succeeds without failing itself.
  h.__prev = globalThis.lastCalls;
  h.__publish = (name, fn) => {
    Object.defineProperty(fn, "name", {value: name});
    globalThis[name] = fn;
  };
  for (const [name, key] of HELPERS) {
    h[name] = async (args, more) => {
      // A string and options, merged as sh merges them: grep("TODO", {path: "src"}).
      if (typeof args === "string" && key) args = Object.assign({[key]: args}, typeof more === "object" ? more : {});
      // write_file(path, content), the habit of every file API.
      else if (name === "write_file" && typeof args === "string" && more !== undefined) args = {path: args, content: more};
      return send(name, args);
    };
  }
  // The rest of an earlier run's cut result (the parent keeps it a while).
  h.read_result = (id, opts) => send("read_result", plain(id) ? id : Object.assign({}, opts || {}, {id}));
  h.sleep = (ms) => send("sleep", {ms: Number(ms) || 0});
  // sh(command, options?): a step that must succeed. On top of run_terminal_command,
  // so the parent sees (and gates) a plain run_terminal_command call. The error
  // is marked so the parent shows the output as it is.
  // It starts one tick later, so options chained on its promise as on $'s (sh("make").cwd("app").nothrow()) land first.
  h.sh = (a, ...rest) => {
    if (Array.isArray(a) && Array.isArray(a.raw)) {
      const sp = h.$(a, ...rest), p = (async () => {
        const o = await sp;
        if (o.running) {
          const e = shError(sp.preview(), `moved to the background as ${o.running.id} and has not finished; do not run it again: its result arrives later as a command result`, o.stdout);
          e.__fuse_moved = true;
          throw e;
        }
        return sp.throwing || o.note ? o.text() : o.output;
      })();
      p.__chain = {nothrow: () => sp.nothrow(), cwd: (v) => sp.cwd(v), timeout: (v) => sp.timeout(v), host: (v) => sp.host(v), env: (v) => sp.env(v)};
      return p;
    }
    const more = rest[0];
    const raw = more === undefined ? a : Object.assign({}, typeof a === "string" || isThenable(a) ? {command: a} : a, more);
    const args = typeof raw === "string" || isThenable(raw) ? {command: raw} : Object.assign({}, raw);
    const st = activeState(), slot = reserve();
    const p = (async () => {
      await null;
      const nothrow = !!args.nothrow, command = args.command;
      if (!nothrow) delete args.nothrow;
      if (!isThenable(command) && typeof command !== "string") throw new Error('sh takes a command string, e.g. await sh("ls -la") or sh("make", {cwd: "app"}).');
      const r = await send("run_terminal_command", args, st, slot);
      const okNote = okExitNote(command, r.exit_code, r.output);
      if ((r.exit_code === 0 || okNote || nothrow) && r.status !== "running") {
        return nothrow && typeof r.exit_code === "number" && r.exit_code !== 0 && !okNote
          ? (r.output || "") + `\n[exit ${r.exit_code}]` : r.output;
      }
      const e = shError(command, r.status === "running"
        ? `moved to the background as ${r.id} and has not finished; do not run it again: its result arrives later as a command result`
        : typeof r.exit_code === "number" ? `exited ${r.exit_code}` : `ended with status ${r.status} and no exit code`, r.output || "");
      if (r.status === "running") e.__fuse_moved = true;
      throw e;
    })();
    p.__chain = {nothrow: () => { args.nothrow = true; }, cwd: (v) => { args.cwd = v; }, timeout: (v) => { args.timeout = v; },
                 host: (v) => { args.host = v; }, env: (v) => { args.env = v; }};
    return p;
  };
  const track = (fn, at, st = activeState()) => {
    const stack = at || stackNow(20), p = fn();
    const t = new Tracked((res, rej) => p.then(res, (e) => rej(site(e, stack))));
    p.catch((e) => st.failed.push([t, String((e && e.message) || e).split("\n")[0]]));
    return t;
  };
  h.$ = shell(send, () => activeState(), track);
  const writeOptions = (opts) => {
    const fields = opts && opts.host ? {host: opts.host} : {};
    if (opts && opts.project_root !== undefined) fields.project_root = opts.project_root;
    return fields;
  };
  h.edit = async (path, a, b, c) => {
    const opts = (Array.isArray(a) ? b : c) || {};
    const args = Array.isArray(a)
      ? {path, edits: a.map(([o, n]) => ({old_string: o, new_string: n, replace_all: !!opts.all}))}
      : {path, old_string: a, new_string: b, replace_all: !!opts.all};
    try {
      const receipt = await h.search_replace(Object.assign(args, writeOptions(opts)));
      const m = /\((\d+) replacements?/.exec(receipt);
      return {ok: true, replacements: m ? Number(m[1]) : (args.edits ? args.edits.length : 1)};
    } catch (e) {
      if (opts.soft) return {ok: false, replacements: 0, error: e.message};
      throw e;
    }
  };
  // Lines start..end (1-based, inclusive) become text; end = start - 1 inserts before line start. Sent as an
  // exact search_replace of those lines, widened with neighbouring lines until it is unique, so a file that
  // changed fails instead of taking the text in the wrong place, and the old text is never written out.
  h.replaceLines = async (path, start, end, text, opts) => {
    opts = opts || {};
    const host = opts.host ? {host: opts.host} : {};
    start = Number(start);
    end = Number(end);
    if (typeof path !== "string" || !Number.isInteger(start) || !Number.isInteger(end) || typeof text !== "string")
      throw new Error("replaceLines takes (path, start, end, text, {expect?, host?}): whole line numbers from grep or a read, "
        + "and the new lines as one string, e.g. await replaceLines(\"a.py\", 10, 12, \"new lines\").");
    const readMeta = {};
    const body = String(await send("read_file", Object.assign({path}, host), activeState(), undefined, readMeta));
    const lines = body.split("\n");
    const n = body === "" ? 0 : body.endsWith("\n") ? lines.length - 1 : lines.length;
    const shown = (a, b) => lines.slice(Math.max(0, a - 1), Math.min(n, b)).map((l, i) => (Math.max(1, a) + i) + ": " + l.replace(/\r$/, "")).join("\n");
    if (start < 1 || start > n + 1 || end < start - 1 || end > n)
      throw new Error("replaceLines " + path + ": lines " + start + "-" + end + " are outside its " + n
        + " lines (end = start - 1 inserts before line start).");
    if (opts.expect !== undefined) {
      const region = end >= start ? lines.slice(start - 1, end) : lines.slice(Math.max(0, start - 2), start);
      const normRegion = region.map((l) => l.replace(/\r$/, "")).join("\n");
      const normExpect = String(opts.expect).replace(/\r\n/g, "\n");
      if (!normRegion.includes(normExpect))
        throw new Error("replaceLines " + path + ": lines " + start + "-" + end + " do not contain " + JSON.stringify(String(opts.expect))
          + "; the file changed or the numbers are off. Lines " + Math.max(1, start - 2) + "-" + Math.min(n, end + 2) + " now:\n"
          + shown(start - 2, end + 2));
    }
    const eol = body.includes("\r\n") ? "\r" : "";
    const fresh = text === "" ? [] : text.replace(/\r\n/g, "\n").replace(/\n$/, "").split("\n").map((l) => l + eol);
    const count = (s) => { let c = 0; for (let i = body.indexOf(s); i >= 0 && c < 2; i = body.indexOf(s, i + 1)) c++; return c; };
    let lo = start - 1, hi = end, steps = 0;
    const old = () => lines.slice(lo, hi).join("\n");
    // Context: at least one neighbouring line on each side when available, more until the old text is unique.
    while ((hi === lo || (lo === start - 1 && hi === end) || count(old()) !== 1) && (lo > 0 || hi < lines.length)) {
      if (++steps > 200) throw new Error("replaceLines " + path + ": lines " + start + "-" + end + " are not unique enough to place safely; "
        + "use edit() with more context.");
      if (lo > 0) lo--;
      if (hi < lines.length) hi++;
    }
    const updated = [...lines.slice(lo, start - 1), ...fresh, ...lines.slice(end, hi)];
    // split("\n") leaves the CR on each terminated line. At an unterminated EOF,
    // appending terminates the old last line and deleting exposes a new last line.
    if (end === lines.length && (updated.at(-1) === "" || updated.at(-1) === eol)) updated.push("");
    if (eol && end === lines.length && updated.length) {
      if (start > n && fresh.length) updated[n - lo - 1] += eol;
      updated[updated.length - 1] = updated[updated.length - 1].replace(/\r$/, "");
    }
    const before = old(), after = updated.join("\n");
    const done = {ok: true, from: start, to: start + fresh.length - 1};
    if (before === after) return done;
    const guard = readMeta.sha256 ? {_expected_sha256: readMeta.sha256} : {};
    if (before === "") {
      try {
        await send("write_file", Object.assign({path, content: after}, writeOptions(opts), guard));
      } catch (e) {
        throw new Error("replaceLines " + path + ": lines " + start + "-" + end + " changed between its read and its edit (another "
          + "edit in flight? await each edit before the next): " + String(e.message).split("\n")[0]);
      }
      return done;
    }
    try {
      await send("search_replace", Object.assign({path, old_string: before, new_string: after}, writeOptions(opts), guard));
    } catch (e) {
      throw new Error("replaceLines " + path + ": lines " + start + "-" + end + " changed between its read and its edit (another "
        + "edit in flight? await each edit before the next): " + String(e.message).split("\n")[0]);
    }
    return done;
  };
  h.write = async (path, content, opts) => {
    const text = content === undefined || (typeof content === "object" && !(content instanceof ShellOutput)) ? content : String(content);
    await h.write_file(Object.assign({path, content: text}, writeOptions(opts)));
    // UTF-8 bytes; a lone surrogate goes over JSON as U+FFFD, 3 bytes.
    let bytes = 0;
    for (const c of text) { const n = c.codePointAt(0); bytes += n < 0x80 ? 1 : n < 0x800 ? 2 : n < 0x10000 ? 3 : 4; }
    return bytes;
  };
  h.file = (path, opts) => {
    const host = opts && opts.host ? {host: opts.host} : {};
    const text = () => h.read_file(Object.assign({path}, host));
    return {
      name: path,
      text,
      lines: () => track(async () => { const l = (await text()).split("\n"); if (l.length && l[l.length - 1] === "") l.pop(); return l; }),
      json: () => track(async () => JSON.parse(await text())),
      slice: (offset, limit) => {
        if (limit !== undefined && limit !== null) {
          const n = Number(limit);
          if (!Number.isFinite(n) || n < 0) return track(async () => { throw new RangeError("file().slice limit must be a non-negative number"); });
          if (n < 1) return track(async () => "");
          return h.read_file(Object.assign({path, offset: offset || 1, limit: Math.floor(n)}, host));
        }
        return h.read_file(Object.assign({path, offset: offset || 1}, host));
      },
      exists: () => track(() => send("exists", Object.assign({path}, host))),
    };
  };
  h.preview = (value, n) => {
    const s = typeof value === "string" ? value : value instanceof ShellOutput ? value.output : String(render(value));
    let end = n === undefined ? 200 : Math.max(0, Math.floor(Number(n) || 0));
    if (s.length <= end) return s;
    if (end && s.codePointAt(end - 1) > 0xffff) end--;
    return s.slice(0, end) + ` … [${s.length} characters]`;
  };
  h.self = Object.assign(Object.create(globalThis), {log: say});
  for (const name of [...HELPERS.map(([n]) => n), "sh", "edit", "replaceLines", "write", "read_result"]) {
    const made = h[name];
    h[name] = (...args) => {
      let p;
      const t = track(() => (p = made(...args)));
      if (p.__chain) {
        // sh resolves to its output text, and takes $'s chained options and readers.
        for (const [k, set] of Object.entries(p.__chain)) t[k] = (v) => { set(v); return t; };
        t.text = () => t;
        t.lines = () => t.then((s) => { const l = s.split("\n"); if (l.length && l[l.length - 1] === "") l.pop(); return l; });
        t.json = () => t.then((s) => JSON.parse(s));
      }
      return t;
    };
  }
  const NOTE_CAP = 50;
  const materialize = (items) => items.map((c) => {
    if (!("_raw" in c)) return c;
    const v = JSON.parse(c._raw).value;
    if (["run_terminal_command", "get_command_output", "monitor"].includes(c.call) && plain(v)) {
      Object.defineProperty(v, "exitCode", {value: v.exit_code, writable: true, configurable: true});
    }
    return {call: c.call, subject: c.subject, value: v};
  });
  h.__keep = () => {
    if (!ownState.results.length) return {};
    globalThis.lastCalls = materialize(ownState.results);
    const dropped = ownState.results.filter((c) => c.dropped).length;
    return {kept_calls: ownState.results.length - dropped, dropped_calls: dropped};
  };
  h.__results = () => materialize(ownState.results);
  // The calls of this run that failed while nothing awaited them: capped so a loop cannot overflow the pipe.
  h.__unhandled = () => {
    const all = ownState.failed.filter(([t]) => !seen.has(t));
    return all.length ? {items: all.slice(0, NOTE_CAP).map(([, m]) => String(m).slice(0, 300)), total: all.length} : undefined;
  };
  // $ commands constructed in this run whose start() never ran (never awaited or returned).
  h.__unstarted = () => {
    const all = [...ownState.unstarted];
    return all.length ? {items: all.slice(0, NOTE_CAP).map((sp) => sp.preview()), total: all.length} : undefined;
  };
  return h;
};

// The names a binding pattern declares.
const names = (p, out) => {
  if (!p) return out;
  if (p.type === "Identifier") out.push(p.name);
  else if (p.type === "ObjectPattern") for (const q of p.properties) names(q.type === "RestElement" ? q.argument : q.value, out);
  else if (p.type === "ArrayPattern") for (const q of p.elements) names(q, out);
  else if (p.type === "RestElement") names(p.argument, out);
  else if (p.type === "AssignmentPattern") names(p.left, out);
  return out;
};
// REPL semantics for one run's code, keeping its line and column numbers for
// stack lines: top-level const/let/var, function and class declarations become
// globals of the context (so the next run sees them), and a last expression
// statement is the run's value. Names of the run's helpers stay local. What
// cannot go in place goes on the wrapper's line before the code ("head").
const __fuse_transform = (source) => {
  const code = JSON.parse(source);
  let ast;
  try {
    ast = acorn.parse(code, {ecmaVersion: "latest", sourceType: "script", allowAwaitOutsideFunction: true,
                             allowReturnOutsideFunction: true, locations: true});
  } catch (e) {
    const at = e.loc ? ` (line ${e.loc.line}, column ${e.loc.column + 1})` : "";
    return JSON.stringify({ok: false, error: `SyntaxError: ${String(e.message).replace(/ \(\d+:\d+\)$/, "")}${at}`});
  }
  const identifiers = new Set();
  const badAwait = (node) => {
    if (!node || typeof node !== "object") return null;
    if (node.type === "Identifier") identifiers.add(node.name);
    if (node.type === "AwaitExpression" && node.argument) {
      const arg = node.argument;
      if (arg.type === "TemplateLiteral") {
        const first = (arg.quasis && arg.quasis[0] && arg.quasis[0].value.raw) || "";
        return first.startsWith("$")
          ? "await `$...` is a plain string and runs nothing; put $ before the backtick: await $`...`"
          : "await on a plain template string runs nothing; run a shell command with await $`...` or await sh(`...`)";
      }
      if (arg.type === "Literal" && typeof arg.value === "string") {
        return "await on a plain string runs nothing; run a shell command with await sh(...) or await $`...`";
      }
    }
    if (node.type === "MemberExpression" && !node.computed && node.object && node.object.type === "TemplateLiteral"
        && node.property && node.property.type === "Identifier"
        && ["then", "catch", "finally", "nothrow", "cwd", "timeout", "host", "env", "background", "text", "lines", "json"].includes(node.property.name)) {
      const first = (node.object.quasis && node.object.quasis[0] && node.object.quasis[0].value.raw) || "";
      if (first.startsWith("$")) {
        return "a backtick string starting with `$` is a plain string, not a shell command; put $ before the backtick: $`...`";
      }
      return `a plain template string has no .${node.property.name}(); put $ before the backtick to run a shell command: $\`...\``;
    }
    for (const k of Object.keys(node)) {
      if (k === "loc" || k === "start" || k === "end") continue;
      const v = node[k];
      if (Array.isArray(v)) {
        for (const item of v) { const err = badAwait(item); if (err) return err; }
      } else if (v && typeof v === "object" && v.type) {
        const err = badAwait(v);
        if (err) return err;
      }
    }
    return null;
  };
  const bad = badAwait(ast);
  if (bad) return JSON.stringify({ok: false, reject: `SyntaxError: ${bad}`});
  let helper = "__h", suffix = 0;
  while (identifiers.has(helper)) helper = "__h" + ++suffix;
  const edits = [], hoisted = new Map(), kept = [], declared = [];
  // Hoist declarations under unused names, so every reference (including in a
  // saved closure) goes through the shared global. Keep source positions intact.
  let nextAlias = 65;
  const aliasFor = (id) => {
    if (!hoisted.has(id.name)) {
      let alias;
      do { alias = String.fromCodePoint(nextAlias++); } while (!/^\p{ID_Start}$/u.test(alias) || identifiers.has(alias));
      hoisted.set(id.name, alias);
    }
    return hoisted.get(id.name).padEnd(id.end - id.start);
  };
  const isFunction = (node) => /^(?:Function|ArrowFunction)/.test(node.type);
  const lexical = (body) => body.flatMap((s) => (s.type === "FunctionDeclaration" || s.type === "ClassDeclaration") ? [s.id.name]
    : s.type === "VariableDeclaration" && s.kind !== "var" ? s.declarations.flatMap((d) => names(d.id, [])) : []);
  // The names a function's own scope gets from anywhere within it: var, and a plain function declared in a block.
  const hoistedVars = (node, out, visit, parent) => {
    if (!node || typeof node !== "object") return out;
    if (Array.isArray(node)) { node.forEach((item) => hoistedVars(item, out, visit, parent)); return out; }
    if (node.type === "FunctionDeclaration" && !node.async && !node.generator) out.push(node.id.name);
    if (isFunction(node) || node.type === "ClassDeclaration" || node.type === "ClassExpression") return out;
    if (node.type === "VariableDeclaration" && node.kind === "var") {
      if (visit) visit(node, parent);
      else node.declarations.forEach((d) => names(d.id, out));
    }
    for (const k of Object.keys(node)) if (k !== "loc") hoistedVars(node[k], out, visit, node);
    return out;
  };
  // The names the code of a node takes from outside it, added to out. scope: the names bound around it, innermost first.
  const freeReads = (node, out, scope = null) => {
    if (!node || typeof node !== "object" || node.type === "MetaProperty") return;
    if (Array.isArray(node)) { node.forEach((item) => freeReads(item, out, scope)); return; }
    if (node.type === "Identifier") {
      for (let s = scope; s; s = s.up) if (s.bound.has(node.name)) return;
      out.add(node.name);
      return;
    }
    const within = (bound) => { if (bound.length) scope = {bound: new Set(bound), up: scope}; };
    if (isFunction(node)) {
      if (node.type === "FunctionExpression" && node.id) within([node.id.name]);
      within(node.params.flatMap((p) => names(p, [])));
      // A default sees the parameters, not what the body declares.
      freeReads(node.params, out, scope);
      if (node.body.type === "BlockStatement") within([...lexical(node.body.body), ...hoistedVars(node.body.body, [])]);
      freeReads(node.body.type === "BlockStatement" ? node.body.body : node.body, out, scope);
      return;
    }
    if (node.type === "BlockStatement") within(lexical(node.body));
    else if (node.type === "StaticBlock") within([...lexical(node.body), ...hoistedVars(node.body, [])]);
    else if (/^For/.test(node.type)) within(lexical([node.init || node.left].filter(Boolean)));
    else if (node.type === "CatchClause") within(names(node.param, []));
    else if (/^Class(?:Declaration|Expression)$/.test(node.type) && node.id) within([node.id.name]);
    else if (node.type === "SwitchStatement") {
      freeReads(node.discriminant, out, scope);
      within(lexical(node.cases.flatMap((c) => c.consequent)));
      freeReads(node.cases, out, scope);
      return;
    }
    for (const k of Object.keys(node)) {
      if (k === "loc" || (k === "label" && (node.type === "LabeledStatement" || node.type === "BreakStatement" || node.type === "ContinueStatement"))
          || (k === "property" && node.type === "MemberExpression" && !node.computed)
          || (k === "key" && node.type === "Property" && !node.computed && !node.shorthand)
          || (k === "key" && (node.type === "MethodDefinition" || node.type === "PropertyDefinition") && !node.computed)) continue;
      freeReads(node[k], out, scope);
    }
  };
  const vars = new Set();
  const declaration = (s, parent) => {
    const loop = parent.init === s || parent.left === s;
    const target = parent.left === s;
    const list = ["Program", "BlockStatement", "SwitchCase"].includes(parent.type);
    const bound = s.declarations.flatMap((d) => names(d.id, []));
    // A helper's name assigns the run's own binding of it (HEAD's let): it stays in the run.
    kept.push(...bound.filter((n) => LOCAL.has(n)));
    declared.push(...bound.filter((n) => !LOCAL.has(n)));
    if (s.kind === "var") bound.forEach((n) => { if (!LOCAL.has(n)) vars.add(n); });
    // A loop header or single-statement body cannot start with an empty statement.
    edits.push([s.start, s.declarations[0].start, (list ? ";" : " ") + code.slice(s.start + 1, s.declarations[0].start).replace(/[^\n]/g, " ")]);
    for (const d of s.declarations) {
      if (target) continue;
      if (d.id.type === "ObjectPattern") edits.push([d.start, d.start, "("], [d.end, d.end, ")"]);
      if (!d.init) {
        if (s.kind === "var") edits.push([d.id.start, d.id.end, "void 0"]);
        else edits.push([d.id.end, d.id.end, " = undefined"]);
      }
    }
    // An assignment can continue across a newline where a declaration ended (let x followed by [...]).
    if (!loop && code[s.end - 1] !== ";") edits.push([s.end, s.end, ";"]);
  };
  for (const s of ast.body) {
    if (s.type === "VariableDeclaration") {
      declaration(s, ast);
    } else if ((s.type === "FunctionDeclaration" || s.type === "ClassDeclaration") && s.id && LOCAL.has(s.id.name)) {
      kept.push(s.id.name);
    } else if (s.type === "FunctionDeclaration" && s.id) {
      edits.push([s.id.start, s.id.end, aliasFor(s.id)]);
      declared.push(s.id.name);
    } else if (s.type === "ClassDeclaration" && s.id) {
      edits.push([s.start, s.start, `;${s.id.name} = `], [s.end, s.end, ";"]);
      declared.push(s.id.name);
    } else hoistedVars(s, [], declaration);
  }
  const last = ast.body[ast.body.length - 1];
  let shift = null;
  if (last && last.type === "ExpressionStatement") {
    // The statement's own range: an expression's leaves out its parentheses. "return (" goes on the
    // statement's own line (V8 places its errors there); stack columns after it are moved back.
    const end = code[last.end - 1] === ";" ? last.end - 1 : last.end;
    edits.push([last.start, last.start, RETURN], [end, end, ");"]);
    shift = [last.loc.start.line, last.loc.start.column];
  } else if (last && last.type === "VariableDeclaration" && last.declarations.length === 1
             && last.declarations[0].id.type === "Identifier" && !LOCAL.has(last.declarations[0].id.name)) {
    // Code that ends in `const r = await …;` and logged nothing meant r as its value.
    edits.push([code.length, code.length, `\n;if (!${helper}.__logs.length) ${RETURN}${last.declarations[0].id.name});`]);
  }
  // The names the code reads without binding them itself: the parent counts a run that uses one an earlier
  // run left (reuse).
  const read = new Set();
  freeReads(ast.body, read, {bound: new Set([...declared, ...kept])});
  const used = [...read].slice(0, 200);
  let out = code;
  edits.map((e, i) => [...e, i]).sort((a, b) => b[0] - a[0] || b[3] - a[3])
    .forEach(([start, end, text]) => { out = out.slice(0, start) + text + out.slice(end); });
  // A statement first: a "use strict" the code starts with is then no directive, and its declarations can become globals.
  let head = ";";
  // Keep the raw test bridge available until the REPL binds that name itself.
  if (read.has("__h") && !("__h" in globalThis)) head += ` let __h = ${helper};`;
  for (const n of vars) {
    const key = JSON.stringify(n);
    head += ` if (!(${key} in globalThis)) globalThis[${key}] = void 0;`;
  }
  for (const [name, alias] of hoisted) head += ` ${helper}.__publish(${JSON.stringify(name)}, ${alias});`;
  return JSON.stringify({ok: true, code: out, head, helper, shift, kept, names: declared, used});
};

// Of a run's top-level names, those the context holds now, each with what it holds (app/code_mode.py lists
// them): read from the property, so a getter the code set is not run.
const __fuse_held = (list) => JSON.stringify(JSON.parse(list).flatMap((n) => {
  const d = Object.getOwnPropertyDescriptor(globalThis, n);
  if (!d) return [];
  const v = d.value;
  return [[n, !("value" in d) ? "getter" : Array.isArray(v) ? "array" : v === null ? "null" : typeof v]];
}));

const hasWork = (v, depth) => isThenable(v) || v instanceof ShellOutput || (depth < NESTED_DEPTH && (Array.isArray(v) || plain(v)));
const resolveNested = async (v, depth = 0, key = "", projected = false) => {
  if (isThenable(v)) v = await v;
  v = flat(v);
  if (depth >= NESTED_DEPTH || !(Array.isArray(v) || plain(v))) return v;
  // A serializer needs its original receiver, including non-enumerable state.
  // Snapshot its output at the same depth, without calling it again if it returned this.
  const custom = !projected && "toJSON" in v;
  const serialize = custom ? v.toJSON : undefined;
  if (typeof serialize === "function") {
    let result;
    try { result = serialize.call(v, key); }
    catch (e) { throw new TypeError("the return value is not JSON-serializable: " + e); }
    const snapshot = await resolveNested(result, depth, key, true);
    return {toJSON: () => snapshot};
  }
  // Inspect and render the same snapshot: a getter may have side effects even when it returns no promise.
  if (Array.isArray(v)) {
    const items = v.slice();
    return items.some((x) => hasWork(x, depth + 1)) ? Promise.all(items.map((x, i) => resolveNested(x, depth + 1, String(i)))) : items;
  }
  if (plain(v)) {
    const entries = custom ? Object.keys(v).map((k) => [k, k === "toJSON" ? serialize : v[k]]) : Object.entries(v);
    if (!entries.some(([, x]) => hasWork(x, depth + 1))) return Object.fromEntries(entries);
    return Object.fromEntries(await Promise.all(entries.map(async ([k, x]) => [k, await resolveNested(x, depth + 1, k)])));
  }
  return v;
};

const settle = async (v, h, run, budget, part) => {
  v = await resolveNested(v, 0);
  __fuse_end(run);
  const uh = h.__unhandled(), us = h.__unstarted();
  const notes = {
    unhandled: uh && uh.items, unhandled_total: uh && uh.total,
    unstarted_shells: us && us.items, unstarted_total: us && us.total,
  };
  let promise_text = coerced.delete(run) || undefined;
  const success = (fields) => {
    const result = JSON.stringify(Object.assign({ok: true, logs: h.__logs, promise_text}, notes, fields));
    if (globalThis.lastCalls !== undefined && globalThis.lastCalls === h.__prev) delete globalThis.lastCalls;
    return result;
  };
  try {
    if (v === undefined) {
      const calls = h.__logs.length ? [] : h.__results();
      if (calls.length) {
        const dropped = calls.filter((c) => c.dropped).length;
        const fallback = calls.length === 1 && !dropped ? calls[0].value
          : Object.fromEntries(calls.map((c, i) => [`${i + 1}_${c.call}${c.subject ? "_" + c.subject.slice(0, 30) : ""}`,
              c.dropped ? "[omitted: result retention limit]" : c.value]));
        settlingPromise = false;
        const [value, full] = shape(fallback, budget, part || budget);
        if (settlingPromise) promise_text = true;
        if (value !== undefined) {
          return success({undef: true, recovered: true, dropped_calls: dropped || undefined, value, full: full === value ? undefined : full});
        }
      }
      return success({undef: true, value: ""});
    }
    settlingPromise = false;
    const [value, full] = shape(v, budget, part || budget);
    if (settlingPromise) promise_text = true;
    if (value === undefined) throw new TypeError("a " + typeof v + " has no JSON form; return a string, number, array or object");
    return success({undef: false, value, full: full === value ? undefined : full});
  } catch (e) {
    return JSON.stringify(Object.assign({ok: false, error: "the return value is not JSON-serializable: " + e,
      logs: h.__logs, promise_text, ...h.__keep()}, notes));
  }
};

const fail = (e, h, run) => {
  __fuse_end(run);
  const uh = h.__unhandled(), us = h.__unstarted();
  return JSON.stringify(Object.assign(e && e.__fuse_sh
    // An sh failure: the message (with the command's output) apart from the stack lines.
    ? {ok: false, error: e.message, frames: String(e.stack).startsWith(String(e)) ? String(e.stack).slice(String(e).length) : "",
       moved: !!(e && e.__fuse_moved) || undefined, logs: h.__logs}
    : {ok: false, error: String((e && e.stack) || e) ||
       "the code threw " + JSON.stringify(e) + ", which has no message; throw an Error with one", logs: h.__logs},
    {promise_text: coerced.delete(run) || undefined, unhandled: uh && uh.items, unhandled_total: uh && uh.total,
     unstarted_shells: us && us.items, unstarted_total: us && us.total, ...h.__keep()}));
};
// One run: code is its script (HEAD), a function of its helpers. The promise has a then of its own, so the worker
// (mini_racer looks it up) hears of the outcome whatever the code made of Promise.prototype.
const __fuse_run = (code, run, shells, budget, part) => {
  setApart(globalThis, 0, new WeakMap());
  const outcome = (async () => {
    const h = helpers(run, JSON.parse(shells));
    try { return await settle(await code(h), h, run, budget, part); } catch (e) { return fail(e, h, run); }
  })();
  return Object.defineProperty(outcome, "then", {value: then});
};
// Only the worker holds these: code that could call them would end, or take the place of, another run.
return {__fuse_transform, __fuse_run, __fuse_held, __fuse_end};
})();
//# sourceURL=fuse-prelude.js
""".replace("%FIX%", _FIX).replace("%SH_TAIL%", str(SH_TAIL)).replace("%LAST_CALLS_CHARS%", str(LAST_CALLS_CHARS)).replace("%RETURN%", json.dumps(RETURN)).replace(
    "%HELPERS%", json.dumps([[name, _STRING_ARG.get(name, "")] for name in HELPERS])).replace("%LOCAL%", json.dumps(LOCAL)).replace(
    "%SOURCE_RE%", re.escape(SOURCE)).replace("%SOURCE%", SOURCE).replace("%ARG_CHARS%", str(ARG_CHARS))

# One script per run, a function __fuse_run calls with the run's helpers, all in
# one line before the code: the code's line n is the script's line OFFSET + n.
# Its helpers are its own (calls carry its number); `let` so code may reassign
# one for itself.
HEAD = "(async (__h) => { let {" + ", ".join(LOCAL) + "} = __h; return await (async () => {\n"
TAIL = f"\n}})(); }})\n//# sourceURL=run-%RUN%/{SOURCE}"
OFFSET = HEAD.count("\n")
# A run's script is run-N/code.js to V8, so a call's stack names the runs it went
# through (PRELUDE owner); positions leave the worker as code.js.
_RUN_SOURCE = re.compile(rf"\brun-\d+/(?={re.escape(SOURCE)})")
_LOG_RUN_SOURCE = re.compile(rf"(?:(?<=\bat )|(?<=\())run-\d+/(?={re.escape(SOURCE)}:\d+:\d+)")


def _script(made: dict, code: str, run: int) -> str:
    # Code acorn cannot parse goes to V8 as written: its syntax error reads as
    # V8's own (the hints know those), and code V8 does take still runs, only
    # without this run's REPL forms.
    helper = made.get("helper", "__h")
    head = HEAD.replace("__h", helper)
    tail = TAIL.replace("__h", helper).replace("%RUN%", str(run))
    if made.get("ok"):
        head = head.removesuffix("\n") + " " + made["head"] + "\n"
    return head + (made["code"] if made.get("ok") else code) + tail


def _write(obj) -> None:
    text = json.dumps(obj, ensure_ascii=False)
    try:
        data = text.encode()
    except UnicodeEncodeError:
        # A lone surrogate (a JavaScript string cut inside a pair) has no UTF-8 form: U+FFFD stands in.
        data = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode()
    sys.stdout.buffer.write(data + b"\n")
    sys.stdout.buffer.flush()


def _chroot() -> bool:
    """Into CODE_ROOT, made if missing; refused unless it is a real, empty
    directory that only root may change."""
    try:
        try:
            os.mkdir(CODE_ROOT, 0o555)
        except FileExistsError:
            pass
        st = os.lstat(CODE_ROOT)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022 or os.listdir(CODE_ROOT):
            return False
        os.chroot(CODE_ROOT)
        os.chdir("/")
    except OSError:
        return False
    return True


def _confine() -> bool:
    """True once the worker is off the network, sees no files, cannot gain
    privileges and no longer holds the server's uid. Fails closed."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.unshare.argtypes, libc.unshare.restype = [ctypes.c_int], ctypes.c_int
    libc.prctl.argtypes, libc.prctl.restype = [ctypes.c_int] + [ctypes.c_ulong] * 4, ctypes.c_int
    root = os.getuid() == 0
    if root and libc.unshare(0x40000000) != 0:  # CLONE_NEWNET; refused without CAP_SYS_ADMIN (some containers)
        return False
    if root and not _chroot():
        return False
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        return False
    if not root:
        # No uid to drop to: the code would run as the server, on its network.
        return os.environ.get("FUSE_CODE_UNCONFINED") == "1"
    try:
        os.setgroups([])
        os.setgid(65534)
        os.setuid(65534)
    except OSError:
        return False
    return os.getuid() == 65534 and os.geteuid() == 65534


def _prefix(text: str, limit: int) -> tuple[str, int]:
    """Prefix and original length in JS string units, never ending inside a pair."""
    if text.isascii():
        return text[:limit], len(text)
    units = text.encode("utf-16-le", "surrogatepass")
    total = len(units) // 2
    if total <= limit:
        return text, total
    if limit and 0xD8 <= units[2 * limit - 1] <= 0xDB and 0xDC <= units[2 * limit + 1] <= 0xDF:
        limit -= 1
    return units[:2 * limit].decode("utf-16-le", "surrogatepass"), total


def _clip(outcome: dict) -> dict:
    for key in ("value", "full"):
        value = outcome.get(key)
        if not isinstance(value, str):
            continue
        head, total = _prefix(value, RESULT_CHARS)
        if total > RESULT_CHARS:
            at = len(head.encode("utf-16-le", "surrogatepass")) // 2
            outcome[key] = head + f"\n[Fuse: return value cut at {at} characters]"
            if key == "full":
                # The parent's note must not call what read_result keeps the whole value.
                outcome["full_cut"] = True
    logs = outcome.get("logs")
    logs = _LOG_RUN_SOURCE.sub("", "\n".join(str(item) for item in logs) if isinstance(logs, list) else "")
    logs, total = _prefix(logs, LOG_CHARS)
    if total > LOG_CHARS:
        logs += f"\n[console output cut; {total} characters total]"
    outcome["logs"] = logs
    for key in ("error", "frames"):
        if isinstance(outcome.get(key), str):
            stack = "\n".join(_RUN_SOURCE.sub("", line) if re.match(r"\s*at\s", line) else line
                              for line in outcome[key].split("\n"))
            outcome[key] = _prefix(stack, LOG_CHARS)[0]
    for key in ("kept", "used", "held"):
        if isinstance(outcome.get(key), list):
            # Names the parent has a use for; an item of held is [name, what it holds].
            outcome[key] = [item for item in outcome[key]
                            if len(item[0] if isinstance(item, list) else item) <= NAME_CHARS][:NAMES]
    for key in ("unhandled", "unstarted_shells"):
        if isinstance(outcome.get(key), list):
            outcome[key] = [str(item)[:300] for item in outcome[key][:50]]
    return outcome


def _unshift(outcome: dict, shift) -> None:
    """Stack columns on the last expression's line, after the RETURN the
    transform put there, as the code has them."""
    if not shift:
        return
    line, column = OFFSET + int(shift[0]), int(shift[1])

    def back(m):
        # V8 counts columns from 1, acorn from 0; a position inside RETURN is the statement's start.
        at, col = int(m.group(1)), int(m.group(2)) - 1
        if at == line and col >= column:
            col = max(column, col - len(RETURN))
        return f"{SOURCE}:{at}:{col + 1}"

    for key in ("error", "frames"):
        if isinstance(outcome.get(key), str):
            outcome[key] = "\n".join(
                re.sub(rf"{re.escape(SOURCE)}:(\d{{1,9}}):(\d{{1,9}})(?!\d)", back, line)
                if re.match(r"\s*at\s", line) else line for line in outcome[key].split("\n"))


def _eval_error(exc, code: str) -> str:
    error = _RUN_SOURCE.sub("", str(exc))
    # V8 repeats a parse error's message after the source line and caret.
    first, _, rest = error.partition("\n")
    last = rest.rstrip("\n").rpartition("\n")[2]
    if last and first.endswith(last):
        error = error.rstrip("\n").removesuffix(last).rstrip("\n")
    # A parse error past the code's last line is in the wrapper: the
    # code left a bracket open or closed one it never opened.
    at = re.match(rf"(?:<anonymous>|{re.escape(SOURCE)}):(\d+): SyntaxError", error)
    if at and int(at.group(1)) > OFFSET + code.count("\n") + 1:
        error = ("SyntaxError: the code's brackets do not balance: a {, ( or [ (or a string) is never closed, or "
                 f"a }}, ) or ] closes one that was never opened. {_FIX}")
    return error


def _cpu_limit(active: set[int]) -> None:
    # RLIMIT_CPU counts the whole process. Overlapping runs share the current
    # allowance; only an idle kernel can advance it, never beyond its hard cap.
    if not active:
        used = int(time.process_time()) + 1
        resource.setrlimit(resource.RLIMIT_CPU, (min(KERNEL_CPU_SECONDS, used + CPU_SECONDS), KERNEL_CPU_SECONDS))


async def _main() -> None:
    heap = int(sys.argv[1]) * 1024 * 1024
    # V8 reserves a large address space, so RLIMIT_AS would stop it; data
    # (what it commits) and CPU are the backstops behind the parent's kill.
    resource.setrlimit(resource.RLIMIT_DATA, (heap * 8, heap * 8))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, KERNEL_CPU_SECONDS))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    acorn = ACORN.read_text(encoding="utf-8")
    from py_mini_racer import JSEvalException, JSOOMException, init_mini_racer, mini_racer

    init_mini_racer(flags=("--single-threaded", "--jitless"))
    codecs.lookup("utf-16-le")  # _prefix and _write need it after chroot hides the standard library.
    if not _confine():
        _write({"done": {"ok": False, "error": SANDBOX_FAILED, "logs": "", "kind": "unavailable"}})
        return
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=REPLY_LIMIT)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    waiting: dict[int, asyncio.Future] = {}
    changes: dict[int, int] = {}  # unanswered change: call id -> run id
    parsed_sent: set[int] = set()
    call_started: dict[int, asyncio.Event] = {}
    runs: set[asyncio.Task] = set()
    active: set[int] = set()
    count = 0

    def emit_parsed(run_id: int) -> None:
        if run_id not in parsed_sent:
            parsed_sent.add(run_id)
            _write({"parsed": run_id})

    async def bridge(run, name, args_json, hint=""):
        nonlocal count
        if type(run) is not int:
            return json.dumps({"ok": False, "error": "no such run"})
        args_json = str(args_json)
        # The parent must see even an oversized mutation to gate its pending siblings.
        oversized = len(args_json) > ARG_CHARS
        if oversized:
            args_json = hint if isinstance(hint, str) and len(hint) <= ARG_CHARS else ""
        run_id = int(run)
        if ev := call_started.get(run_id):
            ev.set()
        emit_parsed(run_id)
        count += 1
        fut = loop.create_future()
        waiting[count] = fut
        name = str(name)
        pending = []
        if name in MUTATING:
            pending = [k for k, r in changes.items() if r == run_id]
            changes[count] = run_id
        _write({"call": count, "run": run_id, "name": name, "args": args_json, "pending": pending,
                "oversized": oversized})
        return await fut

    with mini_racer() as ctx:
        ctx.set_hard_memory_limit(heap)
        # The isolate's own thread exists now; nothing may start another.
        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
        async with ctx.wrap_py_function(bridge) as js_bridge:
            ctx.eval("this")["__fuse_call"] = js_bridge
            ctx.eval(acorn)
            prelude = ctx.eval(PRELUDE)
            transform, launch, held, end = (prelude[f"__fuse_{name}"] for name in ("transform", "run", "held", "end"))
            _write({"ready": True})

            async def start(run: int, code: str, budget: int, part: int, shells: dict) -> None:
                _cpu_limit(active)
                active.add(run)
                outcome, made = None, {}
                try:
                    made = json.loads(transform(json.dumps(code)))
                    if made.get("reject"):
                        outcome = {"ok": False, "error": str(made["reject"]), "logs": ""}
                    else:
                        script = _script(made, code, run)
                        ev = call_started[run] = asyncio.Event()
                        settled = asyncio.ensure_future(launch(ctx.eval(script), run, json.dumps(shells), budget, part))
                        # If the run starts a helper call, bridge() signals "parsed" right before the call.
                        # Otherwise let a synchronous throw or instant return finish first, so
                        # background:true returns it here instead of spawning a job for an already-settled run.
                        if not ev.is_set() and not settled.done():
                            woke = asyncio.ensure_future(ev.wait())
                            try:
                                await asyncio.wait({settled, woke}, timeout=0.05, return_when=asyncio.FIRST_COMPLETED)
                            finally:
                                woke.cancel()
                        if not settled.done():
                            emit_parsed(run)
                        # Memory exhausted after an await leaves the promise unsettled.
                        while not settled.done() and not ctx.was_hard_memory_limit_reached():
                            await asyncio.wait({settled}, timeout=0.1)
                        if settled.done():
                            outcome = json.loads(settled.result())
                            # The code may write any outcome, but never the worker's kind, the names it kept or a cut.
                            outcome.pop("kind", None)
                            outcome.pop("kept", None)
                            outcome.pop("full_cut", None)
                            outcome.pop("held", None)
                            outcome.pop("used", None)
                            if made.get("kept"):
                                outcome["kept"] = [str(n) for n in made["kept"]]
                            _unshift(outcome, made.get("shift"))
                        else:
                            settled.cancel()
                            outcome = {"ok": False, "error": "JavaScript memory limit reached", "kind": "memory"}
                except JSEvalException as exc:
                    # Also raised while closing an isolate that hit its memory limit.
                    if isinstance(exc, JSOOMException) or ctx.was_hard_memory_limit_reached():
                        outcome = {"ok": False, "error": str(exc), "kind": "memory"}
                    else:
                        outcome = {"ok": False, "error": _eval_error(exc, code)}
                except Exception as exc:  # noqa: BLE001 - the run must end with an outcome, not hang
                    outcome = {"ok": False, "error": f"the code runner failed: {exc}"}
                try:
                    if made.get("used"):
                        outcome["used"] = made["used"]
                    if outcome.get("kind") != "memory" and made.get("names"):
                        outcome["held"] = json.loads(held(json.dumps(made["names"])))
                except Exception:  # noqa: BLE001 - these are hints: the run's outcome stands without them
                    pass
                call_started.pop(run, None)
                parsed_sent.discard(run)
                active.discard(run)
                try:
                    _write({"done": _clip(outcome), "run": run})
                except Exception as exc:  # noqa: BLE001 - the run must end with an outcome, not hang
                    try:
                        _write({"done": {"ok": False, "error": f"the code runner failed: {exc}", "logs": ""}, "run": run})
                    except OSError:
                        os._exit(1)  # The parent settles pending runs on EOF.
                if outcome.get("kind") == "memory":
                    # The isolate is spent: every run in it ends with this one.
                    for other in sorted(active):
                        _write({"done": _clip({"ok": False, "error": "JavaScript memory limit reached", "kind": "memory"}),
                                "run": other})
                    os._exit(3)

            while line := await reader.readline():
                if line.startswith(b"R"):
                    # Single-encoded fast reply frame: R<id> <json>\n (avoids outer JSON parse + double-escaping).
                    head, sep, rest = line[1:].partition(b" ")
                    if sep:
                        k = int(head)
                        changes.pop(k, None)
                        fut = waiting.pop(k, None)
                        if fut is not None and not fut.done():
                            fut.set_result(rest.rstrip(b"\r\n").decode("utf-8"))
                        continue
                msg = json.loads(line)
                if "reply" in msg:
                    k = int(msg["reply"])
                    changes.pop(k, None)
                    fut = waiting.pop(k, None)
                    if fut is not None and not fut.done():
                        fut.set_result(str(msg["body"]))
                elif "end" in msg:
                    # The parent ended the run: code it left going can no longer call as it.
                    end(int(msg["end"]))
                elif "run" in msg:
                    task = asyncio.ensure_future(start(int(msg["run"]), str(msg.get("code") or ""),
                                                       int(msg.get("budget") or RESULT_CHARS),
                                                       int(msg.get("part") or msg.get("budget") or RESULT_CHARS),
                                                       dict(msg.get("shells") or {})))
                    runs.add(task)
                    task.add_done_callback(runs.discard)


if __name__ == "__main__":
    asyncio.run(_main())
