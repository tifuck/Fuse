import { transcriptTools } from '../../chat/traces/semantics.js';

// call-progress presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
function ccCallClockHtml(trace, presentation) {
    const name = trace && trace.name;
    if (!name || deps.isSearchTool(name) || name === "spawn_subagent") return "";
    // A background launch returns at once; its clock runs only while its
    // process does. (A Wait on it is flagged background too and keeps its own.)
    if (name === "run_terminal_command" && deps.toolBackground(trace) && !presentation.running) return "";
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
    const ms = Number(name === "run_terminal_command"
      ? trace.execution_duration_ms ?? trace.call_duration_ms ?? trace.duration_ms
      : name === "get_command_output" ? trace.call_duration_ms : trace.call_duration_ms ?? trace.duration_ms);
    // humanMs, like the opened box's footer, so the two never disagree ("2s" over "2.4s").
    return Number.isFinite(ms) && ms >= 2000 ? `<span class="chat-console-took"><span class="dk-sep"> · </span>${deps.escapeHtml(deps.humanMs(ms))}</span>` : "";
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
    const items = transcriptTools(recent);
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
    const arg = item.name === "run_terminal_command" ? deps.ccClip(deps.ccFlat(item.description || item.command), 80) : ccCallSummary(item);
    return arg ? `${name}(${arg})` : name;
  }

function ccAgentProgressHtml(trace) {
    const items = transcriptTools(trace.agent_recent);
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

// What a spawn says on its row: started or resumed, and on which provider
// and model. How the child is doing shows in the agents strip, not here.
function ccSpawnModel(trace) {
    const model = deps.agentModelParts(trace);
    return model ? [model.provider, model.name].filter(Boolean).join(" · ") : "";
  }

function ccSpawnLine(trace) {
    const model = ccSpawnModel(trace);
    return `${trace.resumed ? "Resumed" : "Spawned"}${model ? ` on ${model}` : ""}`;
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
    return parts.length ? `Done (${parts.join(" · ")})` : "Done";
  }

function consoleOnlyFold(trace, presentation, verbose) {
    const { running, failed, interrupted } = presentation;
    const name = trace && trace.name;
    if (interrupted && !running) return ccInterruptedFold(trace, name === "run_terminal_command");
    // Wait (Fuse's get_command_output) blocks on a background command; a terminal
    // agent has no such call, so it reads as what it does.
    if (name === "get_command_output" && running) return { status: "Waiting for output…", preview: "", full: "" };
    if (running && !deps.toolBackground(trace) && deps.ccLiveText(trace)) {
      // The header says what it is doing. The command goes under it only
      // when a description took its place, with no clock of its own.
      const hint = name === "run_terminal_command" && deps.ccFlat(trace.description) ? deps.ccShellHint(trace) : "";
      if (!hint) return { status: "", preview: "", full: "" };
      // The command's own output, not a count of it: the last few lines, the
      // newest last, with the deadline at the end of the last one. A long last
      // line is cut short so the deadline stays on it.
      const out = typeof trace.output === "string" ? deps.cleanToolOutput(trace, trace.output).replace(/\s+$/, "") : "";
      const tail = out ? out.split("\n").slice(-4).map((line) => deps.ccClip(deps.ccFlat(line), 200)) : [];
      const note = deps.ccTimeoutNote(trace);
      const rows = [...hint.split("\n"), ...tail];
      const html = rows.map((line, i) => `<div class="chat-console-dim">${deps.escapeHtml(line)}${i === rows.length - 1 && note ? ` <span class="chat-console-timeout">${deps.escapeHtml(note)}</span>` : ""}</div>`).join("");
      return { status: "", preview: `<div class="chat-console-progress">${html}</div>`, full: "" };
    }
    if (name === "spawn_subagent") {
      // Failed here means refused: no child exists (rowPresentation).
      if (failed) return deps.ccErrorFold(String(trace.error || trace.summary || "Subagent failed").split("\n"));
      return { status: ccSpawnLine(trace), preview: "", full: "" };
    }
    if (name === "run_terminal_command") {
      if (deps.toolBackground(trace) && !(trace.backgroundResult && (failed || presentation.warning))) {
        if (running && !["interrupted", "cancelled"].includes(trace.status)) return { status: "Running in the background", preview: "", full: "", keep: true };
        if (["interrupted", "cancelled"].includes(trace.status)) return { ...ccInterruptedFold(trace, true), keep: true };
        // Ended: say how, not what the launch said. (Interrupted is above.)
        const out = deps.consoleDetailHtml(trace, false, false);
        const exit = deps.shellExitCode(trace);
        const status = failed ? (deps.executionState(trace) === "timed_out" ? "Timed out in the background" : "Failed in the background")
          : `Ran in the background${exit !== null && exit !== 0 ? ` · exit code ${exit}` : ""}`;
        const body = typeof trace.output === "string" ? deps.cleanToolOutput(trace, trace.output).replace(/\s+$/, "") : "";
        const shown = body ? deps.consoleTailHtml(body.split("\n"), 4).html : "";
        return { status, preview: shown, full: deps.consoleSameText(out, "") ? "" : out, keep: true };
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
      const note = deps.consoleTruncationNote(trace);
      if (empty) return { status: meaning.message || (note ? "" : "(No output)"), preview: note, full: "", keep: Boolean(note) };
      const tail = deps.consoleTailHtml(lines);
      const body = tail.clipped ? deps.consoleDetailHtml(trace, false, false) + deps.consoleTruncationNote(trace, " is-full-note") : "";
      return {
        status: "",
        keep: Boolean(note),
        preview: tail.html + note,
        full: body,
      };
    }
    if (name === "read_file" && !running && !failed && !interrupted) {
      const body = deps.consoleFileBody(trace);
      if (body) { const note = deps.consoleTruncationNote(trace); return { status: deps.consoleResultLine(trace, presentation), preview: "", full: `<div class="chat-console-out is-file">${deps.fileBodyHtml(trace, body, 10)}</div>${note}`, keep: Boolean(note) }; }
    }
    if (name === "run_terminal_command" && trace.backgroundResult && !running) {
      const body = typeof trace.output === "string" ? deps.cleanToolOutput(trace, trace.output).replace(/\s+$/, "") : "";
      if (body) return { status: deps.consoleResultLine(trace, presentation), preview: deps.consoleTailHtml(body.split("\n"), 4, false).html, full: "", keep: true };
    }
    // copy_file: its error, then the receipt of which hosts took the file.
    if (failed && name === "copy_file" && !deps.ccNotRun(trace)) {
      const receipt = typeof trace.output === "string" ? deps.cleanToolOutput(trace, trace.output).replace(/\s+$/, "") : "";
      const error = String(trace.error || "failed").trim();
      return deps.ccErrorFold([error, ...(receipt && receipt !== error ? receipt.split("\n") : [])]);
    }
    if ((failed || (name === "get_command_output" && presentation.warning)) && name !== "run_terminal_command") {
      const failure = ccFailure(trace);
      if (name === "get_command_output") {
        const reason = failed ? failure.error : "Exit code " + deps.shellExitCode(trace);
        const output = failed ? failure.output : deps.cleanToolOutput(trace, trace.output || trace.preview || "").trimEnd();
        return deps.ccErrorFold([reason, ...(output ? output.split("\n") : [])], true);
      }
      return deps.ccErrorFold(failure.error.split("\n"));
    }
    return null;
  }

// An interrupted command's kept output, then why it stopped: the output came
// first, so the note under it reads as where the run ended.
function ccInterruptedFold(trace, shell) {
    const text = ccInterruptedText(trace);
    const kept = shell && typeof trace.output === "string" ? deps.cleanToolOutput(trace, trace.output).replace(/\s+$/, "") : "";
    if (!kept) return { status: text, preview: "", full: "", keep: false };
    const tail = deps.consoleTailHtml(kept.split("\n"));
    const note = (extra = "") => `<div class="chat-console-result-text is-stop-note${extra}">${deps.escapeHtml(text)}</div>`;
    return {
      status: "",
      preview: tail.html + note(),
      // The opened body repeats the reason under the whole output; folded,
      // only the preview's copy shows.
      full: tail.hidden > 0 ? deps.consoleDetailHtml(trace, false, false) + note(" is-full-note") : "",
      keep: true,
    };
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
    const raw = String((trace && (trace.error || trace.summary)) || "").trim();
    // A bare execution state ("timed_out") reads as words.
    const error = /^[a-z]+(?:_[a-z]+)+$/.test(raw) ? raw.charAt(0).toUpperCase() + raw.slice(1).replace(/_/g, " ") : raw;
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
    const head = "Interrupted";
    const error = String((trace && trace.error) || "").toLowerCase();
    const state = trace ? deps.executionState(trace) : "";
    if (/connector restarted/.test(error)) {
      return `${head} · ${trace.host ? `the connector on ${trace.host} restarted` : "the connector restarted"}`;
    }
    if (/connection lost/.test(error)) {
      return `${head} · ${trace.host ? `${trace.host} lost its connection` : "the connection was lost"}`;
    }
    if (/\b(agent|connector|host) is offline\b|went offline|disconnected/.test(error)) {
      return `${head} · ${trace.host ? `${trace.host} went offline` : "the host went offline"}`;
    }
    if (state === "cancelled" || /cancel/.test(error) || (trace && trace.status === "cancelled")) {
      const how = /stopped by the user/.test(error) ? "stopped by user" : "stopped";
      return trace && trace.termination_confirmed === false && trace.name === "run_terminal_command"
        ? `${head} · ${how}; the process may still be running`
        : `${head} · ${how}`;
    }
    if (state === "lost") return `${head} · the result was lost`;
    return `${head} · the run ended before it finished`;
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
      const text = `New output: ${deps.escapeHtml(deps.ccFlat(first))}<span class="chat-console-dim"> · ${deps.escapeHtml(label)}</span>`;
      if (!rest) return row(`<span class="chat-console-notice-text">${text}</span>`, "");
      return row(
        `<div class="chat-step-head"><button type="button" class="chat-step-toggle chat-console-notice-text" data-step-toggle aria-expanded="false">${text}</button></div>`,
        `<div class="chat-console-hang is-event-more" data-step-toggle>${branch}<div class="chat-console-hang-body"><span class="chat-console-dim">… +${rest} ${rest === 1 ? "line" : "lines"}</span></div></div>` +
        `<div class="chat-step-reveal"><div class="chat-step-reveal-inner"><div class="chat-console-hang is-expanded">${branch}<div class="chat-console-hang-body">${stdout(lines)}</div></div></div></div>`
      );
    }
    const text = `New output from “${deps.escapeHtml(description)}”`;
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

// A delivered subagent report, worded as a terminal agent words its notification:
// Agent "<description>" finished / failed: <error> / was stopped. The first
// lines of the report sit under it; the rest opens in place, and the name
// opens the agent's pane.
function consoleAgentNoticeHtml(trace, key) {
    const label = deps.ccFlat(trace.description) || "subagent";
    // A resume notice (the user restarted the child) is not a report.
    const resumed = trace.state === "running";
    const stopped = trace.status === "interrupted";
    const failed = trace.status === "error";
    const head = resumed ? `Agent “${label}” was resumed`
      : stopped ? `Agent “${label}” was stopped`
      : failed ? `Agent “${label}” failed: ${deps.ccClip(deps.providerErrorLine(deps.ccFlat(trace.error)).replace(/^Subagent failed:\s*/i, "") || "Unknown error", 160)}`
      : `Agent “${label}” finished`;
    const tone = resumed ? "plain" : stopped ? "gold" : failed ? "red" : "green";
    const body = failed || resumed ? "" : String(trace.summary || "").replace(/\r\n?/g, "\n").replace(/^\s*\n|\s+$/g, "");
    const lines = body ? body.split("\n") : [];
    // The preview is the report's first lines of text; the whole report,
    // blank lines included, opens in place.
    const filled = lines.filter((line) => line.trim());
    const show = filled.length === 3 ? 3 : 2;
    const hidden = Math.max(0, filled.length - show);
    const branch = `<span class="chat-console-branch" aria-hidden="true">└</span>`;
    const text = (rows) => `<div class="chat-console-report">${rows.map((line) => `<div>${deps.escapeHtml(line) || " "}</div>`).join("")}</div>`;
    const open = trace.child_id
      ? `<button type="button" class="chat-step-open" data-open-agent="${deps.escapeHtml(trace.child_id)}" aria-label="Open subagent">Open<span class="chat-open-target">&nbsp;subagent ↗</span></button>`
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

// Finished background work: subagent reports share one card, drawn like the
// Activity pane's rows; each finished command or monitor is one line.
function dkLedgerTone(trace) {
    const state = deps.executionState(trace);
    if (trace.status === "interrupted" || ["cancelled", "interrupted", "lost"].includes(state) || (trace.name === "monitor" && state === "timed_out")) return "stopped";
    if (trace.status !== "done") return "failed";
    const exit = trace.agentReport ? null : deps.shellExitCode(trace);
    return exit === null || exit === 0 ? "done" : "failed";
  }

// A report's opening lines as one paragraph, with its inline code and bold.
function dkReportPreview(text) {
    const flat = String(text || "").split("\n").map((line) => line.trim().replace(/^(#+|[-*]|\d+\.)\s+/, ""))
      .filter((line) => line && !/^(-{3,}|\*{3,})$/.test(line)).slice(0, 4).join(" ");
    return deps.escapeHtml(deps.ccClip(flat, 400)).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
  }

function dkReportRowHtml(trace) {
    const tone = dkLedgerTone(trace);
    const name = deps.ccFlat(trace.description) || "Subagent";
    const sub = tone === "failed"
      ? deps.escapeHtml(deps.providerErrorLine(deps.ccFlat(trace.error)).replace(/^Subagent failed:\s*/i, ""))
      : dkReportPreview(trace.summary);
    const state = tone === "stopped" ? "Stopped" : tone === "failed" ? "Failed" : "";
    const open = trace.child_id
      ? `<button type="button" class="chat-step-open" data-open-agent="${deps.escapeHtml(trace.child_id)}" aria-label="Open subagent ${deps.escapeHtml(name)}">Open</button>` : "";
    return (
      `<li class="dk-report is-${tone}"><span class="dk-ledger-dot" aria-hidden="true"></span>` +
      `<div class="dk-report-text"><span class="dk-report-name">${deps.escapeHtml(name)}</span>${sub ? `<span class="dk-report-sub">${sub}</span>` : ""}</div>` +
      `<span class="dk-report-side">${state ? `<span class="dk-ledger-state">${state}</span>` : ""}${open}</span></li>`
    );
  }

function dkReportsHtml(traces) {
    return (
      `<li class="chat-step is-dk-reports"><div class="chat-step-main">` +
      `<ul class="dk-reports" role="list" aria-label="Subagent reports">${traces.map(dkReportRowHtml).join("")}</ul></div></li>`
    );
  }

function dkFinishLineHtml(trace, key, open) {
    const tone = dkLedgerTone(trace);
    const monitor = trace.name === "monitor";
    const name = deps.ccFlat(trace.description) || (monitor ? deps.ccFlat(trace.url) : deps.ccFlat(deps.displayCommand(trace))) || (monitor ? "Monitor" : "Command");
    const exit = deps.shellExitCode(trace);
    const took = Number(trace.latency_ms ?? trace.duration_ms);
    const verb = tone === "stopped" ? "stopped" : tone === "failed" ? "failed" : monitor ? "ended" : "finished";
    const side = tone === "failed" && exit !== null && exit !== 0 ? `Exit ${exit}`
      : tone === "done" && Number.isFinite(took) && took > 0 ? deps.ccDuration(Math.max(1000, took)) : "";
    const output = monitor || typeof trace.output !== "string" ? "" : deps.cleanToolOutput(trace, trace.output).replace(/\s+$/, "");
    const lines = output ? output.split("\n") : tone === "failed" && trace.error ? [trace.error] : [];
    const text = `<span class="dk-finish-dot" aria-hidden="true"></span><span class="dk-finish-name">${deps.escapeHtml(name)}</span>` +
      `<span class="dk-finish-verb">${verb}</span>${side ? `<span class="dk-finish-side">${side}</span>` : ""}`;
    if (!lines.length) {
      return `<li class="chat-step is-dk-finish is-${tone}"><div class="chat-step-main"><div class="chat-step-head"><span class="dk-finish-line">${text}</span></div></div></li>`;
    }
    return (
      `<li class="chat-step is-dk-finish is-${tone}" data-step="${deps.escapeHtml(key)}"><div class="chat-step-main">` +
      `<div class="chat-step-head"><button type="button" class="chat-step-toggle dk-finish-line" data-step-toggle aria-expanded="${open}">${text}</button></div>` +
      `<div class="chat-step-reveal${open ? " is-open" : ""}"><div class="chat-step-reveal-inner"><pre class="chat-console-out is-stdout">${deps.consoleTailHtml(lines, 12, false).html}</pre></div></div></div></li>`
    );
  }

// Result rows for background work handed to the main agent: a wake turn's
// message (msg.autoSteps) or a delivery segment inside a reply. Every
// delivery renders through here, so the same result always looks the same.
function consoleAutoStepsHtml(msg) {
    const traces = msg.autoSteps || [];
    const openMap = msg.stepOpen || {};
    const out = [];
    const reports = [];
    let at = -1;
    for (let i = 0; i < traces.length; i += 1) {
      const trace = traces[i];
      const key = "wake-" + (msg.id || "") + "-" + i;
      if (trace.repeat) continue;
      if (trace.agentReport) {
        if (at < 0) { at = out.length; out.push(""); }
        reports.push(trace);
        continue;
      }
      // Subagent calls show in the agents pane, not as rows here.
      if (["spawn_subagent", "get_subagent_output", "kill_subagent", "list_subagents"].includes(trace.name)) continue;
      if (trace.name === "monitor" && trace.backgroundResult && trace.status === "running") {
        out.push(consoleMonitorEventHtml(trace, key));
        continue;
      }
      if (trace.backgroundResult) {
        out.push(dkFinishLineHtml(trace, key, deps.stepOpenAt(openMap, key)));
        continue;
      }
      out.push(deps.toolStepHtml(trace, key, false, deps.stepOpenAt(openMap, key), openMap, { oneLine: true }));
    }
    if (reports.length) out[at] = dkReportsHtml(reports);
    return out.join("");
  }

function ccAgentsGroupHtml(agents, live, openMap) {
    const rows = agents.map(({ entry }) => {
      const trace = entry.trace;
      const presentation = deps.toolPresentation(trace, live);
      return { trace, presentation, background: deps.toolBackground(trace), type: ccAgentType(trace) };
    });
    const unresolved = rows.some((row) => row.presentation.running);
    const errored = rows.some((row) => row.presentation.failed);
    const allBackground = rows.every((row) => row.background);
    const sameType = rows.every((row) => row.type === rows[0].type);
    const typeLabel = sameType && rows[0].type !== "Agent" ? `${rows[0].type} agents` : "agents";
    const n = rows.length;
    const head = !unresolved
      ? (allBackground ? `<b>${n}</b> background agents launched` : `<b>${n}</b> ${deps.escapeHtml(typeLabel)} finished`)
      : `Running <b>${n}</b> ${deps.escapeHtml(typeLabel)}…`;
    const items = rows.map((row, index) => {
      const { trace, presentation, background } = row;
      const last = index === rows.length - 1;
      const description = deps.ccFlat(deps.agentSubject(trace) || trace.description || "");
      const label = sameType
        ? `<b>${deps.escapeHtml(description || row.type)}</b>`
        : `<b>${deps.escapeHtml(row.type)}</b>${description ? ` (${deps.escapeHtml(description)})` : ""}`;
      const resolvedBackground = background && !presentation.running;
      const uses = Number(trace.agent_tool_uses);
      const tokens = Number(trace.agent_tokens);
      // A running child shows its clock — its counts are still moving. A
      // settled one says so, so its bare name is never confused with a live
      // row: a background child's report comes with its wake, so its line
      // keeps just the state and how long it took.
      const base = Number(trace.agent_work_ms);
      const hasWork = Number.isFinite(base) && base >= 0;
      const liveClock = presentation.running && hasWork;
      // A rebuilt trace (persisted base, no snap) must never freeze at
      // data-since=0: render it ticking from this paint. The snap stays off
      // the trace so the next poll anchors the pair at server work_ms.
      const since = trace._workSnap || Date.now();
      const took = hasWork ? ` · ${deps.ccDuration(Math.max(1000, base))}` : "";
      // A settled child is one line: failed or stopped is said inline, and a
      // finished one's stats say it. Only a running child keeps a live line.
      const ended = presentation.failed ? " · failed" : presentation.interrupted ? " · stopped" : "";
      const stats = resolvedBackground
        ? ` · ${presentation.failed ? "failed" : presentation.interrupted ? "stopped" : "finished"}${presentation.failed || presentation.interrupted ? "" : took}`
        : liveClock
          ? ` · <span data-cc-clock="work" data-base="${Math.round(base)}" data-since="${since}">${deps.ccDuration(Math.max(1000, base))}</span>`
          : `${ended} · ${Number.isFinite(uses) ? uses : 0} ${uses === 1 ? "tool use" : "tool uses"}${Number.isFinite(tokens) && tokens > 0 ? ` · ${deps.ccTokens(tokens)} tokens` : ""}${presentation.running ? "" : took}`;
      const status = background ? "Running in the background" : ccAgentLastCall(trace.agent_recent) || "Initializing…";
      const sub = !presentation.running ? "" :
        `<div class="chat-console-agent-sub"><span class="chat-console-branch${last ? " is-blank" : ""}" aria-hidden="true">│</span><span class="chat-console-dim"><span aria-hidden="true">└ </span>${deps.escapeHtml(status)}</span></div>`;
      return (
        `<li class="chat-console-agent${presentation.running ? " is-running" : ""}${presentation.failed ? " is-error" : ""}" data-open-agent="${deps.escapeHtml(trace.child_id || "")}"${trace.child_id ? ' role="button" tabindex="0" title="Open subagent"' : ""}>` +
        `<div class="chat-console-agent-line"><span class="chat-console-branch" aria-hidden="true">${last ? "└─" : "├─"}</span>` +
        `<span class="chat-console-agent-name${presentation.running ? " is-dim" : ""}">${label}${stats}</span></div>${sub}</li>`
      );
    }).join("");
    const state = unresolved ? `is-running${errored ? " is-errored" : ""}` : errored ? "is-error" : "is-done";
    // The block starts open; its line folds the tree away.
    const key = `agents-${deps.executionIdentity(rows[0].trace)}`;
    const open = openMap?.[key] !== false;
    return (
      `<li class="chat-step is-console-group is-console-agents ${state}${open ? " is-console-expanded" : ""}" data-step="${deps.escapeHtml(key)}">` +
      `<span class="chat-step-node" aria-hidden="true"></span>` +
      `<div class="chat-step-main"><div class="chat-step-head"><button type="button" class="chat-step-toggle" data-step-toggle aria-expanded="${open}"><span class="chat-step-label">${head}</span></button></div>` +
      `<ul class="chat-console-agent-tree">${items}</ul></div></li>`
    );
  }

function ccDoneAt(stamp) {
    const when = new Date(stamp || "");
    if (!stamp || Number.isNaN(when.getTime())) return "";
    const time = when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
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

  return { ccCallClockHtml, ccSpawnLine, ccSpawnModel, ccCallName, ccCallSummary, ccCallKind, ccCountsText, ccAgentLastCall, ccCallLine, ccAgentProgressHtml, ccAgentType, ccAgentDoneText, consoleOnlyFold, ccInterruptedFold, ccFailure, ccInterruptedText, consoleMonitorEventHtml, consoleAgentNoticeHtml, consoleAutoStepsHtml, ccAgentsGroupHtml, ccDoneAt, ccStillRunningText, ccStillRunningCount, CC_CALL_NAMES };
}
