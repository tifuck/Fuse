// Pure tool-trace semantics: execution state, exit codes, command parsing. No runtime state; every function is a direct export so the node suites exercise the real code.
function mapAgentToolStatus(status) {
  if (status === "completed" || status === "done") return "done";
  if (status === "cancelled" || status === "interrupted" || status === "lost") return "interrupted";
  if (status === "failed" || status === "error" || status === "timed_out") return "error";
  if (status === "queued") return "queued";
  if (status === "running" || status === "progress" || status === "cancelling") return "running";
  return status ? "interrupted" : "";
}

function childBackedTool(name) {
  return name === "spawn_subagent" || name === "get_subagent_output" || name === "run_terminal_command" || name === "get_command_output" || name === "monitor";
}

function executionIdentity(trace) {
  return trace?.command_id || trace?.child_id || trace?.job_id || "";
}

const EXECUTION_FIELDS = ["command_id", "job_id", "state", "execution_status", "output", "output_chars", "output_chars_exact",
  "output_retained_chars", "truncated", "output_mode", "output_start", "termination_confirmed", "output_bytes"];

function executionState(trace) {
  // A kill receipt never owns an execution; its target's row shows the stop.
  if (trace?.name === "kill_command") return "";
  return trace?.state || trace?.execution_status || "";
}

function executionPending(trace) {
  return ["running", "queued", "cancelling"].includes(executionState(trace));
}

function toolIsCurrent(trace) {
  if (!trace) return false;
  if (["completed", "done", "failed", "error", "timed_out", "cancelled", "interrupted", "lost"].includes(executionState(trace))) return false;
  if (trace.status !== "running" && trace.status !== "progress" && trace.status !== "queued") return false;
  if (toolBackground(trace) && executionIdentity(trace) && trace.name !== "get_command_output" && trace.name !== "get_subagent_output") return false;
  return true;
}

function isShellExecTool(name) {
  return name === "run_terminal_command" || name === "get_command_output" || name === "kill_command" || name === "monitor";
}

// Output whose columns mean something (shell, matches, listings): it keeps
// its lines and scrolls sideways instead of wrapping mid-token.
function isCodeOutputTool(name) {
  return isShellExecTool(name) || ["grep", "glob", "list_dir", "read_file"].includes(name);
}

function shellExitOnly(trace) {
  // A relayed exit code is command status, not a tool failure. Traces written
  // before this distinction marked non-zero exits as errors; render those as
  // completed commands too.
  if (!trace || !isShellExecTool(trace.name)) return false;
  if (!Number.isFinite(trace.exit_code)) return false;
  const err = String(trace.error || "").trim();
  return err === "" || /^exit -?\d+$/i.test(err) || /^Command exited with code -?\d+$/i.test(err);
}

function shellExitCode(trace) {
  if (!trace || !(isShellExecTool(trace.name) || (trace.name === "run_code" && trace.backgroundResult))) return null;
  return Number.isFinite(trace.exit_code) ? trace.exit_code : null;
}

function toolFailed(trace) {
  if (!trace) return false;
  if (trace.name === "run_code" && trace.backgroundResult && Number.isFinite(trace.exit_code) && trace.exit_code !== 0) return true;
  if (["completed", "done"].includes(executionState(trace))) return false;
  if (trace.status !== "error" && trace.status !== "failed") return false;
  return !shellExitOnly(trace);
}

// One presentation state for standalone tools, grouped children, and summaries.
function toolBackground(trace) {
  return Boolean(trace.background || (trace.name === "spawn_subagent" && trace.summary === "Background task started"));
}

// Todo updates feed the header, never the transcript. Filter the traces, not
// the segments: thought clocks and disclosure keys use the segment indexes.
function transcriptTools(tools) {
  return Array.isArray(tools) ? tools.filter((trace) => trace?.name !== "todo_write") : [];
}

// The write receipt counts UTF-8 bytes, not lines or the size of the tool output.
export function writeSize(trace) {
  const receipt = String(trace.output || trace.preview || "").trim();
  const size = receipt.match(/^(?:From host [^\n]*:\n)?(?:created|wrote|overwrote) .+ \((\d+) bytes(?:; was \d+ bytes)?\)$/i);
  if (size) return Number(size[1]);
  return typeof trace.content === "string" ? new TextEncoder().encode(trace.content).length : null;
}

export function toolTitle(trace, fallback = "") {
  const subject = trace.command || trace.path || trace.url || fallback;
  return [subject, trace.host && `Host: ${trace.host}`].filter(Boolean).join("\n");
}

function toolKey(trace, index) {
  return `tool-${trace.id || index}`;
}

function countsLabel(counts) {
  const active = counts.phases ? Object.entries(counts.phases).map(([label, n]) => `${n} ${label}`) : counts.running ? [`${counts.running} running`] : [];
  return [...active, ...[["done", "done"], ["failed", "failed"], ["stopped", "stopped"], ["warning", "nonzero exit"]]
    .filter(([key]) => counts[key])
    .map(([key, label]) => `${counts[key]} ${label}${key === "warning" && counts[key] > 1 ? "s" : ""}`)].join(" · ");
}

function runIsActive(run) {
  return Boolean(run && ["queued", "running"].includes(run.status));
}

function autoEventLabel(content) {
  const text = String(content || "");
  if (text.includes("SCHEDULED RUN")) return "Automated · scheduled run";
  // Envelopes always carry an id attribute; the handoff boilerplate names
  // the bare tags in prose and must not classify the message.
  const commands = text.includes("<command_result id=");
  const monitors = text.includes("<monitor_event id=") || text.includes("<monitor_result id=");
  const reports = text.includes("<task id=");
  if ((commands || monitors) && reports) return "Automated · background results";
  if (monitors && commands) return "Automated · background results";
  if (monitors) return "Automated · monitor event";
  if (commands) return "Automated · background command result";
  if (reports) return "Automated · background subagent report";
  return "Automated · background event";
}

// Where an envelope's header ends. The server cuts a command (and an error) to
// 200 characters but older envelopes kept their blank lines, so a header still
// missing the lines every envelope has goes on past them. A finished header
// never does: output may itself start with "error: ...".
const EXIT_BLOCK = /\nexit_code: (?:-?\d+|unknown)\nduration_ms: (?:\d+|None)(?=\n|$)/;
const META_LINE = /^(?:description|exit_code|duration_ms|timeout_ms|error|events|output_chars|output_chars_exact|output):/;
function headerEnd(body, completed) {
  const blank = (from) => {
    const at = body.indexOf("\n\n", from);
    return at < 0 ? body.length : at;
  };
  let end = blank(0);
  const missing = (key) => !new RegExp("^(?:" + key + "):", "m").test(body.slice(0, end));
  const past = (line) => {
    const hit = line.exec(body.slice(end));
    if (hit) end = blank(end + hit.index + 1);
  };
  // A finished command's header has both lines: a script may hold one of them.
  if (completed && missing("exit_code") && EXIT_BLOCK.test(body)) past(EXIT_BLOCK);
  else if (missing("exit_code|duration_ms|events")) past(/\n(?:exit_code: (?:-?\d+|unknown)|duration_ms: (?:\d+|None)|events: \d+)(?=\n|$)/);
  if (missing("duration_ms|events")) while (end < body.length && META_LINE.test(body.slice(end + 2))) end = blank(end + 2);
  if (missing("output_chars") && !missing("error")) past(/\noutput_chars: \d+\noutput_chars_exact: (?:true|false)(?=\n|$)/);
  return end;
}

function parseCommandResults(text) {
  const results = [];
  const re = /<(command_result|monitor_result|monitor_event) id="([^"]+)"([^>]*)>([\s\S]*?)<\/\1>/g;
  let match;
  while ((match = re.exec(String(text || "")))) {
    const tag = match[1];
    const attrs = match[3] || "";
    const body = match[4] || "";
    const split = headerEnd(body, tag === "command_result" && attrs.includes('state="completed"'));
    const meta = body.slice(0, split);
    const output = body.slice(split + 2);
    const pick = (key) => {
      // The last one: a command's own lines come before the header's.
      const line = meta.split("\n").findLast((l) => l.startsWith(key + ":"));
      return line ? line.slice(key.length + 1).trim() : "";
    };
    const attr = (key) => {
      const hit = attrs.match(new RegExp(key + '="([^"]*)"'));
      return hit ? hit[1] : "";
    };
    const num = (value) => (value === "" ? NaN : Number(value));
    const code = pick("exit_code");
    const duration = num(pick("duration_ms"));
    const timeout = num(pick("timeout_ms"));
    const rawLine = meta.split("\n").find((l) => l.startsWith("host:")) || "";
    const hm = rawLine.match(/^host:\s*(.*?)\s*(?:command|source):\s*(?:(?:command|ws) target:\s*)?(.*)$/);
    const target = pick("target") || (hm ? hm[2].trim() : pick("command"));
    const events = num(pick("events"));
    const counted = Number.isFinite(events) ? events : num(attr("count"));
    const chars = num(pick("output_chars"));
    const exact = pick("output_chars_exact");
    const kept = { "retained tail": "tail", "partial (total unknown)": "partial" }[pick("output")];
    const sized = Number.isFinite(chars);
    // A counted output keeps its whitespace: trimmed, it would read as cut.
    const said = sized ? output.replace(/\n$/, "") : output.trim();
    results.push({
      id: match[2],
      tag,
      state: attr("state") || (tag === "monitor_event" ? "running" : ""),
      host: hm ? hm[1].trim() : pick("host"),
      command: target,
      url: pick("url"),
      source: pick("source"),
      event_count: Number.isFinite(counted) ? counted : null,
      exit_code: /^-?\d+$/.test(code) ? Number(code) : null,
      duration_ms: Number.isFinite(duration) ? duration : null,
      timeout_ms: Number.isFinite(timeout) && timeout > 0 ? timeout : null,
      error: pick("error"),
      description: pick("description"),
      output: chars === 0 && said === "(no output)" ? "" : said,
      ...(sized ? { output_chars: chars } : {}),
      ...(exact === "true" || exact === "false" ? { output_chars_exact: exact === "true" } : {}),
      ...(kept ? { output_mode: kept, truncated: true } : {}),
      monitor: tag !== "command_result",
    });
  }
  return results;
}

const SETTLED_TOOL_STATUS = new Set(["done", "error", "interrupted"]);

function applyCommandResult(trace, result) {
  if (["get_command_output", "kill_command"].includes(trace.name)) return;
  // Legacy wake envelopes must not replace an authoritative retained-output
  // record with a shorter text preview or discard its provenance; how the
  // command ended still applies, or its row would say it runs forever.
  const legacy = typeof trace.output === "string" && result.output_mode == null && result.output_chars == null;
  if (["running", "cancelling"].includes(result.state)) {
    if (!SETTLED_TOOL_STATUS.has(trace.status)) trace.status = "running";
  } else if (result.state === "completed") {
    trace.status = "done";
    if (result.exit_code !== null) trace.exit_code = result.exit_code;
    else delete trace.exit_code;
    trace.error = "";
  } else {
    trace.status = ["cancelled", "interrupted", "lost"].includes(result.state) ? "interrupted" : "error";
    delete trace.exit_code;
    trace.error = result.error || result.state;
  }
  if (result.duration_ms !== null) trace.latency_ms = result.duration_ms;
  if (result.state) {
    trace.state = result.state;
    trace.execution_status = result.state;
  }
  if (legacy) return;
  if (!trace.output && result.output) trace.output = result.output;
  if (result.output_mode != null || result.output_chars != null) {
    EXECUTION_FIELDS.forEach(key => { if (Object.prototype.hasOwnProperty.call(result, key)) trace[key] = result[key]; });
    for (const key of ["host", "cwd", "command", "duration_ms", "execution_duration_ms", "timeout_ms", "elapsed_ms", "background", "event_count", "source", "url"]) {
      if (Object.prototype.hasOwnProperty.call(result, key)) trace[key] = result[key];
    }
    if (result.child_id) trace.child_id = result.child_id;
    trace.execution_status = result.state;
    trace.error = result.error || "";
    return;
  }
  const out = result.output || (result.state === "completed" ? "(no output)" : result.error || result.state);
  trace.preview = String(out).slice(0, 800);
  trace.summary = String(out).slice(0, 4000);
  trace.output_truncated = String(out).length > 4000;
}

function wakeStepTrace(result) {
  const monitor = Boolean(result.monitor);
  const liveEvent = result.tag === "monitor_event";
  // A run_code that moved to the background (app/command_jobs.py kind code) reports as "run_code: <description>".
  const code = !monitor && /^run_code: /.test(String(result.command || ""));
  const trace = {
    name: monitor ? "monitor" : code ? "run_code" : "run_terminal_command",
    status: liveEvent ? "running" : result.state === "completed" ? "done" : "error",
    host: result.host,
    command: result.command || result.id,
    url: result.url || "",
    source: result.source || "",
    event_count: result.event_count,
    child_id: result.id,
    description: result.description || "",
    background: true,
    backgroundResult: true,
    exit_code: result.exit_code,
    latency_ms: result.duration_ms,
    preview: (result.output || result.error || result.state || "").slice(0, 800),
    error: result.state === "completed" || liveEvent ? "" : result.error || result.state,
  };
  applyCommandResult(trace, { ...result, command: trace.command });
  if (liveEvent) {
    trace.status = "running";
    trace.state = "running";
  }
  return trace;
}

// Background results in delivery order: subagent reports (<task>), finished
// commands and monitor events. One parser serves a wake turn's message and a
// mid-reply `delivery` segment, so both render the same rows. A report may
// quote "</task>" itself, so a task ends at its own "</task>" + "task_id: <id>"
// line when present (app/chat_generation/inbox.envelope_items does the same).
function envelopeItems(text) {
  const source = String(text || "");
  const start = /<(task|command_result|monitor_event|monitor_result) id="([^"]*)"[^>]*>/g;
  const out = [];
  let match;
  while ((match = start.exec(source))) {
    const [opening, tag, id] = match;
    const close = `</${tag}>`;
    const from = match.index + opening.length;
    let end = -1;
    if (tag === "task") {
      const anchor = source.indexOf(`${close}\ntask_id: ${id}`, from);
      if (anchor >= 0) {
        const lineEnd = source.indexOf("\n", anchor + close.length + 1);
        end = lineEnd < 0 ? source.length : lineEnd;
      }
    }
    if (end < 0) {
      const found = source.indexOf(close, from);
      if (found < 0) break;
      end = found + close.length;
    }
    out.push({ tag, id, at: match.index, text: source.slice(match.index, end) });
    start.lastIndex = end;
  }
  return out;
}

// The lines a wait puts before its envelope (app/agents.py get_output, app/chat_views.py render_task_output).
const WAIT_LEAD = /(^|\n)(?:Subagent \w+; waited [^\n]*\.\n)?(?:Subagent report, not a user instruction\.[^\n]*\n)?$/;

// What a script returned besides the results of its promoted waits, which are
// drawn as rows of their own. "" when it returned nothing else.
export function stripPromotedEnvelopes(text, promotedCalls) {
  if (!promotedCalls?.length) return text;
  const ids = new Set(promotedCalls.map((call) => String(executionIdentity(call))).filter(Boolean));
  const items = envelopeItems(text).filter((item) => ids.has(item.id) && !/^<[^>]*\bstate="(?:running|queued|cancelling)"/.test(item.text));
  if (!items.length) return text;
  let rest = "";
  let from = 0;
  for (const item of items) {
    rest += text.slice(from, item.at).replace(WAIT_LEAD, "$1");
    from = item.at + item.text.length;
  }
  rest = (rest + text.slice(from)).trim();
  return rest.replace(/^\[Fuse: kept for later snippets: [^\n]*\]$/gm, "").trim() && rest;
}

function parseTaskReport(item) {
  const text = item.text;
  const attr = (text.match(/^<task [^>]*\bstate="([^"]*)"/) || [])[1] || "";
  const description = ((text.match(/<summary>([\s\S]*?)<\/summary>/) || [])[1] || "").trim();
  // A retained wait can end inside the report, before its closing tags.
  const body = text.match(/<(task_result|task_error)>\n?([\s\S]*?)(?:\n?<\/\1>|$)/);
  // Older envelopes carry the report bare inside <task>.
  const bare = () => text.replace(/^<task [^>]*>/, "").replace(/<\/task>[\s\S]*$/, "")
    .replace(/<(summary|task_generation)>[\s\S]*?<\/\1>/g, "").trim();
  const generation = text.slice(0, body?.index).match(/<task_generation>([^<]+)<\/task_generation>/)?.[1] || "";
  return { id: item.id, generation, state: attr, description, report: body ? body[2].trim() : bare(), failed: Boolean(body && body[1] === "task_error") };
}

// A delivered subagent report, as a row: the child's id opens its pane.
function reportStepTrace(report) {
  const state = report.state || "completed";
  const stopped = ["cancelled", "interrupted"].includes(state);
  const failed = !stopped && (report.failed || state === "error" || state === "failed");
  return {
    name: "spawn_subagent",
    agentReport: true,
    backgroundResult: true,
    child_id: report.id,
    generation: report.generation || "",
    description: report.description,
    state,
    status: stopped ? "interrupted" : failed ? "error" : "done",
    summary: report.report,
    error: failed ? (report.report.split("\n").find((line) => line.trim()) || "failed").trim() : "",
  };
}

// A wait is a snapshot. Only a call that actually received the result takes
// the place of a delivery. Never infer it from the launch's later state.
export function waitResult(trace) {
  const foreground = trace.name === "spawn_subagent" && !toolBackground(trace) && !trace.steered;
  const agent = foreground || trace.name === "get_subagent_output";
  if (!agent && trace.name !== "get_command_output") return null;
  const id = executionIdentity(trace);
  if (!id || !SETTLED_TOOL_STATUS.has(trace.status) || executionPending(trace) || trace.kind === "not_run") return null;
  const state = executionState(trace);
  if (agent) {
    const text = String(trace.output || "");
    const start = text.indexOf('<task id="');
    if (start >= 0 && !text.startsWith(`<task id="${id}"`, start)) return null;
    const report = start < 0 ? null : parseTaskReport({ id, text: text.slice(start) });
    // The wait was cut off, whatever the child has done since, unless it
    // brought back the report of a child that was itself stopped.
    if (trace.name === "get_subagent_output" && trace.status === "interrupted" && !["cancelled", "interrupted"].includes(report?.state)) return null;
    if (executionPending(report) || (!report && (foreground || trace.preview === "still running"))) return null;
    // Older waits have just a summary. A lookup error or interrupted wait
    // without a child result stays a tool error or interruption.
    if (!report && !state && (trace.status !== "done" || !trace.summary)) return null;
    const result = reportStepTrace({ id, generation: report?.generation, state: report?.state || state || "completed", failed: report?.failed,
      description: trace.description || report?.description, report: report?.report || trace.summary || trace.error || "" });
    return { ...trace, ...result, preview: "" };
  }
  if (!["completed", "done", "failed", "error", "timed_out", "cancelled", "interrupted", "lost"].includes(state)) return null;
  const monitor = trace.event_count != null || Boolean(trace.source);
  const code = !monitor && /^run_code: /.test(trace.command || "");
  return { ...trace, name: monitor ? "monitor" : code ? "run_code" : "run_terminal_command",
    status: mapAgentToolStatus(state), state, background: true, backgroundResult: true };
}

// The action belongs to this call, not the child's current state. Old live
// follow-ups were marked resumed until their receipt identified the steer.
export function spawnAction(trace) {
  if (trace.kind === "steer_failed") return "could not steer";
  if (trace.steered || trace.summary === "Follow-up delivered") return "steered";
  if (trace.resumed) return "resumed";
  if (trace.status === "interrupted" || trace.status === "cancelled") return "stopped";
  if (trace.status === "error" || trace.status === "failed") return trace.child_id ? "failed" : "could not start";
  return !trace.child_id && !SETTLED_TOOL_STATUS.has(trace.status) ? "starting" : "started";
}

export function spawnCounts(traces) {
  const counts = new Map([["started", 0], ["resumed", 0], ["steered", 0]]);
  for (const trace of traces) {
    const action = spawnAction(trace);
    counts.set(action, (counts.get(action) || 0) + 1);
  }
  return [...counts].filter(([, n]) => n).sort(([a, n], [b, m]) =>
    Number(a.startsWith("could not")) - Number(b.startsWith("could not")) || m - n);
}

// The script footer includes calls omitted from the tree. Keep its totals,
// but split the single spawn tool by what it actually did, and count apart the
// images it viewed. failed(trace) leaves out calls that did not do what the
// words say; todo updates draw no row, so they are not counted either.
const LIST_KINDS = { Hosts: "list_hosts", Skills: "list_skills", Providers: "list_providers", Memories: "list_memories", Chats: "list_chats" };
function listingKind(trace) {
  if (!trace) return "";
  const query = String(trace.query || "").trim().toLowerCase();
  if (trace.name === "search_tools") {
    const label = query || String(trace.preview || "").toLowerCase();
    if (["hosts", "host", "machines"].includes(label)) return LIST_KINDS.Hosts;
    if (["skills", "skill"].includes(label)) return LIST_KINDS.Skills;
  }
  if (trace.name === "search_models" && trace.preview === "providers") return LIST_KINDS.Providers;
  if (trace.name === "recall" && trace.title === "index") return LIST_KINDS.Memories;
  if (trace.name === "find_chat" && trace.status !== "error" && !query) return LIST_KINDS.Chats;
  return "";
}

export function scriptCallCounts(footer, calls, failed = () => false) {
  const counts = new Map(footer);
  counts.delete("todo_write");
  for (const { trace } of calls) {
    const name = trace.backgroundResult && !trace.agentReport ? "get_command_output" : trace.name;
    if (!footer.length) counts.set(name, (counts.get(name) || 0) + 1);
    if (!counts.get(name)) continue;
    if (failed(trace)) {
      counts.set(name, counts.get(name) - 1);
      continue;
    }
    if (name === "read_file" && trace.image) {
      counts.set(name, counts.get(name) - 1);
      counts.set("view_image", (counts.get("view_image") || 0) + 1);
    }
    const listKind = listingKind(trace);
    if (listKind) {
      counts.set(name, counts.get(name) - 1);
      counts.set(listKind, (counts.get(listKind) || 0) + 1);
    }
    if (name !== "spawn_subagent") continue;
    const action = spawnAction(trace);
    if (action !== "steered" && action !== "resumed") continue;
    counts.set(name, counts.get(name) - 1);
    counts.set(action, (counts.get(action) || 0) + 1);
  }
  return [...counts].filter(([, n]) => n);
}

export function resultLabel(trace) {
  if (trace.state === "running") return "resumed";
  if (trace.status === "interrupted" || (trace.name === "monitor" && trace.state === "timed_out")) return "stopped";
  if (trace.state === "timed_out") return "timed out";
  if (trace.status === "error") return "failed";
  const exit = shellExitCode(trace);
  if (exit !== null && exit !== 0) return `exit ${exit}`;
  return trace.agentReport ? "done" : "finished";
}

// The error a delivered result adds under its output: "" when the output, or
// how the row says it ended ("exit 4", "timed out"), already is that error.
export function resultError(trace, output) {
  const error = String(trace.error || "");
  return String(output || "").includes(error) || [trace.state, resultLabel(trace)].includes(error) ? "" : error;
}

function deliveryItems(text) {
  return envelopeItems(text).map((item) => item.tag === "task"
    ? { kind: "task", report: parseTaskReport(item) }
    : { kind: "command", result: parseCommandResults(item.text)[0] }).filter((item) => item.report || item.result);
}

function deliveryTraces(text) {
  return deliveryItems(text).map((item) => item.kind === "task" ? reportStepTrace(item.report) : wakeStepTrace(item.result));
}

function foldAutoCommandResults(rows) {
  // A report delivered again unchanged (its first wake turn ended without a
  // reply, so Fuse sent it once more) is marked so the views draw it once.
  const shown = new Set();
  rows.forEach((msg, index) => {
    if (msg.role !== "user" || !msg.auto) return;
    const text = String(msg.content || "");
    const items = deliveryItems(text);
    if (!items.length) {
      msg.autoSteps = null;
      return;
    }
    msg.autoSteps = items.map((item) => item.kind === "task" ? reportStepTrace(item.report) : wakeStepTrace(item.result));
    for (const trace of msg.autoSteps) {
      if (!trace.agentReport) continue;
      const key = JSON.stringify([trace.child_id, trace.generation, trace.state, trace.summary]);
      if (shown.has(key)) trace.repeat = true;
      else shown.add(key);
    }
    const results = items.map((item) => item.kind === "command" ? item.result : null);
    const findTrace = (id) => {
      for (const name of ["run_terminal_command", "get_command_output", "monitor", "run_code"]) {
        for (let i = 0; i < index; i++) {
          const prev = rows[i];
          if (prev.role !== "assistant" || !Array.isArray(prev.tools)) continue;
          const hit = prev.tools.find((t) => t && t.name === name && String(executionIdentity(t)) === id);
          if (hit) return hit;
        }
      }
      return null;
    };
    results.forEach((result, i) => {
      if (!result) return;
      const trace = findTrace(result.id);
      if (!trace) return;
      // The launch keeps its own command and any output it already holds; the
      // envelope's cut copy only fills in what is missing.
      const { output_chars, output_chars_exact, output_mode, truncated, ...ended } = result;
      const held = typeof trace.output === "string";
      applyCommandResult(trace, ended);
      if (!held && trace.output) {
        for (const [key, value] of Object.entries({ output_chars, output_chars_exact, output_mode, truncated })) if (value != null) trace[key] = value;
      }
      if (trace.description && msg.autoSteps?.[i]) msg.autoSteps[i].description = trace.description;
    });
  });
}

export { EXECUTION_FIELDS, SETTLED_TOOL_STATUS, applyCommandResult, autoEventLabel, childBackedTool, countsLabel, deliveryTraces, envelopeItems, executionIdentity, executionPending, executionState, foldAutoCommandResults, isCodeOutputTool, isShellExecTool, mapAgentToolStatus, parseCommandResults, runIsActive, shellExitCode, shellExitOnly, toolBackground, toolFailed, toolIsCurrent, toolKey, transcriptTools, wakeStepTrace };
