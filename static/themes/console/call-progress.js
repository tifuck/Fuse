// call-progress presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
function ccCallClockHtml(trace, presentation) {
    const name = trace && trace.name;
    // A settled web search says how long it took on its own line.
    if (!name || name === "spawn_subagent" || (deps.isSearchTool(name) && !presentation.running)) return "";
    // A background launch returns at once; its clock runs only while its
    // process does. (A Wait on it is flagged background too and keeps its own.)
    // Its finish (backgroundResult) shows how long the command ran.
    if (name === "run_terminal_command" && deps.toolBackground(trace) && !presentation.running && !trace.backgroundResult) return "";
    // A monitor's call returns at once and then keeps watching, so it ticks
    // while it does. Every running clock anchors on the server's started_ms.
    if (presentation.running || (name === "monitor" && deps.executionPending(trace))) {
      const since = deps.ccSince(trace);
      return `<span class="chat-console-took" data-cc-clock="elapsed" data-since="${since}">${deps.ccElapsedText(since)}</span>`;
    }
    // A settled Await's line already says how long ("Agent "…" finished ·
    // 41s", or "still running"); a header clock beside it would be a second,
    // different number.
    if (name === "get_subagent_output") return "";
    // A Wait's elapsed_ms and duration_ms belong to the command it waited on;
    // its own time is the call's.
    const ms = Number(trace.backgroundResult
      ? trace.execution_duration_ms ?? trace.latency_ms ?? trace.duration_ms
      : name === "run_terminal_command"
      ? trace.execution_duration_ms ?? trace.call_duration_ms ?? trace.duration_ms
      : name === "get_command_output" ? trace.call_duration_ms : trace.call_duration_ms ?? trace.duration_ms);
    return Number.isFinite(ms) && ms >= 2000 ? `<span class="chat-console-took"> ${deps.escapeHtml(deps.ccDuration(ms))}</span>` : "";
  }

function ccCallName(item) {
    return CC_CALL_NAMES[item && item.name] || String((item && item.name) || "tool");
  }

function ccCallSummary(item) {
    if (!item) return "";
    const clip = (value) => deps.ccClip(deps.ccFlat(value), 50);
    switch (item.name) {
      case "run_terminal_command": return clip(item.description || item.command);
      case "read_file": case "write_file": case "search_replace": case "list_dir": case "copy_file": return item.path ? deps.compactPath(item.path, item, 50) : "";
      case "grep": case "glob": return clip(item.pattern);
      case "fetch_url": return clip(item.url);
      case "web_search": return clip(item.query);
      case "spawn_subagent": case "monitor": return clip(item.description);
      default: return clip(item.description || item.command || item.path || item.pattern || item.url || item.query || "");
    }
  }

function ccCallKind(item) {
    const name = item && item.name;
    if (name === "read_file") return "read";
    if (name === "grep" || name === "glob") return "search";
    if (name === "run_terminal_command") {
      const kind = deps.ccShellKind(item.command || "");
      if (kind.isSearch) return "search";
      if (kind.isRead) return "read";
    }
    return "";
  }

function ccCountsText(search, read, active) {
    const parts = [];
    const add = (verb, rest) => parts.push(`${parts.length ? verb : verb.charAt(0).toUpperCase() + verb.slice(1)} ${rest}`);
    if (search) add(active ? "searching for" : "searched for", `${search} ${search === 1 ? "pattern" : "patterns"}`);
    if (read) add(active ? "reading" : "read", `${read} ${read === 1 ? "file" : "files"}`);
    return parts.join(", ") + (active ? "…" : "");
  }

function ccAgentLastCall(recent) {
    const items = Array.isArray(recent) ? recent : [];
    let search = 0;
    let read = 0;
    for (let i = items.length - 1; i >= 0; i -= 1) {
      const kind = ccCallKind(items[i]);
      if (kind === "search") search += 1;
      else if (kind === "read") read += 1;
      else break;
    }
    if (search + read >= 2) return ccCountsText(search, read, true);
    const done = [...items].reverse().find((item) => item && item.status && item.status !== "running");
    if (!done) return "";
    const summary = ccCallSummary(done);
    return summary ? `${ccCallName(done)}: ${summary}` : ccCallName(done);
  }

function ccCallLine(item) {
    const name = ccCallName(item);
    const arg = item.name === "run_terminal_command" ? deps.ccClip(deps.ccFlat(item.command), 80) : ccCallSummary(item);
    return arg ? `${name}(${arg})` : name;
  }

function ccAgentProgressHtml(trace) {
    const items = Array.isArray(trace.agent_recent) ? trace.agent_recent : [];
    if (!items.length) return "";
    const entries = [];
    items.forEach((item) => {
      const kind = ccCallKind(item);
      const last = entries[entries.length - 1];
      if (kind && last && last.counts) {
        last.counts[kind] += 1;
        last.calls += 1;
        return;
      }
      if (kind) entries.push({ counts: { search: kind === "search" ? 1 : 0, read: kind === "read" ? 1 : 0 }, calls: 1 });
      else entries.push({ item, calls: 1 });
    });
    const shown = entries.slice(-3);
    const shownCalls = shown.reduce((sum, entry) => sum + entry.calls, 0);
    const total = Math.max(Number(trace.agent_tool_uses) || 0, items.length);
    const hidden = Math.max(0, total - shownCalls);
    const rows = shown.map((entry, index) => {
      const text = entry.counts
        ? ccCountsText(entry.counts.search, entry.counts.read, index === shown.length - 1)
        : ccCallLine(entry.item);
      return `<div class="chat-console-agent-step">${deps.escapeHtml(text)}</div>`;
    }).join("");
    return `<div class="chat-console-progress is-agent">${rows}` +
      (hidden > 0 ? `<div class="chat-console-more">… +${hidden} ${hidden === 1 ? "tool use" : "tool uses"}</div>` : "") + `</div>`;
  }

function ccAgentType(trace) {
    const type = String((trace && trace.subagent_type) || "").trim();
    if (!type || type === "general-purpose") return "Agent";
    return type.charAt(0).toUpperCase() + type.slice(1);
  }

function ccAgentDoneText(trace) {
    const uses = Number(trace.agent_tool_uses);
    const tokens = Number(trace.agent_tokens);
    const work = Number(trace.agent_work_ms);
    const parts = [];
    if (Number.isFinite(uses) && uses >= 0 && trace.agent_tool_uses != null) parts.push(uses === 1 ? "1 tool use" : `${uses} tool uses`);
    if (Number.isFinite(tokens) && tokens > 0) parts.push(`${deps.ccTokens(tokens)} tokens`);
    if (Number.isFinite(work) && work >= 0 && trace.agent_work_ms != null) parts.push(deps.ccDuration(Math.max(1000, work)));
    return parts.length ? `Done (${parts.join(", ")})` : "Done";
  }

// Background work (a command, a watch, a run_code) whose ending a later row
// reports (its delivered result, the watch's end notice, a Stop Task, or a
// Wait that saw it end) keeps its own row at "started", so the ending reads
// once, where it arrived. One pass over the chat serves a whole paint.
let endsReported = null;
function ccEndReported(id) {
    if (!endsReported) {
      endsReported = new Set();
      queueMicrotask(() => { endsReported = null; });
      const ended = (t) => t && t.backgroundResult && !t.agentReport && t.status !== "running";
      const add = (t) => { const key = String(deps.executionIdentity(t) || ""); if (key) endsReported.add(key); };
      for (const msg of deps.messages || []) {
        for (const t of msg.autoSteps || []) if (ended(t)) add(t);
        for (const part of msg.segments || []) {
          if (part && part.type === "delivery" && part.text) for (const t of deps.deliveryTraces(part.text)) if (ended(t)) add(t);
        }
        for (const t of msg.tools || []) {
          const state = t && deps.executionState(t);
          if (t && (t.name === "kill_command" || (t.name === "get_command_output" && state && !["running", "queued", "cancelling"].includes(state)))) add(t);
        }
      }
    }
    return endsReported.has(String(id || ""));
  }

function ccStartedOnly(trace, presentation) {
    if (!trace || trace.backgroundResult || presentation.running || deps.executionPending(trace)) return false;
    const background = trace.name === "monitor" || (["run_terminal_command", "run_code"].includes(trace.name) && deps.toolBackground(trace));
    return background && ccEndReported(deps.executionIdentity(trace));
  }

function consoleOnlyFold(trace, presentation, verbose) {
    const { running, failed, interrupted } = presentation;
    const name = trace && trace.name;
    if (name !== "run_code" && ccStartedOnly(trace, presentation)) {
      const status = name === "monitor" ? "Started watching" : "Started in the background";
      return { status, ...(name === "monitor" ? {} : { openStatus: status }), preview: "", full: "", keep: true };
    }
    if (interrupted && !running) return ccInterruptedFold(trace, name === "run_terminal_command");
    // Wait (Fuse's get_command_output) blocks on a background command; Claude
    // Code has no such call, so it reads as what it does.
    if (name === "get_command_output" && running) return { status: "Waiting for output…", preview: "", full: "" };
    if (running && !deps.toolBackground(trace) && deps.ccLiveText(trace)) {
      // The header says what it is doing. The command goes under it only
      // when a description took its place, with no clock of its own.
      const hint = name === "run_terminal_command" && deps.ccFlat(trace.description) ? deps.ccShellHint(trace) : "";
      if (name !== "run_terminal_command") {
        const doing = name === "read_file" ? (deps.ccImageRead(trace) ? "Viewing…" : "Reading…") : name === "list_dir" ? "Listing…" : "Searching…";
        return { status: doing, preview: "", full: "" };
      }
      // The command's own output, not a count of it: the last few lines, the
      // newest last, with the deadline at the end of the last one. A long last
      // line is cut short so the deadline stays on it.
      const out = typeof trace.output === "string" ? deps.cleanToolOutput(trace, trace.output).replace(/\s+$/, "") : "";
      const tail = out ? out.split("\n").slice(-4).map((line) => deps.ccClip(deps.ccFlat(line), 200)) : [];
      const note = deps.ccTimeoutNote(trace);
      const rows = [...(hint ? hint.split("\n") : []), ...tail].slice(-1);
      if (!rows.length) return { status: "", preview: "", full: "" };
      // A line ending in its progress ("[ 80%]", "42%", "3/10") keeps that end
      // when it is cut: the words before it give way instead.
      const progressHtml = (line) => {
        const [, text, tail] = line.match(/^(.*?)(\s*(?:\[\s*\d{1,3}(?:\.\d+)?%\s*\]|\(?\d{1,3}(?:\.\d+)?%\)?|\d+\/\d+))$/) || [, line, ""];
        return `<span class="chat-console-progress-text">${deps.escapeHtml(text)}</span>${tail ? `<span class="chat-console-progress-tail">${deps.escapeHtml(tail.trim())}</span>` : ""}`;
      };
      const html = rows.map((line, i) => `<div class="chat-console-dim chat-console-progress-line">${progressHtml(line)}${i === rows.length - 1 && note ? ` <span class="chat-console-timeout">${deps.escapeHtml(note)}</span>` : ""}</div>`).join("");
      return { status: "", preview: `<div class="chat-console-progress">${html}</div>`, full: "" };
    }
    if (name === "spawn_subagent") {
      const background = deps.toolBackground(trace);
      if (running) {
        if (background) return { status: "Backgrounded agent", preview: "", full: "" };
        return { status: ccAgentLastCall(trace.agent_recent) || "Initializing…", preview: "", full: ccAgentProgressHtml(trace) };
      }
      if (failed) {
        const fold = deps.ccErrorFold(String(trace.error || trace.summary || "Subagent failed").split("\n"));
        return { ...fold, full: ccAgentProgressHtml(trace) + fold.full };
      }
      const report = deps.consoleDetailHtml(trace, false, false);
      return { status: ccAgentDoneText(trace), preview: "", full: deps.consoleSameText(report, "") ? "" : report };
    }
    if (name === "run_terminal_command") {
      if (deps.toolBackground(trace)) {
        if (running && !["interrupted", "cancelled"].includes(trace.status)) return { status: "Running in the background", openStatus: "Running in the background", preview: "", full: "", keep: true };
        if (["interrupted", "cancelled"].includes(trace.status)) return { ...ccInterruptedFold(trace, true), keep: true };
        // Ended: say how, not what the launch said, then its newest output
        // line. (Interrupted is above.)
        const out = deps.consoleDetailHtml(trace, false, false);
        const exit = deps.shellExitCode(trace);
        const code = exit !== null ? ` (exit ${exit})` : "";
        const status = failed ? (deps.executionState(trace) === "timed_out" ? "Timed out in the background" : `Failed in the background${code}`)
          : `Completed in the background${code}`;
        const body = typeof trace.output === "string" ? deps.cleanToolOutput(trace, trace.output).replace(/\s+$/, "") : "";
        const line = body ? deps.consoleLastLine(body.split("\n")) : null;
        const full = deps.consoleSameText(out, "") || (line && !line.more) ? "" : out;
        const statusHtml = line ? `${deps.escapeHtml(status)}<span class="chat-console-dim"> — </span>${line.html}` : undefined;
        return {
          status: line ? `${status} — ${line.text}` : status,
          statusHtml,
          // Opened, the output prints above how it ended.
          openStatus: status, openStatusHtml: full ? undefined : statusHtml,
          preview: "", full, keep: true,
        };
      }
      const raw = typeof trace.output === "string" ? deps.cleanToolOutput(trace, trace.output)
        : [trace.preview, trace.summary].find((value) => { const text = String(value || "").trim(); return text && text !== "still running" && text !== "background task started"; }) || "";
      const lines = String(raw).replace(/\s+$/, "").split("\n");
      const empty = !String(raw).trim();
      const exit = deps.shellExitCode(trace);
      const meaning = deps.ccExitMeaning(deps.displayCommand(trace), exit);
      if (failed || meaning.isError) {
        if (exit !== null && exit !== 0) return deps.ccErrorFold([`Exit code ${exit}`, ...(empty ? [] : lines)], true);
        const failure = ccFailure(trace);
        return deps.ccErrorFold([deps.ccFlat(failure.error).replace(/^timed_out$/, "Timed out"), ...(failure.output ? failure.output.split("\n") : [])], true);
      }
      // No file diff here: a working-tree snapshot around the call cannot tell
      // its edits from another agent's in the same repository.
      if (empty) return { status: meaning.message || "(No output)", openStatus: meaning.message || "(No output)", preview: "", full: "" };
      // Folded, one line: the newest output line; the open prints it all,
      // under the command (a one-line output under it, too).
      const line = deps.consoleLastLine(lines);
      if (!line.more) return { status: line.text, statusHtml: line.html, openStatus: line.text, openStatusHtml: line.html, preview: "", full: "" };
      return { status: line.text, statusHtml: line.html, preview: "", full: deps.consoleDetailHtml(trace, false, false) };
    }
    if (name === "read_file" && !running && !failed && !interrupted) {
      const body = deps.consoleFileBody(trace);
      if (body) { const note = deps.consoleTruncationNote(trace); return { status: deps.consoleResultLine(trace, presentation), preview: "", full: `<div class="chat-console-out is-file">${deps.fileBodyHtml(trace, body, 10)}</div>${note}`, keep: Boolean(note) }; }
    }
    if (name === "run_terminal_command" && trace.backgroundResult && !running) {
      const body = typeof trace.output === "string" ? deps.cleanToolOutput(trace, trace.output).replace(/\s+$/, "") : "";
      if (body) { const status = deps.consoleResultLine(trace, presentation); return { status, openStatus: status, preview: "", full: deps.consoleDetailHtml(trace, false, false), keep: true }; }
    }
    if (name === "monitor" && deps.executionState(trace) === "timed_out") {
      return { status: `Stopped ${deps.ccTimeoutNote(trace) || "at its timeout"}`.trim(), preview: "", full: "" };
    }
    // copy_file: its error, then the receipt of which hosts took the file.
    if (failed && name === "copy_file" && !deps.ccNotRun(trace)) {
      const receipt = typeof trace.output === "string" ? deps.cleanToolOutput(trace, trace.output).replace(/\s+$/, "") : "";
      const error = String(trace.error || "failed").trim();
      return deps.ccErrorFold([error, ...(receipt && receipt !== error ? receipt.split("\n") : [])]);
    }
    if (failed && name !== "run_terminal_command" && name !== "get_command_output") {
      const lines = ccFailure(trace).error.split("\n");
      const target = String(trace.path || "").trim();
      if (target && lines[0]) {
        const clean = lines[0].replace(/^Error:\s*/i, "");
        if (clean.startsWith(`${target}:`)) lines[0] = clean.slice(target.length + 1).trim() || lines[0];
      }
      return deps.ccErrorFold(lines);
    }
    return null;
  }

// An interrupted command's kept output, then why it stopped: the output came
// first, so the note under it reads as where the run ended.
function ccInterruptedFold(trace, shell) {
    const text = ccInterruptedText(trace);
    const kept = shell && typeof trace.output === "string" ? deps.cleanToolOutput(trace, trace.output).replace(/\s+$/, "") : "";
    // Opened, a command prints first and why it stopped under it.
    const open = shell ? { openStatus: text } : {};
    if (!kept) return { status: text, ...open, preview: "", full: "", keep: false };
    // Folded, one line: why it stopped; the open prints the kept output.
    return { status: text, ...open, preview: "", full: deps.consoleDetailHtml(trace, false, false), keep: true };
  }

// What a failed call prints as its error, and what as its output. A call that
// failed before anything ran (no command execution behind it) keeps the
// model's result text as its output, and that text is the error: printed
// under the error it read as the same failure twice. When one contains the
// other the fuller one is the error, since it is what the model was told. A
// command's own output stays its output unless it only repeats the error.
function ccFailure(trace) {
    const notRun = deps.ccNotRun(trace);
    if (notRun) return { error: notRun, output: "" };
    const error = String((trace && (trace.error || trace.summary)) || "").trim();
    // Traces saved before calls kept their output carry only the preview.
    const stored = trace && (typeof trace.output === "string" ? trace.output
      : ["still running", "background task started"].includes(String(trace.preview || "").trim().toLowerCase()) ? "" : String(trace.preview || ""));
    const output = stored ? deps.cleanToolOutput(trace, stored).replace(/\s+$/, "").replace(/^\s*\n/, "") : "";
    const key = (text) => deps.ccFlat(text).toLowerCase().replace(/^(tool )?error: /, "");
    const ran = Boolean(deps.executionState(trace));
    if (!output) return { error: error || "failed", output: "" };
    if (!error) return ran ? { error: "failed", output } : { error: output, output: "" };
    if (key(output) === key(error) || (!ran && key(error).includes(key(output)))) return { error, output: "" };
    if (!ran && key(output).includes(key(error))) return { error: output, output: "" };
    return { error, output };
  }

function ccInterruptedText(trace) {
    const head = "Stopped";
    const error = String((trace && trace.error) || "").toLowerCase();
    const state = trace ? deps.executionState(trace) : "";
    if (/connector restarted/.test(error)) {
      return `${head}: ${trace.host ? `the connector on ${trace.host} restarted` : "the connector restarted"}`;
    }
    if (/connection lost/.test(error)) {
      return `${head}: ${trace.host ? `${trace.host} lost its connection` : "the connection was lost"}`;
    }
    if (/\b(agent|connector|host) is offline\b|went offline|disconnected/.test(error)) {
      return `${head}: ${trace.host ? `${trace.host} went offline` : "the machine went offline"}`;
    }
    if (state === "cancelled" || /cancel/.test(error) || (trace && trace.status === "cancelled")) {
      const who = /(stopped|interrupted) by the user/.test(error) ? `${head} by user` : head;
      return trace && trace.termination_confirmed === false && trace.name === "run_terminal_command"
        ? `${who}: the process may still be running`
        : who;
    }
    if (state === "lost") return `${head}: the result was lost`;
    return `${head}: the run ended before it finished`;
  }

function ccCleanBackgroundEnd(trace) {
    if (!trace || trace.name !== "run_terminal_command" || !trace.backgroundResult || trace.status !== "done") return false;
    const state = deps.executionState(trace);
    if (["cancelled", "interrupted", "lost", "timed_out"].includes(state)) return false;
    const exit = deps.shellExitCode(trace);
    return exit === null || exit === 0;
  }

function consoleMonitorEventHtml(trace, key) {
    const body = String(trace.summary || trace.preview || "").replace(/\r\n?/g, "\n").replace(/^\s*\n|\s+$/g, "");
    const lines = body ? body.split("\n") : [];
    const description = deps.ccFlat(trace.description);
    const label = description || deps.ccFlat(trace.url) || deps.ccFlat(deps.displayCommand(trace)) || "monitor";
    const row = (headHtml, hang) => (
      `<li class="chat-step is-console-notice is-plain${hang ? " is-event" : ""}" data-execution="${deps.escapeHtml(deps.executionIdentity(trace))}"${hang ? ` data-step="${deps.escapeHtml(key)}"` : ""}>` +
      `<span class="chat-step-node" aria-hidden="true"></span>` +
      `<div class="chat-step-main">${headHtml}${hang}</div></li>`
    );
    const stdout = (rows) => `<pre class="chat-console-out is-stdout">${rows.map((line) => `<div class="chat-console-stdout">${deps.renderAnsi(line) || " "}</div>`).join("")}</pre>`;
    const branch = `<span class="chat-console-branch" aria-hidden="true">└</span>`;
    if (!description) {
      const firstAt = lines.findIndex((line) => line.trim());
      const first = firstAt >= 0 ? lines[firstAt].trim() : "event";
      const rest = firstAt >= 0 ? lines.length - firstAt - 1 : 0;
      const text = `Monitor event: ${deps.escapeHtml(deps.ccFlat(first))}<span class="chat-console-dim"> (${deps.escapeHtml(label)})</span>`;
      if (!rest) return row(`<span class="chat-console-notice-text">${text}</span>`, "");
      return row(
        `<div class="chat-step-head"><button type="button" class="chat-step-toggle chat-console-notice-text" data-step-toggle aria-expanded="false">${text}</button></div>`,
        `<div class="chat-console-hang is-event-more" data-step-toggle>${branch}<div class="chat-console-hang-body"><span class="chat-console-dim">… +${rest} ${rest === 1 ? "line" : "lines"}</span></div></div>` +
        `<div class="chat-step-reveal"><div class="chat-step-reveal-inner"><div class="chat-console-hang is-expanded">${branch}<div class="chat-console-hang-body">${stdout(lines)}</div></div></div></div>`
      );
    }
    const text = `Monitor event: ${deps.escapeHtml(description)}`;
    if (!lines.length) return row(`<span class="chat-console-notice-text">${text}</span>`, "");
    // The newest lines of the event, under the count of the older ones.
    const show = lines.length === 4 ? 4 : 3;
    const hidden = Math.max(0, lines.length - show);
    const preview = `<div class="chat-console-hang is-expanded">${branch}<div class="chat-console-hang-body">` +
      (hidden ? `<div class="chat-console-dim is-event-more" data-step-toggle>… +${hidden} ${hidden === 1 ? "line" : "lines"}</div>` : "") + `${stdout(lines.slice(hidden))}</div></div>`;
    if (!hidden) return row(`<span class="chat-console-notice-text">${text}</span>`, preview);
    return row(
      `<div class="chat-step-head"><button type="button" class="chat-step-toggle chat-console-notice-text" data-step-toggle aria-expanded="false">${text}</button></div>`,
      `<div class="is-event-preview">${preview}</div>` +
      `<div class="chat-step-reveal"><div class="chat-step-reveal-inner"><div class="chat-console-hang is-expanded">${branch}<div class="chat-console-hang-body">${stdout(lines)}</div></div></div></div>`
    );
  }

// A delivered subagent report, worded as Claude Code words its notification:
// Agent "<description>" finished / failed: <error> / was stopped. The first
// lines of the report sit under it; the rest opens in place, and the name
// opens the agent's pane.
function consoleAgentNoticeHtml(trace, key) {
    const label = deps.ccFlat(trace.description) || "subagent";
    // A resume notice (the user restarted the child) is not a report.
    const resumed = trace.state === "running";
    const stopped = trace.status === "interrupted";
    const failed = trace.status === "error";
    const head = resumed ? `Agent "${label}" was resumed`
      : stopped ? `Agent "${label}" was stopped`
      : failed ? `Agent "${label}" failed: ${deps.ccClip(deps.providerErrorLine(deps.ccFlat(trace.error)).replace(/^Subagent failed:\s*/i, "") || "Unknown error", 160)}`
      : `Agent "${label}" finished`;
    const tone = resumed ? "plain" : stopped ? "gold" : failed ? "red" : "green";
    const body = failed || resumed ? "" : String(trace.summary || "").replace(/\r\n?/g, "\n").replace(/^\s*\n|\s+$/g, "");
    const lines = body ? body.split("\n") : [];
    // The preview is the report's first lines of text; the whole report,
    // blank lines included, opens in place.
    const filled = lines.filter((line) => line.trim());
    const show = filled.length === 3 ? 3 : 2;
    const hidden = Math.max(0, filled.length - show);
    const branch = `<span class="chat-console-branch" aria-hidden="true">└</span>`;
    // Code spans read as code, not as backticks.
    const inline = (line) => deps.escapeHtml(line).replace(/`([^`]+)`/g, "<code>$1</code>");
    const text = (rows) => `<div class="chat-console-report">${rows.map((line) => `<div>${inline(line) || " "}</div>`).join("")}</div>`;
    const open = trace.child_id
      ? `<button type="button" class="chat-step-open" data-open-agent="${deps.escapeHtml(trace.child_id)}" aria-label="Open subagent">Open<span class="chat-open-target">&nbsp;subagent</span>&nbsp;↗</button>`
      : "";
    const headText = `<span class="chat-console-notice-text">${deps.escapeHtml(head)}</span>`;
    const preview = lines.length
      ? `<div class="chat-console-hang is-expanded${hidden ? " is-event-preview" : ""}">${branch}<div class="chat-console-hang-body">${text(filled.slice(0, show))}` +
        (hidden ? `<div class="chat-console-dim is-event-more" data-step-toggle>… +${hidden} ${hidden === 1 ? "line" : "lines"}</div>` : "") + `</div></div>`
      : "";
    const headHtml = hidden
      ? `<div class="chat-step-head"><button type="button" class="chat-step-toggle chat-console-notice-text" data-step-toggle aria-expanded="false">${deps.escapeHtml(head)}</button>${open}</div>`
      : `<div class="chat-step-head">${headText}${open}</div>`;
    const reveal = hidden
      ? `<div class="chat-step-reveal"><div class="chat-step-reveal-inner"><div class="chat-console-hang is-expanded">${branch}<div class="chat-console-hang-body">${text(lines)}</div></div></div></div>`
      : "";
    return (
      `<li class="chat-step is-console-notice is-agent-report is-${tone}${hidden ? " is-event" : ""}" data-agent-report="${deps.escapeHtml(trace.child_id || "")}"${hidden ? ` data-step="${deps.escapeHtml(key)}"` : ""}>` +
      `<span class="chat-step-node" aria-hidden="true"></span>` +
      `<div class="chat-step-main">${headHtml}${preview}${reveal}</div></li>`
    );
  }

// Result rows for background work handed to the main agent: a wake turn's
// message (msg.autoSteps) or a delivery segment inside a reply. Every
// delivery renders through here, so the same result always looks the same.
function consoleAutoStepsHtml(msg) {
    const traces = msg.autoSteps || [];
    const out = [];
    for (let i = 0; i < traces.length; i += 1) {
      const trace = traces[i];
      if (trace.repeat) continue;
      if (trace.agentReport) {
        out.push(consoleAgentNoticeHtml(trace, "wake-" + (msg.id || "") + "-" + i));
        continue;
      }
      if (trace.name === "monitor" && trace.backgroundResult && trace.status === "running") {
        out.push(consoleMonitorEventHtml(trace, "wake-" + (msg.id || "") + "-" + i));
        continue;
      }
      if (trace.backgroundResult && trace.status !== "running") {
        let j = i;
        while (ccCleanBackgroundEnd(traces[i]) && j + 1 < traces.length && ccCleanBackgroundEnd(traces[j + 1])) j += 1;
        if (j > i) {
          out.push(
            `<li class="chat-step is-console-notice is-green">` +
            `<span class="chat-step-node" aria-hidden="true"></span>` +
            `<div class="chat-step-main"><span class="chat-console-notice-text">${j - i + 1} background commands completed</span></div></li>`
          );
          i = j;
          continue;
        }
        // A finished background command prints as the call it is; a monitor's end stays a notice.
        out.push(trace.name === "monitor" ? deps.consoleWakeNoticeHtml(trace) : deps.toolStepHtml(trace, "wake-" + (msg.id || "") + "-" + i, false, false, null));
        continue;
      }
      out.push(deps.toolStepHtml(trace, "wake-" + (msg.id || "") + "-" + i, false, false, null));
    }
    return out.join("");
  }

// Subagents started together (or one on its own): "Spawned N subagents"
// ("Resumed" for task_id calls), then one line per child: its name, and in
// aligned columns its type, its counts once it settles and its clock
// (ticking while it runs). Calls that started nothing share one last row,
// which a tap opens to each call and the whole of why it failed.
// What a running child is doing shows in the agents strip, not here.
function ccAgentsGroupHtml(agents, live, stepOpen) {
    const rows = agents.map(({ entry }) => ({ trace: entry.trace, presentation: deps.toolPresentation(entry.trace, live) }));
    const running = rows.some((row) => row.presentation.running);
    const failed = rows.some((row) => row.presentation.failed);
    const stopped = rows.some((row) => row.presentation.interrupted);
    // A call refused before a child existed started nothing: the header
    // counts it apart instead of as spawned.
    const refused = ({ trace, presentation }) => presentation.failed && !trace.child_id;
    const fails = rows.filter(refused);
    const unstarted = fails.length;
    const n = rows.length - unstarted;
    const resumed = rows.filter((row) => row.trace.resumed && !refused(row)).length;
    const nameOf = (trace) => deps.ccFlat(deps.agentSubject(trace) || trace.description || "") || "subagent";
    const whyOf = (trace) => deps.ccFlat(deps.providerErrorLine(deps.ccFlat(trace.error || trace.summary)) || "").replace(/^subagent( failed)?:?\s*/i, "") || "failed";
    const last = rows.length - unstarted - (unstarted ? 0 : 1);
    const noun = (k) => k === 1 ? "subagent" : "subagents";
    const started = !n ? "" : !resumed ? `<b>Spawned</b> ${n} ${noun(n)}`
      : resumed === n ? `<b>Resumed</b> ${n} ${noun(n)}`
      : `<b>Spawned</b> ${n - resumed}, <b>resumed</b> ${resumed} ${noun(n)}`;
    const head = !unstarted ? started
      : n ? `${started}, <span class="chat-console-agent-outcome is-error">${unstarted} could not start</span>`
      : `<b>Could not start</b> ${unstarted} ${noun(unstarted)}`;
    const items = rows.filter((row) => !refused(row)).map(({ trace, presentation }, index) => {
      const name = nameOf(trace);
      const type = String(trace.subagent_type || "").trim();
      const tags = [type && type !== "general-purpose" ? type : "", deps.ccFlat(trace.model)].filter(Boolean).join(", ");
      const work = Number(trace.agent_work_ms);
      const hasWork = trace.agent_work_ms != null && Number.isFinite(work) && work >= 0;
      let stats = "";
      let clock = "";
      if (presentation.running) {
        // (agent_work_ms, _workSnap) tick together from the last poll; with
        // no work reported yet the clock runs from the spawn call's start. A
        // child with no live leg holds its clock.
        const base = hasWork ? Math.round(work) : 0;
        const since = hasWork ? trace._workSnap || Date.now() : deps.ccSince(trace);
        const state = ["Queued", "Stopping"].includes(presentation.statusLabel) ? `${presentation.statusLabel.toLowerCase()} ` : "";
        clock = hasWork && trace.agent_work_live === false
          ? `${state}${deps.ccDuration(Math.max(1000, base))}`
          : `${state}<span data-cc-clock="work" data-base="${base}" data-since="${since}">${deps.ccDuration(Math.max(1000, base + Date.now() - since))}</span>`;
      } else {
        const uses = Number(trace.agent_tool_uses);
        const tokens = Number(trace.agent_tokens);
        // A child that never started has no counts: its line says why.
        const why = presentation.failed && !(uses > 0) ? whyOf(trace) : "";
        const reason = why ? deps.ccClip(why, 90) : "";
        stats = reason ? deps.escapeHtml(reason) : [
          uses > 0 ? deps.escapeHtml(uses === 1 ? "1 tool use" : `${uses} tool uses`) : "",
          tokens > 0 ? `${deps.escapeHtml(deps.ccTokens(tokens))} tokens` : "",
        ].filter(Boolean).join(", ");
        const ms = hasWork ? work : deps.toolBackground(trace) ? NaN : Number(trace.call_duration_ms ?? trace.duration_ms);
        const took = Number.isFinite(ms) && ms >= 0 ? deps.ccDuration(Math.max(1000, ms)) : "";
        const outcome = presentation.failed ? `<span class="chat-console-agent-outcome is-error">failed</span>`
          : presentation.interrupted ? `<span class="chat-console-agent-outcome is-stopped">stopped</span>` : "";
        clock = [outcome, took ? deps.escapeHtml(took) : ""].filter(Boolean).join(" ");
        if (reason) stats = `<span class="chat-console-agent-reason" title="${deps.escapeHtml(why)}">${stats}</span>`;
      }
      // Where its report stands, once it has one to hand over.
      const wake = { held: "report waits for your next message", retrying: "report pending", dropped: "report not delivered" }[trace.wake_state];
      if (wake) stats = [stats, `<span class="chat-console-agent-wake is-${deps.escapeHtml(trace.wake_state)}">${wake}</span>`].filter(Boolean).join(", ");
      const id = deps.escapeHtml(trace.child_id || "");
      return (
        `<li class="chat-console-agent${presentation.running ? " is-running" : ""}${trace.child_id ? " is-openable" : ""}"${id ? ` data-open-agent="${id}" role="button" tabindex="0" title="Open subagent"` : ""}>` +
        `<span class="chat-console-branch" aria-hidden="true">${index === last ? "└" : "├"}</span>` +
        `<span class="chat-console-agent-name"><span class="chat-console-agent-label">${deps.escapeHtml(name)}</span></span>` +
        `<span class="chat-console-agent-type">${deps.escapeHtml(tags)}</span>` +
        `<span class="chat-console-agent-stats${stats.includes("chat-console-agent-reason") ? " is-reason" : ""}">${stats}</span>` +
        `<span class="chat-console-agent-clock">${clock}</span></li>`
      );
    }).join("") + (unstarted ? (() => {
      // Each reason once, with how many calls gave it.
      const counts = new Map();
      fails.forEach(({ trace }) => counts.set(whyOf(trace), (counts.get(whyOf(trace)) || 0) + 1));
      const summary = [...counts].map(([why, k]) => k > 1 ? `${why} ×${k}` : why).join(", ");
      const openKey = `agents-${agents[0].key}:fails`;
      const open = Boolean(stepOpen && deps.stepOpenAt(stepOpen, openKey));
      const label = unstarted === 1 ? nameOf(fails[0].trace) : `${unstarted} calls`;
      return (
        `<li class="chat-console-agent is-refused" data-spawn-fails="${deps.escapeHtml(openKey)}" role="button" tabindex="0" aria-expanded="${open}" title="Show why">` +
        `<span class="chat-console-branch" aria-hidden="true">└</span>` +
        `<span class="chat-console-agent-name"><span class="chat-console-agent-label">${deps.escapeHtml(label)}</span></span>` +
        `<span class="chat-console-agent-type"></span>` +
        `<span class="chat-console-agent-stats is-reason"><span class="chat-console-agent-reason">${deps.escapeHtml(deps.ccClip(summary, 90))}</span></span>` +
        `<span class="chat-console-agent-clock"><span class="chat-console-agent-outcome is-error">failed</span></span></li>` +
        fails.map(({ trace }) => `<li class="chat-console-agent-why"><b>${deps.escapeHtml(nameOf(trace))}</b> ${deps.escapeHtml(whyOf(trace))}</li>`).join("")
      );
    })() : "");
    const openFails = unstarted && stepOpen && deps.stepOpenAt(stepOpen, `agents-${agents[0].key}:fails`);
    const state = running ? `is-running${failed ? " is-errored" : ""}` : failed ? "is-error" : stopped ? "is-interrupted" : "is-done";
    return (
      `<li class="chat-step is-console-group is-console-agents ${state}" data-step="agents-${deps.escapeHtml(agents[0].key)}">` +
      `<span class="chat-step-node" aria-hidden="true"></span>` +
      `<div class="chat-step-main"><div class="chat-step-head"><span class="chat-step-label">${head}</span></div>` +
      `<ul class="chat-console-agent-tree${openFails ? " is-fails-open" : ""}">${items}</ul></div></li>`
    );
  }

function ccTurnVerb(msg) {
    const key = String((msg && msg.id) || "");
    if (!key) return "Worked";
    let hash = 0;
    for (let i = 0; i < key.length; i += 1) hash = (Math.imul(hash, 31) + key.charCodeAt(i)) | 0;
    return CC_TURN_VERBS[(hash >>> 0) % CC_TURN_VERBS.length];
  }

function ccDoneAt(stamp) {
    const when = new Date(stamp || "");
    if (!stamp || Number.isNaN(when.getTime())) return "";
    const time = when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }).replace(/\s+([AP]M)$/i, "\u00a0$1");
    const days = window.fuseTime.dayNumber(Date.now()) - window.fuseTime.dayNumber(when);
    if (days === 0) return time;
    if (days > 0 && days < 7) return `${when.toLocaleDateString([], { weekday: "long" })} ${time}`;
    return `${when.toLocaleDateString([], { weekday: "long", month: "short", day: "numeric" })}, ${time}`;
  }

function ccStillRunningText() {
    try { return ccStillRunningCount(); } catch { return ""; }
  }

function ccStillRunningCount() {
    const running = (deps.jobsRows || []).filter((job) => ["running", "queued", "cancelling"].includes(String(job.state || job.status || "")));
    const monitors = running.filter((job) => job.kind === "monitor").length;
    const shells = running.length - monitors;
    const agents = (deps.agentsRows || []).filter((row) => deps.agentLive(row.status)).length;
    const parts = [];
    if (shells) parts.push(shells === 1 ? "1 shell" : `${shells} shells`);
    if (monitors) parts.push(monitors === 1 ? "1 monitor" : `${monitors} monitors`);
    if (agents) parts.push(agents === 1 ? "1 local agent" : `${agents} local agents`);
    if (parts.length > 1) {
      const total = shells + monitors + agents;
      return `${total} background tasks`;
    }
    return parts[0] || "";
  }

const CC_CALL_NAMES = {
    read_file: "Read", grep: "Search", glob: "Search", list_dir: "List", run_terminal_command: "Bash",
    search_replace: "Update", write_file: "Write", copy_file: "Copy", fetch_url: "Fetch", web_search: "Web Search",
    spawn_subagent: "Agent", monitor: "Monitor", get_command_output: "Wait", kill_command: "Stop Task",
    read_transcript: "Transcript",
  };

const CC_TURN_VERBS = ["Baked", "Brewed", "Churned", "Cogitated", "Cooked", "Crunched", "Sautéed", "Worked"];

  return { ccStartedOnly, ccCallClockHtml, ccCallName, ccCallSummary, ccCallKind, ccCountsText, ccAgentLastCall, ccCallLine, ccAgentProgressHtml, ccAgentType, ccAgentDoneText, consoleOnlyFold, ccInterruptedFold, ccFailure, ccInterruptedText, ccCleanBackgroundEnd, consoleMonitorEventHtml, consoleAgentNoticeHtml, consoleAutoStepsHtml, ccAgentsGroupHtml, ccTurnVerb, ccDoneAt, ccStillRunningText, ccStillRunningCount, CC_CALL_NAMES, CC_TURN_VERBS };
}
