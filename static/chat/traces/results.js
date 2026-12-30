// What a finished call gave back, in one form for every view and for direct and
// scripted calls alike: a count or a measure ("11 hosts", "3 lines"), never the
// action again, and how a call ended as one lower-case word drawn in italics.
import { executionState, writeSize } from './semantics.js';

const parse = (text) => { try { return JSON.parse(String(text || "")); } catch (_) { return null; } };
const size = (value) => Array.isArray(value) ? value.length : NaN;
const count = (n, one, many = `${one}s`) => Number.isFinite(n) ? `${n} ${n === 1 ? one : many}` : "";

// A call that lists something is named by what it lists: Hosts(list).
export function listingName(trace) {
  if (!trace) return "";
  const query = String(trace.query || "").trim();
  if (trace.name === "search_tools") {
    const label = (query || String(trace.preview || "")).toLowerCase();
    if (["hosts", "host", "machines"].includes(label)) return "Hosts";
    if (["skills", "skill"].includes(label)) return "Skills";
    return label === "index" || trace.preview === "index" ? "Tools" : "";
  }
  if (trace.name === "list_subagents") return "Agents";
  if (trace.name === "search_models") return trace.preview === "providers" ? "Providers" : "";
  if (trace.name === "recall") return trace.title === "index" ? "Memories" : "";
  if (trace.name === "find_chat") return trace.status !== "error" && !query ? "Chats" : "";
  return "";
}

const AGENT_STATES = { completed: "finished", done: "finished", cancelled: "stopped", cancelling: "stopping", interrupted: "stopped", lost: "stopped", error: "failed" };
export const stateWord = (status) => AGENT_STATES[status] || String(status || "").replace(/_/g, " ");

// list_subagents' payload as rows: {"live": [...], "finished": [...]}, whose
// entries are objects, or bare ids when the list was too large to send whole
// (a bare live id is running; a bare finished one has no status). null when
// the output is not that payload; retained output cut mid-payload keeps its
// complete objects.
export function agentListRows(output) {
  const text = String(output || "").trim();
  const data = parse(text);
  if (data && typeof data === "object" && (Array.isArray(data.live) || Array.isArray(data.finished))) {
    const row = (item, live) => item && typeof item === "object" ? item : { id: String(item), status: live ? "running" : "" };
    return [...(data.live || []).map((item) => row(item, true)), ...(data.finished || []).map((item) => row(item, false))];
  }
  const salvaged = (text.match(/\{[^{}]*\}/g) || []).map(parse).filter((row) => row && row.id && row.status);
  return salvaged.length ? salvaged : null;
}

function catalogCount(trace) {
  const output = String(trace.output || "").trim();
  const listing = listingName(trace);
  if (listing === "Hosts") {
    const n = (output.match(/^- /gm) || []).length;
    return n || /^No\b/.test(output) ? count(n, "host") : "";
  }
  const data = parse(output);
  if (listing === "Skills") return count(size(data?.skills) + (Number(data?.omitted) || 0), "skill");
  if (listing === "Tools") return count(size(data?.index), "tool");
  if (trace.preview === "No matching helpers") return "0 tools";
  const loaded = data?.loaded || data?.already_loaded ? [...(data.loaded || []), ...(data.already_loaded || [])] : null;
  // The stored result can be cut; the preview names the same tools.
  const named = String(trace.preview || "").split(",").map((name) => name.trim()).filter(Boolean);
  const n = loaded?.length || size(data?.tools) || (named.every((name) => /^\w+$/.test(name)) ? named.length : NaN);
  return count(n, "tool");
}

function skillParts(trace) {
  const said = String(trace.summary || "").match(/^Loaded (\d+) of (\d+) skills\./);
  if (said) return { loaded: Number(said[1]), asked: Number(said[2]) };
  return { loaded: ["error", "interrupted"].includes(trace.status) ? 0 : 1, asked: 1 };
}

// Skills asked for by several calls: "5 skills", or "4 of 5 skills".
export function skillTally(traces) {
  const total = traces.map(skillParts).reduce((sum, part) => ({ loaded: sum.loaded + part.loaded, asked: sum.asked + part.asked }), { loaded: 0, asked: 0 });
  return total.loaded === total.asked ? count(total.asked, "skill") : `${total.loaded} of ${count(total.asked, "skill")}`;
}

function searchCount(trace, deps) {
  const body = String(trace.output ? deps.cleanToolOutput(trace, trace.output) : trace.preview || "").trim();
  // The server's empty results are parenthesised: "(no matches)" (grep, glob),
  // "(no matching files)" (grep files_with_matches).
  if (!body || /^\(?no (matches|matching files?|files?|entries)( found)?\)?\.?$/i.test(body)) return trace.name === "grep" ? "0 matches" : "0 files";
  const n = deps.consoleMatchCount(trace);
  if (trace.name !== "grep" || !/:\d+:/.test(body)) return count(n, "file");
  const files = new Set(body.split("\n").map((line) => (line.match(/^(.*?):\d+:/) || [])[1]).filter(Boolean)).size;
  return `${count(n, "line")}${files ? ` across ${count(files, "file")}` : ""}`;
}

// null: this call has no result of its own kind here, so the view words it.
export function resultText(trace, deps) {
  const name = trace?.name;
  const preview = String(trace?.preview || trace?.summary || "").replace(/\s+/g, " ").trim();
  if (name === "read_file") {
    const n = deps.consoleLineCount(trace);
    return n || /^\(.*\)$/.test(String(trace.output || "").trim()) ? count(n, "line") : "";
  }
  if (name === "list_dir") {
    const n = deps.consoleLineCount(trace);
    return count(/^\(?no entries\)?\.?$/i.test(preview) ? 0 : n, "entry", "entries");
  }
  if (name === "grep" || name === "glob") return searchCount(trace, deps);
  if (name === "web_search" || name === "search") {
    return count(Array.isArray(trace.results) ? trace.results.length : 0, "result");
  }
  if (name === "fetch_url" && Number.isFinite(trace.bytes)) {
    const code = Number(trace.http_status) || 200;
    return `${deps.ccBytes(trace.bytes)}${code >= 200 && code < 300 ? "" : ` (${code})`}`;
  }
  if (name === "copy_file") {
    const hosts = Array.isArray(trace.dests) ? trace.dests.filter((dest) => dest?.status === "done") : [].concat(trace.to_host || []);
    return count(hosts.length || 1, "host");
  }
  if (name === "write_file") {
    const bytes = writeSize(trace);
    return bytes == null ? "" : deps.ccBytes(bytes);
  }
  if (name === "search_tools") return catalogCount(trace);
  if (name === "search_models") {
    const data = parse(trace.output);
    if (listingName(trace)) return count(size(data?.providers), "provider");
    const named = preview.match(/^(\d+) models$/);
    return count(preview === "none" ? 0 : named ? Number(named[1]) : size(data?.models), "model");
  }
  if (name === "list_subagents") {
    const rows = agentListRows(trace.output);
    if (!rows) return preview === "No subagents" ? "0 agents" : "";
    if (!rows.length) return "0 agents";
    const states = new Map();
    for (const row of rows) states.set(stateWord(row.status) || "listed", (states.get(stateWord(row.status) || "listed") || 0) + 1);
    return [...states].map(([state, n]) => `${n} ${state}`).join(", ");
  }
  if (name === "load_skill") {
    if (trace.path) return "1 file";
    const { loaded, asked } = skillParts(trace);
    if (!/^Loaded \d+ of \d+ skills\./.test(String(trace.summary || ""))) return "1 skill";
    return loaded === asked ? count(asked, "skill") : `${loaded} of ${count(asked, "skill")}, ${asked - loaded} failed`;
  }
  if (name === "recall") {
    if (listingName(trace)) {
      const data = parse(trace.output);
      return count(data ? size(data.memories) : (String(trace.output || "").match(/^- /gm) || []).length, "memory", "memories");
    }
    return preview.replace(/^Recalled /, "");
  }
  if (name === "remember" || name === "forget") {
    const scope = preview.match(/\((\w+)\)$/);
    return scope ? `${scope[1]} memory` : "1 memory";
  }
  if (name === "read_transcript") {
    const range = preview.match(/messages (\d+)-(\d+) of \d+/);
    return range ? count(range[2] - range[1] + 1, "message") : "";
  }
  if (name === "search_chats") return preview.replace(/ matched$/, "");
  if (name === "read_result") return preview.replace(/^\S+ (\d+)-(\d+ of \d+)$/, "$1–$2");
  if (name === "propose_skill" || name === "propose_task") return "1 draft";
  if (["create_artifact", "update_artifact", "edit_artifact"].includes(name)) return trace.version != null ? `v${trace.version}` : "";
  if (name === "read_artifact") {
    const m = preview.match(/^(v\d+)\s*·\s*lines (\d+)-(\d+)/);
    return m ? `${m[1]} · ${count(Number(m[3]) - Number(m[2]) + 1, "line")}` : preview.replace(" · ", ", ");
  }
  if (name === "kill_command" || name === "kill_subagent") {
    // The header names the target; this says what the stop found.
    const already = preview.match(/^already (\w+)/);
    if (already) return `already ${stateWord(already[1])}`;
    return preview === "stop requested" ? preview : "stopped";
  }
  if (name === "monitor") {
    const n = Number(trace.event_count);
    const events = n > 0 ? `, ${count(n, "event")}` : "";
    return (["completed", "done"].includes(executionState(trace)) ? "finished" : "running…") + events;
  }
  return null;
}

// How a call ended or stands: always this vocabulary, italic, with stopped and
// failed in their own colour. What follows a comma is a count, not a state.
const STATE = /^(?:(?:already |was )?(?:still )?(?:starting|started|resumed|steered|queued|running|waiting|stopping|stop requested|stopped|finished|failed|timed out)(?=$|[…, :(])|moved to background|in background|not run$|exit -?\d+$)[^,]*/;
const FAILED = /^(?:failed|timed out|not run$|exit )/;
const UNIT = "(?:KB|MB|GB|bytes?|lines?|entry|entries|files?|matche?s?|results?|hosts?|skills?|tools?|models?|providers?|memory|memories|chats?|projects?|messages?|agents?|events?|queued|running|finished|stopped|failed|not)";
const MEASURE = new RegExp(`^\\d[\\d.,]* (?:of \\d+ )?${UNIT}\\b`);
const NUMBER = new RegExp(`(^|[ ,])(\\d[\\d.,]*)(?= (?:of \\d|${UNIT}\\b))`, "g");

export const isState = (text) => STATE.test(String(text || ""));

export function resultHtml(text, escapeHtml) {
  const said = String(text || "");
  const bold = (part) => escapeHtml(part).replace(NUMBER, "$1<b>$2</b>")
    .replace(/<b>(\d+)<\/b> failed\b/g, '<span class="chat-state is-failed">$1 failed</span>');
  const state = (said.match(STATE) || [""])[0];
  if (!state) return MEASURE.test(said) ? bold(said) : escapeHtml(said);
  const tone = FAILED.test(state) ? " is-failed" : state.startsWith("stopped") ? " is-stopped" : "";
  return `<span class="chat-state${tone}">${escapeHtml(state)}</span>${bold(said.slice(state.length))}`;
}

// What a call's row opens to, without what its line already says (a draft's
// name, a search's tally, a subagent's task) and without a preview that only
// starts the summary under it.
export function bodyText(trace, clean) {
  const line = ["load_skill", "propose_skill", "propose_task", "search_chats"].includes(trace.name) ? trace.preview
    : trace.name === "spawn_subagent" ? trace.description : "";
  const said = [line, "still running", "background task started"].map((text) => String(text || "").trim());
  const text = (value) => said.includes(String(value || "").trim()) ? "" : String(value || "");
  if (typeof trace.output === "string" && trace.output) return text(trace.output) && clean(trace.output);
  const [preview, summary] = [text(trace.preview), text(trace.summary)];
  return [summary.startsWith(preview.trim()) ? "" : preview, summary].filter((value) => value.trim()).join("\n\n");
}

// A command's output without its last line when that line is the error again:
// the row prints the error itself, once.
export function withoutErrorLine(lines, error) {
  const plain = (text) => String(text).replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "").replace(/^\s*Error:\s*/i, "").replace(/\s+/g, " ").trim();
  const at = lines.findLastIndex((line) => line.trim());
  return at >= 0 && plain(lines[at]) === plain(error) ? lines.slice(0, at) : lines;
}

// Short, scannable error for a folded row — no "Error: " prefix, just a few words;
// the full error opens when the row is expanded.
export function shortError(text, trace = null) {
  let line = String(text || "").split("\n").map((l) => l.trim()).find(Boolean) || "failed";
  line = line.replace(/^Error:\s*/i, "").trim();
  const target = String(trace?.path || trace?.url || "").trim();
  if (target && line.startsWith(`${target}:`)) line = line.slice(target.length + 1).trim() || line;
  const exit = line.match(/^(?:exit(?:ed)?(?:\s+code)?)\s+(-?\d+)\b/i);
  if (exit) return `exit ${exit[1]}`;
  if (/^timed[_ ]out\b/i.test(line)) return "timed out";
  if (/^not run\b/i.test(line)) return "not run";
  if (/^unknown tool\b/i.test(line)) return "unknown tool";
  if (/^unknown skill\b/i.test(line)) return "unknown skill";
  if (/^old_string was not found\b/i.test(line)) return "old_string not found";
  const multi = line.match(/^old_string matches (\d+) places\b/i);
  if (multi) return `matched ${multi[1]} places`;
  if (/^old_string and new_string are identical\b/i.test(line)) return "nothing changed";
  if (/^this session cannot load\b/i.test(line)) return "not allowed";
  if (/^permission denied\b/i.test(line)) return "permission denied";
  if (/^line \d+ is longer than\b/i.test(line)) return "line too long";
  if (/^subagent could not start\b/i.test(line)) return "could not start";
  if (/^regex parse error\b/i.test(line)) return "invalid regex";
  if (/^no such file or directory\b/i.test(line)) return "not found";
  if (/^not found:/i.test(line)) return "not found";
  line = line.replace(/\.$/, "").trim();
  if (line.length > 34) {
    const cut = line.search(/[.;:]\s/);
    if (cut >= 6 && cut <= 34) line = line.slice(0, cut);
  }
  return line.length > 34 ? line.slice(0, 33).trimEnd() + "…" : line;
}
