// tool-results presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
function consoleDiffRows(text) {
    // A trailing newline is the end of the last line, not an empty row.
    const lines = String(text || "").replace(/\n+$/, "").split("\n");
    // A multi-file diff names each file as it changes; without the labels the
    // stacked hunks read as one file with out-of-order line numbers.
    const fileName = (line) => (line.match(/^diff --git a\/\S+ b\/(.+)$/) || line.match(/^\+\+\+ b\/(.+)$/) || [])[1];
    let oldN = 0;
    let newN = 0;
    let oldLeft = 0;
    let newLeft = 0;
    let file = "";
    const rows = [];
    lines.forEach((line) => {
      const inHunk = oldLeft > 0 || newLeft > 0;
      const named = !inHunk && fileName(line);
      if (named && named !== "/dev/null") {
        if (named !== file) rows.push({ kind: "file", text: named });
        file = named;
        return;
      }
      const hunk = line.match(/^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?/);
      if (hunk) {
        oldN = Number(hunk[1]);
        newN = Number(hunk[3]);
        oldLeft = Number(hunk[2] ?? 1);
        newLeft = Number(hunk[4] ?? 1);
        return;
      }
      if (/^(diff |index |\\ )/.test(line) || (!inHunk && /^(--- |\+\+\+ )/.test(line))) return;
      // Blank lines carry no change worth reading: they keep their place in
      // the numbering but print no row. Removed lines are numbered in the old
      // file; added and unchanged lines in the new one, as Claude Code does.
      const kind = line.startsWith("-") ? "del" : line.startsWith("+") ? "add" : "ctx";
      const text = kind === "ctx" && !line.startsWith(" ") ? line : line.slice(1);
      const n = kind === "del" ? oldN : newN;
      if (kind !== "add") { oldN += 1; oldLeft = Math.max(0, oldLeft - 1); }
      if (kind !== "del") { newN += 1; newLeft = Math.max(0, newLeft - 1); }
      rows.push({ n, kind, text });
    });
    return rows;
  }

function consoleDiffHtml(text, { limit, numbers = true } = {}) {
    const parsed = consoleDiffRows(text);
    const multi = new Set(parsed.filter((row) => row.kind === "file").map((row) => row.text)).size > 1;
    const rows = parsed.filter((row) => row.kind === "file" ? multi : row.text.trim());
    if (!rows.length) return "";
    const cap = Number.isFinite(limit) ? Math.min(limit, rows.length) : rows.length;
    const width = String(Math.max(1, ...rows.filter((row) => row.kind !== "file").map((row) => row.n))).length;
    const table = rows.slice(0, cap).map((row) => {
      if (row.kind === "file") return `<div class="chat-console-nline is-file"><span class="chat-console-nbody">${deps.escapeHtml(row.text)}</span></div>`;
      const mark = row.kind === "del" ? "-" : row.kind === "add" ? "+" : " ";
      const gutter = numbers ? `<span class="chat-console-n">${String(row.n).padStart(width, " ")}</span>` : "";
      return `<div class="chat-console-nline is-${row.kind}${numbers ? "" : " is-bare"}">${gutter}<span class="chat-console-mark">${mark}</span><span class="chat-console-nbody">${deps.escapeHtml(row.text)}</span></div>`;
    }).join("");
    const extra = rows.length > cap
      ? `<div class="chat-console-more">… +${rows.length - cap} lines</div>`
      : "";
    return `<div class="chat-console-lines is-diff">${table}</div>${extra}`;
  }

// The first prose line of a skill body (after its "# Title"), skipping
// headings, lists, fences and the load preamble above the title.
function skillBodyLead(text) {
    const body = String(text || "");
    const start = body.search(/^#\s/m);
    if (start < 0) return "";
    const line = body.slice(start).split("\n").map((row) => row.trim())
      .find((row) => row && !/^(#|[-*+>|]|\d+[.)]\s|```|~~~|<)/.test(row));
    return line ? deps.ccFlat(line) : "";
  }

function consoleFileBody(trace) {
    if (typeof trace.output === "string" && trace.output) return deps.cleanToolOutput(trace, trace.output);
    const preview = String(trace.preview || "").trim();
    if (preview && preview !== "still running" && preview !== "background task started" && !deps.looksLikeDiff(preview)) return preview;
    return "";
  }

function consoleChangeText(added, removed) {
    const lines = (n) => `${n} ${n === 1 ? "line" : "lines"}`;
    if (added > 0 && removed > 0) return `Added ${lines(added)}, removed ${lines(removed)}`;
    if (added > 0) return `Added ${lines(added)}`;
    if (removed > 0) return `Removed ${lines(removed)}`;
    return "";
  }

function consoleEditDiff(trace) {
    const diff = [trace.preview, trace.output].find((value) => deps.looksLikeDiff(value));
    if (diff || trace.name !== "search_replace") return diff;
    // An unanchored one-line deletion has no header: one "-" row next to
    // context, or a removed blank line ("-"), which looksLikeDiff misses.
    return /^[-+]/m.test(String(trace.preview || "")) ? trace.preview : undefined;
  }

function consoleDiffCounts(diff) {
    const rows = consoleDiffRows(diff);
    return {
      added: rows.filter((row) => row.kind === "add").length,
      removed: rows.filter((row) => row.kind === "del").length,
    };
  }

function consoleStdoutHtml(lines) {
    return `<div class="chat-console-lines is-stdout">${lines.map((line) => `<div class="chat-console-stdout">${deps.renderAnsi(line) || " "}</div>`).join("")}</div>`;
  }

// Command output folds to its newest lines, as a terminal shows it: the
// "… +N lines" marker above the last few. Exactly one more line than the
// budget prints whole rather than hide a single line.
function consoleTailHtml(lines, n = 3, toggle = true) {
    const show = lines.length === n + 1 ? n + 1 : n;
    const hidden = Math.max(0, lines.length - show);
    const cut = lines.slice(hidden).map((line) => line.length > 400 ? line.slice(0, 399) + "…" : line);
    const clipped = hidden > 0 || cut.some((line, i) => line !== lines[hidden + i]);
    const more = hidden > 0 ? `<div class="chat-console-more"${toggle ? " data-step-toggle" : ""}>… +${hidden} ${hidden === 1 ? "line" : "lines"}</div>` : "";
    return { html: more + consoleStdoutHtml(cut), hidden, clipped };
  }

// A folded command's one line: its newest non-blank output line, and how
// many lines the open adds.
function consoleLastLine(lines) {
    const at = lines.findLastIndex((line) => line.trim());
    const last = at < 0 ? "" : lines[at];
    const more = lines.filter((line) => line.trim()).length - 1;
    const trim = last.trim();
    const preview = trim.length > 160 ? trim.slice(0, 159) + "…" : trim;
    const count = more > 0 ? ` <span class="chat-console-dim chat-console-morecount">… +${more} ${more === 1 ? "line" : "lines"}</span>` : "";
    return { text: deps.ccFlat(preview.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "")), html: deps.renderAnsi(preview) + count, more: more > 0 || last.length > 120 };
  }

function consoleTruncationNote(trace, extra = "") {
    if (typeof trace?.output !== "string") return "";
    const retained = Array.from(trace.output).length;
    const total = Number.isFinite(trace.output_chars) ? trace.output_chars : retained;
    // "9.1k+": the total is a lower bound. Partial output knows it only when exact.
    const of = (inexact) => `${deps.ccTokens(retained)} of ${deps.ccTokens(total)}${inexact ? "+" : ""} chars`;
    let note = "";
    if (trace.output_mode === "partial" && (trace.truncated || total > retained)) note = `Partial output, kept ${of(trace.output_chars_exact !== true)}`;
    else if (trace.output_mode === "tail") note = `Output truncated, kept the last ${of(trace.output_chars_exact === false)}`;
    else if (trace.truncated || total > retained) note = `Output truncated, kept ${of(trace.output_chars_exact === false)}`;
    return note ? `<span class="chat-tool-truncated${extra}">${deps.escapeHtml(note)}</span>` : "";
  }

function ccTimeoutNote(trace) {
    let ms = Number(trace && trace.timeout_ms);
    if (!(Number.isFinite(ms) && ms > 0) && trace && trace.name === "get_command_output") {
      ms = Number(deps.commandOrigin(trace)?.timeout_ms);
    }
    if (!Number.isFinite(ms) || ms <= 0) return "";
    return `(timeout: ${deps.ccTimeoutText(ms)})`;
  }

function consoleSameText(html, text) {
    const plain = String(html || "").replace(/<[^>]*>/g, " ").replace(/&[a-z#0-9]+;/gi, " ").replace(/\s+/g, " ").trim();
    return (plain === String(text || "").replace(/\s+/g, " ").trim());
  }

function consoleFold(trace, presentation, verbose) {
    if (trace?.name === "read_file" && trace.image && !presentation.running && !presentation.failed) {
      // One line says what the image is (or why the run stopped), the image
      // sits under it.
      const info = deps.toolImageInfo(trace);
      const shown = Boolean(deps.toolImage(trace));
      return { status: presentation.interrupted ? deps.ccInterruptedText(trace) : info ? (shown ? info : `${info}, preview unavailable`) : "Image preview unavailable",
        preview: "", full: shown ? deps.toolImageHtml(trace) : "" };
    }
    {
      const own = deps.consoleOnlyFold(trace, presentation, verbose);
      if (own) return own;
    }
    const { running, failed } = presentation;
    const name = trace && trace.name;
    const shell = name === "run_terminal_command" || name === "get_command_output";
    if (verbose && running && shell && !deps.toolBackground(trace)) {
      const out = consoleDetailHtml(trace, failed, running);
      return { status: "Running…", preview: "", full: consoleSameText(out, "Running…") ? "" : out };
    }
    const status = consoleResultLine(trace, presentation);
    const detail = () => {
      const html = consoleDetailHtml(trace, failed, running);
      return consoleLooseSame(html, status) ? "" : html;
    };
    if (running || (failed && !shell)) {
      if (shell) {
        const html = detail();
        const shown = [String(trace.command || "").trim(), `$ ${String(deps.displayCommand(trace) || "").trim()}`, "Running…"];
        return { status, preview: "", full: html && !shown.some((text) => consoleSameText(html, text)) ? html : "" };
      }
      return { status, preview: "", full: detail() };
    }
    if (name === "read_file") {
      const body = consoleFileBody(trace);
      if (!body) return { status, preview: "", full: "" };
      const note = consoleTruncationNote(trace);
      return { status, preview: "", full: `<div class="chat-console-out is-file">${deps.fileBodyHtml(trace, body, 10)}</div>${note}` };
    }
    if (name === "kill_command" || name === "kill_subagent") return { status, preview: "", full: "" };
    if (name === "search_replace" || name === "write_file") {
      const diff = consoleEditDiff(trace);
      if (diff) {
        const counted = consoleDiffCounts(diff);
        const added = Number(trace.added ?? trace.lines_added);
        const removed = Number(trace.removed ?? trace.lines_removed);
        const text = consoleChangeText(Number.isFinite(added) ? added : counted.added, Number.isFinite(removed) ? removed : counted.removed);
        return { status: text || (name === "write_file" ? status : "Updated"), preview: "", full: consoleDiffHtml(diff, { numbers: name !== "search_replace" || /^@@\s+-\d+/.test(diff) }) };
      }
      if (name === "search_replace") return { status, preview: "", full: "" };
      const body = typeof trace.content === "string" ? trace.content.replace(/\s+$/, "") : "";
      if (!body) return { status, preview: "", full: "" };
      return { status, preview: "", full: `<div class="chat-console-out is-file">${deps.fileBodyHtml(trace, body)}</div>` };
    }
    if (shell) {
      // A failure prints its error once (ccFailure), then any output of its own.
      const failure = failed ? deps.ccFailure(trace) : null;
      const raw = failure ? failure.output : typeof trace.output === "string" ? deps.cleanToolOutput(trace, trace.output)
        : [trace.preview, trace.summary].find((value) => { const text = String(value || "").trim(); return text && text !== "still running" && text !== "background task started"; }) || "";
      // Leading blank lines too, as ccFailure does (PowerShell tables open with them).
      const lines = String(raw).replace(/\s+$/, "").replace(/^\s*\n/, "").split("\n");
      const empty = !String(raw).trim();
      const exit = deps.shellExitCode(trace);
      // A non-zero exit or failure prints under the output, where it ended.
      const nonzero = exit !== null && exit !== 0;
      // A Wait that returned before its command ended says so above the
      // output. Its saved state is the command's at that moment: "Still
      // running" only while the command still runs, else what happened then.
      const wait = name === "get_command_output";
      const origin = wait && deps.executionState(trace) === "running" ? deps.commandOrigin(trace) : null;
      const stillRunning = !origin || deps.executionPending(origin) || deps.toolPresentation(origin, true).running;
      // A failure prints red with its "Error: " mark, like every other family
      // (ccErrorFold); an error that already carries a mark is kept verbatim.
      const reason = failure ? deps.providerErrorLine(deps.ccFlat(failure.error)) : status;
      const failedHead = failed && !/^(Error|Cancelled|Not run): /.test(reason) ? `Error: ${reason}` : reason;
      const head = nonzero ? `Exit code ${exit}` : failed ? failedHead
        : wait ? (deps.executionState(trace) !== "running" ? "" : stillRunning ? "Still running" : "Returned while the command was still running")
        : deps.toolBackground(trace) ? status : "";
      if (empty) return { status: head || "(No output)", preview: "", full: "", keep: nonzero };
      // Folded, one line: how it ended, else its newest line of output.
      const line = consoleLastLine(lines);
      return {
        status: head || line.text,
        statusHtml: head ? undefined : line.html,
        keep: Boolean(head),
        preview: "",
        full: head || line.more ? consoleDetailHtml(trace, false, running) : "",
      };
    }
    if (name === "grep" || name === "glob" || name === "list_dir") {
      const body = String(trace.output ? deps.cleanToolOutput(trace, trace.output) : trace.preview || "").trim();
      // The server's empty results are parenthesised: "(no matches)"
      // (grep, glob), "(no matching files)" (grep files_with_matches).
      const none = !body || /^\(?no (matches|matching files?|files?|entries)( found)?\)?\.?$/i.test(body);
      const n = none ? 0 : name === "list_dir" ? deps.consoleLineCount(trace) : deps.consoleMatchCount(trace);
      const unit = name === "list_dir" ? (n === 1 ? "entry" : "entries")
        : name === "grep" && /:\d+:/.test(body) ? (n === 1 ? "line" : "lines") : (n === 1 ? "file" : "files");
      // Content matches name their files too: "Found 12 lines across 3 files".
      const files = (name === "grep") && n && /:\d+:/.test(body)
        ? new Set(body.split("\n").map((line) => (line.match(/^(.*?):\d+:/) || [])[1]).filter(Boolean)).size : 0;
      const across = files ? ` across ${files} ${files === 1 ? "file" : "files"}` : "";
      return { status: `${name === "list_dir" ? "Listed" : "Found"} ${n} ${unit}${across}`, preview: "", full: n ? detail() : "" };
    }
    if (deps.isSearchTool(name)) {
      const n = deps.searchCountFor(trace);
      const ms = Number(trace.latency_ms ?? trace.duration_ms ?? trace.call_duration_ms);
      const took = Number.isFinite(ms) && ms > 0 ? ` in ${ms >= 1000 ? `${Math.round(ms / 1000)}s` : `${Math.round(ms)}ms`}` : "";
      const hits = !failed && trace.results?.length ? detail() : "";
      return { status: `Did ${n} search${n === 1 ? "" : "es"}${took}`, preview: "", full: hits };
    }
    return { status, preview: "", full: detail() };
  }

// run_code: the └ line counts its calls in the summary line's words; opened,
// the calls it made hang under it as a tree, each opening to its own text,
// and its code opens from one quiet line under them. What it returned is the
// model's: drawn only when the run failed or made no calls, the way Claude
// Code draws a script's calls and not its value.
const CODE_CALL_WORDS = {
    glob: ["searched for", "pattern", "patterns"], grep: ["searched for", "pattern", "patterns"], read_file: ["read", "file", "files"],
    list_dir: ["listed", "directory", "directories"], search_replace: ["edited", "file", "files"], write_file: ["wrote", "file", "files"],
    run_terminal_command: ["ran", "shell command", "shell commands"], read_result: ["read", "kept result", "kept results"],
    web_search: ["ran", "web search", "web searches"], read_url: ["read", "web page", "web pages"],
    spawn_subagent: ["started", "subagent", "subagents"], get_subagent_output: ["waited for", "subagent", "subagents"],
  };
// An opened shell row's first lines: the command, "$ " before its first
// line, every wrapped or later line indented under the command's text.
function consoleCommandHtml(trace) {
    const command = String(deps.displayCommand(trace) || "").replace(/\s+$/, "");
    if (!command) return "";
    const lines = command.split("\n").map((line, i) => `<div class="chat-console-cmdline"><span class="chat-console-cmdpr" aria-hidden="true">${i ? "" : "$"}</span>${deps.escapeHtml(line) || " "}</div>`).join("");
    return `<div class="chat-console-cmd">${lines}</div>`;
  }

// A run's own error, read from its text: what was thrown and on which line,
// the source lines its trace names (where it threw, then where that was
// called from), and the lines left over (console output, a hint). Not the
// notes written for the model, nor the list of calls the tree above already is.
function scriptErrorParts(out, code) {
    const lines = String(out || "").split("\n");
    const at = Math.max(0, lines.findIndex((line) => line.startsWith("Error: ")));
    const first = lines[at].match(/^(?:Error: )?(?:line (\d+): )?([\s\S]*)$/);
    const frames = [];
    let end = at + 1;
    for (; end < lines.length && /^\s+at\s/.test(lines[end]); end += 1) {
      const n = lines[end].match(/\bline (\d+)/);
      if (n) frames.push(Number(n[1]));
    }
    const listed = lines.findIndex((line) => line.startsWith("Calls that finished before the error"));
    const rest = lines.filter((line, i) => (i < at || i >= end) && line !== "No tool calls finished before the error." && !line.startsWith("[Fuse: ") &&
      !(listed >= 0 && (i === listed || (i > listed && line.startsWith("- ") && lines.slice(listed + 1, i).every((l) => l.startsWith("- ")))))).join("\n").trim();
    const source = String(code || "").split("\n");
    const named = [...new Set([...(first[1] ? [Number(first[1])] : []), ...frames])].filter((n) => (source[n - 1] || "").trim());
    return { line: first[1] ? Number(first[1]) : frames[0], message: first[2].trim(), where: named.map((n) => [n, source[n - 1].trim()]), rest };
  }

// The source lines an error names, numbered as in the script.
function scriptErrorSourceHtml(where) {
    if (!where.length) return "";
    const width = String(Math.max(...where.map(([n]) => n))).length;
    const rows = where.map(([n, text]) => `<div class="chat-console-nline is-ctx"><span class="chat-console-n">${String(n).padStart(width, " ")}</span><span class="chat-console-mark"> </span><span class="chat-console-nbody">${deps.highlightCode("javascript", text)}</span></div>`);
    return `<div class="chat-console-lines is-diff is-errsrc">${rows.join("")}</div>`;
  }

function consoleCodeFold(trace, presentation, calls, live, openMap, key) {
    const { running, failed, interrupted } = presentation;
    const parts = deps.codeRunParts(trace);
    const counts = parts.calls.length ? parts.calls : [...calls.reduce((m, c) => m.set(c.trace.name, (m.get(c.trace.name) || 0) + 1), new Map())];
    const total = counts.reduce((n, [, k]) => n + k, 0);
    const merged = new Map();
    for (const [name, n] of counts) {
      const words = CODE_CALL_WORDS[name] || ["used", name.replaceAll("_", " "), name.replaceAll("_", " ")];
      merged.set(words.join("|"), [words, (merged.get(words.join("|"))?.[1] || 0) + n]);
    }
    const what = [...merged.values()].map(([[verb, one, many], n]) => `${deps.escapeHtml(verb)} <b>${n}</b> ${deps.escapeHtml(n === 1 ? one : many)}`).join(", ");
    const noun = (n) => `${n === 1 ? "call" : "calls"}`;
    // A failed or stopped run reads like a finished one, its calls first, then
    // how it ended on the same line.
    const callsHtml = total ? `<span class="chat-console-codecount"><b>${total}</b> ${noun(total)}:</span> ${what}` : "";
    // A run with no calls says what it gave back instead.
    const out = parts.result.trim();
    const outLines = out.split("\n");
    const said = !out ? "nothing" : outLines.length === 1 ? deps.escapeHtml(deps.toolText(outLines[0], 80)) : `<b>${outLines.length}</b> lines`;
    const notRun = deps.ccNotRun(trace);
    const errorLine = String(notRun || trace.error || "run_code failed").split("\n").find((line) => line.trim()) || "run_code failed";
    // One the step gate held back never started: it says only that.
    const moved = `Moved to the background${total ? `, <b>${total}</b> ${noun(total)} before` : ""}`;
    // Calls come first, then a short summarized error/stopped tag behind them;
    // CSS keeps the trailing tag visible on narrow screens while the call list
    // ellipsizes.
    const ended = (cls, text) => callsHtml
      ? `<span class="chat-console-codesum">${callsHtml}</span><span class="chat-console-codeend"><span class="chat-console-dim"> · </span><span class="chat-console-codeerr${cls}">${text}</span></span>`
      : `<span class="chat-console-codeerr${cls}">${text}</span>`;
    const row = (rowKey, branch, head, body, state, tool, title = "") =>
      consoleTreeRowHtml({ key: rowKey, branch, head, body, state, tool, title, open: Boolean(body) && deps.stepOpenAt(openMap, rowKey) });
    // One line per call: the call, then how it ended; a long command is cut
    // on its line and wraps whole when the row opens.
    // The last row of a level closes the branch (└); the rest continue it (├).
    const tree = (list) => list.map((r, i) => row(r.key, i === list.length - 1 ? "└" : "├", r.head, r.body, r.state, r.tool, r.title)).join("");
    const callRow = (c) => ({ key: c.key, ...consoleTreeCall(c.trace, live) });
    const items = [];
    for (let at = 0; at < calls.length;) {
      // Three or more finished reads in a row are one row; it opens to them.
      let end = at;
      const reading = (c) => c && c.trace.name === "read_file" && !c.trace.image && deps.toolPresentation(c.trace, live).state === "done";
      while (reading(calls[end])) end += 1;
      if (end - at < 3) {
        items.push(callRow(calls[at++]));
        continue;
      }
      const group = calls.slice(at, end);
      const paths = group.map((c) => deps.shortToolPath(String(c.trace.path || ""), c.trace));
      const folder = (path) => path.slice(0, path.lastIndexOf("/") + 1);
      const where = paths.every((path) => folder(path) === folder(paths[0])) ? folder(paths[0]).replace(/\/$/, "") : "";
      items.push({ key: `${group[0].key}:reads`, tool: "read_file", state: "done",
        head: `<span class="chat-console-call"><span class="chat-tool-action">Read</span>(<b>${group.length}</b> files${where ? ` in ${deps.escapeHtml(where)}` : ""})</span>`,
        body: `<div class="chat-console-codetree">${tree(group.map(callRow))}</div>` });
      at = end;
    }
    const failedCall = failed ? [...items].reverse().find((item) => item.state === "error") : null;
    // A failed run's text is its error, the calls that finished before it
    // and its console output: shown, not dropped, as the tree's last row. A
    // run with no calls drawn (none made, or made after it moved to the
    // background) opens straight to what it returned. When a child call itself
    // failed, the error stays on that call's line instead of adding a second
    // Error row.
    const value = (parts.code || trace.backgroundResult) && out && (failed || !calls.length)
      ? `<pre class="chat-console-out is-stdout${failed ? " is-error" : ""}">${deps.escapeHtml(parts.result)}</pre>${consoleTruncationNote(trace)}` : "";
    // Without one, the error is the script's own. It is not a call, so it
    // stays out of the tree of calls: one red line under them saying where it
    // threw, opening to the source lines its trace names and what else the run
    // printed. With no calls it is the └ line itself.
    let ownError = "";
    let ownBody = "";
    let ownShort = "";
    if (value && failed && !failedCall) {
      const e = scriptErrorParts(out, parts.code);
      // A failure of some other kind (a call that drew no row) is not the script's.
      const label = !trace.kind || trace.kind === "code_error" ? "Script error" : "Error";
      const where = e.line && label !== "Error" ? ` on line ${e.line}` : "";
      ownError = `<span class="chat-console-codeerr is-whole">${label}${where}: ${deps.escapeHtml(e.message)}</span>`;
      // Folded, after the calls: where; with no calls before it, what as well.
      ownShort = !where ? `${label}: ${deps.escapeHtml(codeErrorShort(errorLine))}`
        : `${label}${where}${items.length ? "" : `: ${deps.escapeHtml(deps.toolText(e.message, 60))}`}`;
      ownBody = scriptErrorSourceHtml(e.where) + (e.rest ? `<pre class="chat-console-out is-stdout">${deps.escapeHtml(e.rest)}</pre>${consoleTruncationNote(trace)}` : "");
    }
    const statusHtml = deps.ccStartedOnly(trace, presentation) ? moved
      : notRun ? `<span class="chat-console-codeerr">${deps.escapeHtml(errorLine)}</span>`
      : failed ? ended("", ownShort || `Error: ${deps.escapeHtml(codeErrorShort(errorLine))}`)
      : interrupted ? ended(" is-stopped", "Stopped")
      // A run moved to the background goes on after its turn; its result comes
      // as a delivery of its own, so this row keeps saying where it went.
      : deps.toolBackground(trace) && !trace.backgroundResult ? moved
      : running ? (total ? `Running, <b>${total}</b> ${noun(total)} so far` : "Running…")
      : total ? callsHtml : `Returned ${said}`;
    const n = parts.code ? parts.code.split("\n").length : 0;
    const full = (items.length ? `<div class="chat-console-codetree">${tree(items)}</div>` : "") +
      (value && !failed ? `<div class="chat-console-codetree is-value">${value}</div>` : "") +
      (ownError && items.length ? `<div class="chat-console-codetree is-scripterror">${row(`${key}:out`, "\u00a0", ownError, ownBody, "done")}</div>` : "") +
      (ownBody && !items.length ? `<div class="chat-console-codetree is-value">${ownBody}</div>` : "") +
      (n ? `<div class="chat-console-codetree is-source">${row(`${key}:code`, "\u00a0", `<span class="chat-console-dim">${n} ${n === 1 ? "line" : "lines"} of JavaScript</span>`,
        `<pre class="chat-console-out is-code"><code>${deps.highlightCode("javascript", parts.code)}</code></pre>`, "done")}</div>` : "");
    // Opened, a failed or interrupted script drops its top-line outcome tag
    // when the calls underneath carry it.
    const interruptedCall = interrupted && items.some((item) => item.state === "interrupted");
    const openStatusHtml = ((failed && items.length) || interruptedCall) && callsHtml ? callsHtml : ownError && !items.length ? ownError : "";
    return {
      status: statusHtml.replace(/<[^>]*>/g, ""),
      statusHtml,
      ...(openStatusHtml ? { openStatus: openStatusHtml.replace(/<[^>]*>/g, ""), openStatusHtml } : {}),
      preview: "",
      full,
    };
  }

// A failed run's error, short enough to sit after the call summary: a syntax
// error names its line, shell exits read "exit N", tool errors drop their
// leading tool/path prefix and trailing "(exit N)".
function codeErrorShort(text) {
    let line = String(text || "").split("\n").find((l) => l.trim()) || "run_code failed";
    line = line.replace(/^Error:\s*/i, "").trim();
    const at = line.match(/^line (\d+): (\w*Error)\b/);
    if (at) return `${at[2]} on line ${at[1]}`;
    const shExit = line.match(/^sh\s+[\s\S]*?:\s*exited\s+(-?\d+)\b/i);
    if (shExit) return `exit ${shExit[1]}`;
    const shStatus = line.match(/^sh\s+[\s\S]*?:\s*ended with status (\S+)/i);
    if (shStatus) return shStatus[1] === "timed_out" ? "timed out" : shStatus[1].replaceAll("_", " ");
    const toolLead = line.match(/^(?:[a-z]+_[a-z_]+|grep|glob|edit|write|file|monitor|scratch|remember|recall|forget)\s+([^:]+):\s*(.+)$/);
    if (toolLead) {
      const arg = toolLead[1].trim();
      line = toolLead[2].trim();
      if (arg && line.startsWith(`${arg}:`)) line = line.slice(arg.length + 1).trim();
    }
    const onlyExit = line.match(/^\(?exit(?:ed|\s+code)?\s+(-?\d+)\)?$/i);
    if (onlyExit) return `exit ${onlyExit[1]}`;
    line = line.replace(/\s*\(exit\s+-?\d+\)\s*$/i, "").trim();
    if (line.length > 48) {
      const semi = line.indexOf("; ");
      if (semi >= 12 && semi <= 48) line = line.slice(0, semi);
    }
    return deps.toolText(line, 48);
  }

// One row of a tree of calls (run_code's, or a summary line's once opened):
// its branch, its line, and the body it opens to. A row with no branch
// glyph of its own takes ├, or └ as its level's last (CSS).
function consoleTreeRowHtml({ key, branch = "", head, body, state, tool = "", title = "", open = false, tag = "div", attrs = "" }) {
    const tip = title ? ` title="${deps.escapeHtml(title)}"` : "";
    return `<${tag} class="chat-console-codecall is-${state}"${key ? ` data-step="${deps.escapeHtml(key)}"` : ""}${tool ? ` data-tool="${deps.escapeHtml(tool)}"` : ""}${attrs}><div class="chat-step-main"><div class="chat-step-head">` +
      (body ? `<button type="button" class="chat-step-toggle" data-step-toggle aria-expanded="${open}"${tip}>` : `<div class="chat-step-toggle"${tip}>`) +
      `<span class="chat-console-branch${branch ? "" : " is-auto"}" aria-hidden="true">${branch}</span><span class="chat-console-codeline">${head}</span>${body ? "</button>" : "</div>"}</div>` +
      (body ? `<div class="chat-step-reveal${open ? " is-open" : ""}"><div class="chat-step-reveal-inner">${body}</div></div>` : "") + `</div></${tag}>`;
  }

// How a call's dot reads: a non-zero exit Console prints as an error
// ("Error: Exit code 1") is one, though grep's exit 1 stays finished; a watch
// that reached its timeout stopped as asked; started background work whose
// ending a later row reports reads finished.
function consoleCallState(trace, presentation) {
    if (deps.ccStartedOnly(trace, presentation)) return "done";
    if (trace.name === "monitor" && deps.executionState(trace) === "timed_out") return "interrupted";
    if (presentation.state === "warning" && trace.name === "run_terminal_command" &&
        deps.ccExitMeaning(deps.displayCommand(trace), deps.shellExitCode(trace)).isError) return "error";
    return presentation.state;
  }

// A call's truncation note goes under its output, never on its line: the
// notes a body drew for itself go, and one closes the body.
function consoleWithTruncNote(trace, html) {
    const note = consoleTruncationNote(trace).replace(/<[^>]*>/g, "");
    if (!note) return html;
    const body = String(html || "").replace(/<span class="chat-tool-truncated[^"]*">[^<]*<\/span>/g, "");
    return `${body}<div class="chat-console-truncnote">${note}</div>`;
  }

// A call as a row of a tree: its line with how it ended beside it (the
// words its own row uses), and the output it opens to. A long command is cut
// on its line and wraps whole when the row opens.
function consoleTreeCall(trace, live) {
    const p = deps.toolPresentation(trace, live);
    const state = consoleCallState(trace, p);
    const fold = p.running ? null : consoleFold(trace, p, false);
    const metaHtml = p.running ? "running…" : fold.statusHtml ?? consoleStatusHtml(fold.status);
    const meta = p.running ? metaHtml : fold.status;
    // A failed call opens to its error once, whole and red, in place of the
    // one on its line, which a narrow screen cuts however short it is.
    const errorFold = p.failed && !["run_terminal_command", "get_command_output"].includes(trace.name) && /^(Error|Cancelled|Not run): /.test(fold.status);
    const errorBody = errorFold
      ? `<div class="chat-console-lines is-error"><div class="chat-console-stdout">${deps.escapeHtml(fold.openStatus || fold.status)}</div></div>${fold.full}` : "";
    const stdoutPreview = errorBody ? true : trace.name === "run_terminal_command" && !p.running && !fold.keep && Boolean(fold.full);
    const head = `${deps.consoleCallHtml({ ...trace, host: "" }, p, false)}${meta ? `<span class="chat-console-dim chat-console-codemeta${stdoutPreview ? " is-stdout-preview" : ""}">${metaHtml}</span>` : ""}`;
    const command = trace.name === "run_terminal_command" ? deps.displayCommand(trace) : "";
    // The command opens above its output only when the line shows its
    // description, or cuts it short.
    const shown = command && !trace.description && !command.includes("\n") && command.length <= 80;
    // A failed command opens to its output: its line already says how it failed.
    const detail = consoleDetailHtml(command ? { ...trace, command: "" } : trace, command ? false : p.failed, p.running);
    // A failed command's one line of output stays under it when its line is too long to show it all.
    const output = consoleLooseSame(detail, meta) && !(fold?.keep && command.length + String(meta).length > 90) ? "" : detail;
    const body = errorFold ? errorBody : consoleWithTruncNote(trace, (command && !shown ? consoleCommandHtml(trace) : "") + output);
    return { head, body, state, tool: trace.name, title: command || trace.path || "" };
  }

// A summary line's call, opened: one row of its tree. A folded row's output
// is drawn as it opens (tool-rows.js fillLazyBody); part "body" draws it.
function consoleTreeCallHtml(trace, key, live, open, { lazy = false, part = "" } = {}) {
    const call = consoleTreeCall(trace, live);
    if (part === "body") return call.body;
    const body = call.body && lazy && !open ? `<template data-lazy-body${live ? " data-live" : ""}></template>` : call.body;
    return consoleTreeRowHtml({ ...call, key, body, open: Boolean(call.body) && open, tag: "li",
      attrs: ` data-execution="${deps.escapeHtml(deps.executionIdentity(trace))}"` });
  }

// Text that only repeats a call's line in other words (case, dashes, a
// shorter form of it) is not drawn again under it.
function consoleLooseSame(html, text) {
    const norm = (value) => String(value || "").replace(/<[^>]*>/g, " ").replace(/&[a-z#0-9]+;/gi, " ")
      .replace(/[–—]/g, "-").replace(/\s+/g, " ").trim().toLowerCase();
    const body = norm(html);
    const line = norm(text);
    // An image has no text, but is not empty.
    if (/<img\b/i.test(String(html || ""))) return false;
    return !body || (Boolean(line) && !String(html || "").replace(/<[^>]*>/g, "").trim().includes("\n") && line.includes(body));
  }

function consoleStatusHtml(text) {
    return deps.escapeHtml(text)
      .replace(/^(Read|Wrote|Added|Removed|Found|Listed) (\d[\d,]*)/, "$1 <b>$2</b>")
      .replace(/^(Received) ([\d.,]+)/, "$1 <b>$2</b>")
      .replace(/( across )(\d[\d,]*)/, "$1<b>$2</b>")
      .replace(/(, removed )(\d[\d,]*)/, "$1<b>$2</b>")
      .replace(/^(Wrote <b>[^<]*<\/b> lines? to )(.+)$/, "$1<b>$2</b>");
  }

function consoleDetailHtml(trace, failed, running) {
    if (trace?.name === "read_file" && trace.image && !failed && !running) return deps.toolImageHtml(trace);
    if (trace && ["read_file", "write_file"].includes(trace.name) && !failed) {
      const body = trace.name === "write_file" ? (typeof trace.content === "string" ? trace.content : "") : consoleFileBody(trace);
      if (!body) return "";
      return `<div class="chat-console-out is-file">${deps.fileBodyHtml(trace, body)}</div>${trace.name === "read_file" ? consoleTruncationNote(trace) : ""}`;
    }
    if (trace && deps.isSearchTool(trace.name) && !failed && trace.results?.length) {
      return `<div class="chat-console-out is-web">${deps.webResultsHtml(trace.results)}</div>`;
    }
    if (trace && trace.name === "read_url" && !failed && trace.results?.length) {
      const row = trace.results[0];
      const text = String(row.snippet || "").trim();
      return `<div class="chat-console-out is-web">${deps.webResultsHtml([row], 1)}${text ? `<pre class="chat-console-out is-stdout">${deps.escapeHtml(deps.toolText(text, 1200))}</pre>` : ""}</div>`;
    }
    if (trace && trace.name === "search_replace") {
      const diff = consoleEditDiff(trace);
      if (diff) return `<div class="chat-console-out is-diff">${consoleDiffHtml(diff, { numbers: trace.name !== "search_replace" || /^@@\s+-\d+/.test(diff) })}</div>`;
    }
    let body = deps.consoleOutputText(trace, failed, running);
    if (!body) return "";
    const structured = failed || running ? null : deps.structuredToolHtml(trace, body);
    if (structured !== null) return structured ? `<div class="chat-console-out is-structured">${structured}</div>` : "";
    if ((trace.name === "grep" || trace.name === "glob") && !body.includes("\n") && (body.match(/:\d+:/g) || []).length > 1) {
      body = body.replace(/\s+(\/(?:home|Users|var|tmp|opt|usr)|[A-Za-z]:\\|\S+:\d+:)/g, "\n$1").trim();
    }
    // Output reads as a diff only under a diff header: `ls -l` rows and
    // markdown bullets also start with "-".
    if (deps.looksLikeDiff(body) && /^(diff --git |@@ -\d|\+\+\+ )/m.test(body)) return `<div class="chat-console-out is-diff">${consoleDiffHtml(body)}</div>`;
    const lines = String(body).replace(/\s+$/, "").replace(/^\s*\n/, "").split("\n");
    const inner = lines.map((line) => `<div class="chat-console-stdout">${deps.renderAnsi(line) || " "}</div>`).join("");
    return `<pre class="chat-console-out is-stdout${deps.isCodeOutputTool(trace.name) ? " is-code" : ""}">${inner}</pre>`;
  }

function agentTraceWorkMs(trace) {
    if (!trace || !["spawn_subagent", "get_subagent_output"].includes(trace.name)) return undefined;
    const work = Number(trace.agent_work_ms);
    if (Number.isFinite(work) && work >= 0) return work;
    if (trace.name === "spawn_subagent" && !deps.toolBackground(trace)) return undefined;
    return null;
  }

function consoleDurationLabel(trace) {
    const work = agentTraceWorkMs(trace);
    const ms = work !== undefined ? Number(work ?? NaN) : Number(trace ? (trace.execution_duration_ms ?? trace.duration_ms ?? trace.elapsed_ms) : NaN);
    if (!Number.isFinite(ms) || ms < 0) return "";
    const s = Math.max(1, Math.round(ms / 1000));
    if (s < 60) return `${s}s`;
    return deps.formatActivityClock(s);
  }

// What a todo_write changed, against the newest landed todo_write before it
// in the chat (the model re-sends the whole list every call): "Finished
// “Run checks”, started “Bump version”", a count when several moved at
// once. "" when nothing changed, or for a call that is not in the chat's own
// messages (a subagent's), which has no list before it to compare with.
function todoChange(trace) {
    let before = [];
    let found = false;
    for (const msg of deps.messages || []) {
      for (const other of Array.isArray(msg?.tools) ? msg.tools : []) {
        if (other === trace) { found = true; break; }
        if (other?.name === "todo_write" && other.status !== "error" && !other.error && Array.isArray(other.todos)) before = other.todos;
      }
      if (found) break;
    }
    if (!found) return "";
    const was = new Map(deps.normalizeTodos(before).map((item) => [item.id, item]));
    const now = deps.normalizeTodos(trace.todos);
    const moved = { added: [], completed: [], in_progress: [], cancelled: [] };
    for (const item of now) {
      const old = was.get(item.id);
      if (!old) moved.added.push(item);
      else if (old.status !== item.status && item.status in moved) moved[item.status].push(item);
    }
    const kept = new Set(now.map((item) => item.id));
    const removed = [...was.values()].filter((item) => !kept.has(item.id));
    const text = [["added", moved.added], ["finished", moved.completed], ["started", moved.in_progress], ["cancelled", moved.cancelled], ["removed", removed]]
      .filter(([, items]) => items.length)
      .map(([verb, items]) => `${verb} ${items.length === 1 ? `“${deps.shortToolText(items[0].content, 48)}”` : `${items.length} todos`}`)
      .join(", ");
    return text && text.charAt(0).toUpperCase() + text.slice(1);
  }

function consoleResultLine(trace, presentation) {
    const { running, failed, interrupted } = presentation;
    const name = trace && trace.name;
    if (running && name === "run_terminal_command" && deps.toolBackground(trace)) return "Running in the background";
    if (running && name === "run_terminal_command") return `$ ${deps.displayCommand(trace) || "command"}`;
    if (running && name === "spawn_subagent") return deps.toolBackground(trace) ? "Backgrounded agent" : deps.ccAgentLastCall(trace.agent_recent) || "Initializing…";
    if ((name === "monitor") && !failed && !interrupted) {
      // The call returns at once; events print as their own rows. The watch's
      // deadline sits on the line under it, like every other pending call.
      const n = Number(trace.event_count);
      const events = Number.isFinite(n) && n > 0 ? `${n} ${n === 1 ? "event" : "events"}` : "";
      if (deps.executionState(trace) === "completed") return events ? `Watch ended, ${events}` : "Watch ended";
      return events ? `Watching, ${events} so far` : "Watching…";
    }
    if ((running) && name === "read_url") return "Fetching…";
    if (running && deps.isSearchTool(name)) return "Searching…";
    if (running && name === "get_subagent_output") return "Waiting for the agent…";
    if (running) return presentation.statusLabel === "Stopping" ? "Stopping…" : "Running…";
    if (failed) return String(trace.error || trace.summary || "failed").replace(/\s+/g, " ").trim().replace(/^timed_out$/, "Timed out");
    if (interrupted) return "Stopped";
    if (trace.wake_state === "dropped") return "Report not delivered";
    const preview = String(trace.preview || trace.summary || "").replace(/\s+/g, " ").trim();
    if ((name === "read_url") && Number(trace.bytes) > 0) {
      // The parenthetical is the HTTP status line: "OK" only where the
      // status actually says so.
      const code = Number(trace.http_status) || 200;
      return `Received ${deps.ccBytes(trace.bytes)} (${code}${code >= 200 && code < 300 ? " OK" : ""})`;
    }
    if (name === "read_url") {
      const host = deps.pageHost(trace.url);
      if (preview && preview !== "still running" && preview.length < 72) return preview;
      return host || "Done";
    }
    if (name === "read_file") {
      const n = deps.consoleLineCount(trace);
      if (n) return `Read ${n} line${n === 1 ? "" : "s"}`;
      if (/^\d+\s+lines?/i.test(preview)) return preview.replace(/^(\d+\s+lines?).*/i, "Read $1");
      return "Read";
    }
    if (name === "list_dir") {
      const n = deps.consoleLineCount(trace);
      if (n) return `${n} ${n === 1 ? "entry" : "entries"}`;
      return preview || "listed";
    }
    if (name === "write_file") {
      const path = deps.compactPath(trace.path || ".", trace, 72);
      const n = typeof trace.content === "string" ? trace.content.replace(/\s+$/, "").split("\n").length : 0;
      if (n) return `Wrote ${n} line${n === 1 ? "" : "s"} to ${path}`;
      // The write receipt says whether the file was created and its size.
      const receipt = typeof trace.output === "string"
        ? deps.cleanToolOutput(trace, trace.output).trim().match(/^(created|wrote) \S+ \((\d+) bytes\)$/) : null;
      if (receipt) return `${receipt[1] === "created" ? "Created" : "Wrote"} ${path} (${receipt[2]} bytes)`;
      return path ? `Wrote ${path}` : "Wrote file";
    }
    if (name === "search_replace") {
      const added = Number(trace.added ?? trace.lines_added);
      const removed = Number(trace.removed ?? trace.lines_removed);
      const counted = consoleDiffCounts(consoleEditDiff(trace) || "");
      return consoleChangeText(Number.isFinite(added) ? added : counted.added, Number.isFinite(removed) ? removed : counted.removed) || "Updated";
    }
    if (name === "todo_write") {
      const todos = deps.normalizeTodos(trace.todos);
      if (todos.length) {
        const done = todos.filter((item) => item.status === "completed").length;
        const change = todoChange(trace);
        return `${change || `${todos.length} ${todos.length === 1 ? "todo" : "todos"}`}, ${done}/${todos.length} done`;
      }
      return "no todos";
    }
    if (name === "run_terminal_command") {
      if (deps.toolBackground(trace)) {
        const exit = deps.shellExitCode(trace);
        if (exit === 0) return `Background command completed (exit code 0)`;
        if (exit !== null) return `Background command exited ${exit}`;
      }
      const exit = deps.shellExitCode(trace);
      if (exit !== null && exit !== 0) return `exit ${exit}`;
      return preview && preview !== "still running" ? deps.shortToolText(preview, 100) : (deps.displayCommand(trace) || "Done");
    }
    if (name === "kill_command") {
      // The header names the target; this says what the stop found.
      const already = preview.match(/^already (\w+)$/);
      if (!already) return "Stopped";
      if (already[1] === "completed") return Number.isInteger(trace.exit_code) ? `Already finished (exit ${trace.exit_code})` : "Already finished";
      return already[1] === "failed" || already[1] === "timed_out" ? `Already ${already[1].replace("_", " ")}` : "Already stopped";
    }
    if (name === "kill_subagent") {
      const already = preview.match(/^already (\w+)/);
      return already ? `Already ${already[1]}, nothing to stop` : "Subagent stopped";
    }
    if (name === "scratch") {
      const read = preview.match(/^(\S+) \((\d+) chars\)$/);
      if (read) return `Read ${read[1]} (${Number(read[2]).toLocaleString()} chars)`;
      const slots = preview.match(/^(\d+) slots$/);
      if (slots) return `Pad holds ${slots[1]} ${slots[1] === "1" ? "slot" : "slots"}`;
      return preview || "Done";
    }
    if (name === "spawn_subagent") {
      const took = consoleDurationLabel(trace);
      if (took) return `finished in ${took}`;
      return preview && preview !== "still running" ? deps.shortToolText(preview, 100) : "finished";
    }
    // A loaded skill reads as what it is for: its description, else the
    // body's first line of prose. The whole body opens below.
    if (name === "load_skill") {
      if (trace.path) return `Loaded ${deps.shortToolText(trace.path, 100)}`;
      const about = deps.ccFlat(trace.summary) || skillBodyLead(trace.output);
      return about ? deps.shortToolText(about, 160) : "Loaded skill";
    }
    if (name === "read_transcript") {
      const range = deps.transcriptRange(trace);
      return range ? `Read ${range}` : (preview || "Read transcript");
    }
    if (name === "propose_skill") return "Drafted for your review";
    if (name === "search_tools") {
      if (String(trace.query || "") === "hosts") return "Listed connected hosts";
      if (String(trace.query || "") === "skills") return "Listed installed skills";
      const loaded = String(trace.preview || "").split(",").map((v) => v.trim()).filter(Boolean).length;
      return loaded ? `${loaded} tool${loaded === 1 ? "" : "s"} loaded` : "Checked available tools";
    }
    if (name === "get_command_output") {
      const text = preview && preview !== "still running" ? preview : "";
      return text && text !== deps.displayCommand(trace) ? deps.shortToolText(text, 100) : "No output";
    }
    if (name === "create_artifact" || name === "update_artifact" || name === "edit_artifact") {
      const v = trace.version != null ? ` v${trace.version}` : "";
      return `${name === "create_artifact" ? "Created" : name === "edit_artifact" ? "Edited" : "Updated"}${v}`;
    }
    if (name === "read_artifact") return trace.preview ? `Read ${deps.shortToolText(String(trace.preview), 80)}` : "Read source";
    if (name === "get_subagent_output") {
      // The header names the agent; this says how the wait ended. A join that
      // returned while its child was still going is stored done with
      // execution_status running (chat_runtime rewrites the call, not the
      // child). Same signal the bash Wait reads; "finished" here is a lie.
      if (deps.executionState(trace) === "running" || String(trace.preview || "") === "still running") return "Still running";
      const took = consoleDurationLabel(trace);
      const verb = presentation.failed ? "Failed" : presentation.interrupted ? "Stopped" : "Finished";
      return took ? `${verb} in ${took}` : verb;
    }
    if (name === "search_models") {
      let data = null;
      try { data = JSON.parse(String(trace.output || "")); } catch (_) { data = null; }
      const n = data && Array.isArray(data.models) ? data.models.length : NaN;
      if (Number.isFinite(n)) return n ? `Found ${n} ${n === 1 ? "model" : "models"}` : "No models found";
    }
    if (name === "list_subagents") {
      const rows = deps.agentListRows(trace.output);
      if (!rows) return preview && preview !== "still running" ? deps.shortToolText(preview, 80) : "Listed subagents";
      if (!rows.length) return "No subagents";
      const counts = new Map();
      rows.forEach((row) => {
        const status = row.status === "queued" ? "running" : String(row.status || "listed");
        counts.set(status, (counts.get(status) || 0) + 1);
      });
      return [...counts].map(([status, n]) => `${n} ${status.replace(/_/g, " ")}`).join(", ");
    }
    if (name === "monitor") {
      const n = Number(trace.event_count);
      if (Number.isFinite(n)) return `${n} ${n === 1 ? "event" : "events"}`;
      return preview || "watching";
    }
    if (name === "grep" || name === "glob") {
      const n = deps.consoleMatchCount(trace);
      const lines = String(trace.output ? deps.cleanToolOutput(trace, trace.output) : trace.preview || "").split("\n").map((line) => line.trim()).filter(Boolean);
      if (n <= 1 && lines[0] && lines[0].length <= 140) return lines[0];
      if (n) return `${n} ${n === 1 ? "match" : "matches"}`;
      return "";
    }
    if (deps.isSearchTool(name)) {
      const hits = Array.isArray(trace.results) ? trace.results.length : 0;
      if (hits) return `${hits} ${hits === 1 ? "result" : "results"}`;
      const queries = deps.searchQueries(trace);
      if (queries.length) return queries.length === 1 ? "1 query" : `${queries.length} queries`;
      return "Done";
    }
    // A one-word server receipt ("done", "saved", "forgotten") reads capitalised.
    return preview && preview !== "still running" ? deps.shortToolText(preview.replace(/^[a-z]+$/, (word) => word[0].toUpperCase() + word.slice(1)), 80) : "Done";
  }

  return { consoleCallState, consoleWithTruncNote, consoleTreeCall, consoleTreeCallHtml, consoleTreeRowHtml, consoleLooseSame, consoleCommandHtml, consoleCodeFold, consoleLastLine, consoleDiffHtml, consoleFileBody, consoleChangeText, consoleDiffCounts, consoleStdoutHtml, consoleTailHtml, consoleTruncationNote, ccTimeoutNote, consoleSameText, consoleFold, consoleStatusHtml, consoleDetailHtml, agentTraceWorkMs, consoleDurationLabel, consoleResultLine };
}
