// tool-formatting presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
function isSearchTool(name) {
    return name === "web_search" || name === "search";
  }

function stackSpec(name) {
    return STACK[name] || null;
  }

function stackKey(name) {
    const spec = stackSpec(name);
    if (spec) return "stack:" + spec.family;
    if (isSearchTool(name)) return "search";
    if (name === "read_url") return "page";
    if (name === "run_terminal_command") return "shell";
    if (name === "monitor") return "monitor";
    if (name === "get_command_output") return "job";
    if (name === "spawn_subagent") return "spawn";
    if (name === "get_subagent_output") return "wait";
    if (name === "list_subagents") return "agents";
    if (name === "search_models") return "models";
    return "one:" + (name || "unknown");
  }

function toolIcon(name, failed, interrupted) {
    if (failed) return STEP_ICONS.error;
    if (interrupted) return STEP_ICONS.stop;
    return STEP_ICONS[TOOL_ICON[name]] || STEP_ICONS.tool;
  }

function shortToolPath(path, trace) {
    const raw = String(path || "").trim();
    if (!raw) return raw;
    const windows = trace?.platform === "windows" || /^[a-z]:[\\/]|^\\\\/i.test(raw);
    const normalized = windows ? raw.replaceAll("\\", "/") : raw;
    if (!normalized.startsWith("/") && !/^[a-z]:\//i.test(normalized)) return raw;
    const bound = deps.sessionProject();
    // Never shorten a different machine's path against this chat's project.
    const sameHost = !trace?.host || trace.host === bound?.host_alias;
    const anchor = String(trace?.project_root || trace?.cwd || (sameHost && bound?.remote_path) || "").trim();
    const base = (windows ? anchor.replaceAll("\\", "/") : anchor).replace(/\/+$/, "");
    const key = windows ? normalized.toLowerCase() : normalized;
    const rootKey = windows ? base.toLowerCase() : base;
    if (base && (key === rootKey || key.startsWith(rootKey + "/"))) {
      if (key === rootKey) return ".";
      return normalized.slice(base.length + 1);
    }
    return raw;
  }

function compactPath(path, trace, cap = 58) {
    const value = shortToolPath(path, trace);
    if (value.length <= cap) return value;
    const parts = value.replaceAll("\\", "/").split("/");
    const leaf = parts.pop() || "";
    const prefix = parts[0] === "" ? (parts[1] || "") ? "/" + parts[1] : "/" : parts[0];
    const join = prefix ? prefix + (prefix === "/" ? "" : "/") + "…/" : "…/";
    let tail = leaf;
    while (parts.length > 1 && (join + parts.at(-1) + "/" + tail).length <= cap) tail = parts.pop() + "/" + tail;
    return join + tail;
  }

function displayCommand(trace) {
    const raw = String(trace?.command || "").trim();
    if (trace?.platform === "windows" || /^[a-z]:[\\/]/i.test(trace?.cwd || "")) return raw;
    // Display-only, literal POSIX prefix. No expansions, semicolons or shell parsing guesses.
    const match = raw.match(/^cd\s+(?:--\s+)?(?:'([^']*)'|"([^"$`\\]*)"|([^\s;&|<>$`\\"']+))\s*&&\s*([\s\S]+)$/);
    if (!match) return raw;
    const target = match[1] ?? match[2] ?? match[3];
    const cwd = String(trace?.cwd || "").replace(/\/+$/, "");
    return target.startsWith("/") && cwd && target.replace(/\/+$/, "") === cwd ? match[4] : raw;
  }

function toolSubject(trace) {
    const name = trace.name;
    if (name === "monitor") return toolText(trace.url || displayCommand(trace) || deps.executionIdentity(trace) || "watch");
    if (deps.isShellExecTool(name)) return toolText(commandFor(trace) || "command");
    if (["read_file", "write_file", "search_replace", "list_dir"].includes(name)) {
      const range = name === "read_file" && Number.isFinite(trace.offset) ? ` :${trace.offset}${Number.isFinite(trace.limit) ? `–${trace.offset + trace.limit - 1}` : ""}` : "";
      return compactPath(trace.path || ".", trace) + range;
    }
    // copy_file: the file by its name, then where it went ("app.tar.gz → web1, web2").
    if (name === "copy_file") return [String(trace.path || "").split(/[\\/]/).filter(Boolean).pop() || "file", [].concat(trace.to_host || []).join(", ")].filter(Boolean).join(" → ");
    if (["grep", "glob"].includes(name)) return [toolText(trace.pattern || trace.query || "pattern", 90), trace.path ? `in ${compactPath(trace.path, trace, 36)}` : ""].filter(Boolean).join(" ");
    if (["spawn_subagent", "get_subagent_output", "kill_subagent"].includes(name)) {
      const label = toolText(agentDescriptionFor(trace) || "subagent", 120);
      return name === "spawn_subagent" && trace.model ? `${label} · ${toolText(trace.model, 40)}` : label;
    }
    if (name === "read_url") { try { const u = new URL(trace.url); return u.hostname.replace(/^www\./, "") + (u.pathname === "/" ? "" : compactPath(u.pathname, {}, 45)); } catch { return trace.url || "page"; } }
    if (isSearchTool(name)) {
      const n = searchCountFor(trace);
      return searchQueries(trace).length === 1 ? toolText(searchQueries(trace)[0], 100) : `${n} ${n === 1 ? "query" : "queries"}`;
    }
    if (["create_artifact", "update_artifact", "edit_artifact", "read_artifact"].includes(name)) return trace.title || "artifact";
    if (name === "load_skill" || name === "propose_skill") return [trace.preview || "skill", trace.path ? compactPath(trace.path, trace) : ""].filter(Boolean).join(" / ");
    if (name === "read_transcript") return transcriptRange(trace) || toolText(trace.preview || "", 90);
    if (["remember", "recall", "forget"].includes(name)) return toolText(trace.title || "memory", 90);
    if (name === "fuse-steer") return trace.summary || "New instruction";
    return toolText(trace.query || trace.description || trace.title || trace.preview || trace.path || "", 140);
  }

function toolAction(trace) {
    const labels = { read_file: "Read", list_dir: "List", grep: "Grep", glob: "Glob", write_file: "Write", search_replace: "Edit", copy_file: "Copy",
      run_terminal_command: "Shell", get_command_output: "Output", kill_command: "Stop", monitor: "Watch", spawn_subagent: "Agent",
      get_subagent_output: "Result", kill_subagent: "Stop", list_subagents: "Agents", search_models: "Models", search_tools: "Tools", run_code: "Code",
      load_skill: "Skill", propose_skill: "Draft", todo_write: "Todos", scratch: "Scratch", remember: "Remember", recall: "Recall", forget: "Forget", read_transcript: "Transcript", read_url: "Page", web_search: "Search", search: "Search",
      create_artifact: "Create", update_artifact: "Update", edit_artifact: "Edit", read_artifact: "Read", "fuse-steer": "Notice" };
    return labels[trace.name] || String(trace.name || "Tool").replaceAll("_", " ");
  }

function pageHost(url) {
    try {
      return url ? new URL(url).hostname.replace(/^www\./, "") : "";
    } catch (_) {
      return "";
    }
  }

function stripPreview(raw, max) {
    const text = String(raw || "")
      // Fenced blocks only: a fence starts a line (static/chat/markdown.js).
      .replace(/(^|\n)[ \t]*(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:\n[ \t]*\2[ \t]*(?=\n|$)|$)/g, "$1 ")
      .replace(/`+/g, "")
      .replace(/[*_>#~\-]+/g, " ")
      .replace(/\s+/g, " ")
      .trim();
    if (!text || text === "still running") return "";
    return shortToolText(text, max || 80);
  }

function relatedTrace(match) {
    for (let i = deps.messages.length - 1; i >= 0; i -= 1) {
      const found = (deps.messages[i].tools || []).find(match);
      if (found) return found;
    }
    return null;
  }

function agentDescriptionFor(trace) {
    if (trace && trace.description) return trace.description;
    const id = trace && trace.child_id;
    return id ? relatedTrace((t) => t.name === "spawn_subagent" && t.child_id === id && t.description)?.description || "" : "";
  }

function commandFor(trace) {
    const own = displayCommand(trace);
    if (own) return own;
    const origin = commandOrigin(trace);
    return origin ? displayCommand(origin) : "";
  }

function commandOrigin(trace) {
    const id = trace && (trace.command_id || trace.child_id || trace.job_id);
    return id ? relatedTrace((t) => t !== trace && (t.name === "run_terminal_command" || t.name === "monitor") && (t.command_id === id || t.child_id === id) && t.command) : null;
  }

function agentSubject(trace) {
    const description = stripPreview(agentDescriptionFor(trace), 60);
    if (description) return description;
    if (trace && trace.status === "error") return "";
    return stripPreview(trace && trace.preview, 80);
  }

function toolText(raw, max) {
    const text = String(raw || "").replace(/\s+/g, " ").trim();
    const cap = max || 4000;
    if (text.length <= cap) return text;
    return text.slice(0, cap - 1) + "…";
  }

function shortToolText(raw, max) {
    return toolText(raw, max || 72);
  }

function cleanToolOutput(trace, text) {
    let out = String(text || "").replace(/^From host [^\n]*:\n/, "");
    const root = String((trace && (trace.project_root || trace.cwd)) || "").replace(/\/+$/, "");
    if (root.length > 1 && root !== "~" && ["grep", "glob", "list_dir"].includes(trace && trace.name)) {
      const prefix = root + "/";
      out = out.split("\n").map((line) => line.startsWith(prefix) ? line.slice(prefix.length) : line).join("\n");
    }
    return out;
  }

function splitNumberedLines(text) {
    const lines = String(text || "").replace(/\s+$/, "").split("\n");
    // A truncated read can end mid-line ("82"); drop that fragment.
    if (lines.length > 1 && !/^\s*\d+:/.test(lines[lines.length - 1])) lines.pop();
    const rows = lines.map((line) => line.match(/^\s*(\d+):\s?(.*)$/));
    if (!lines.length || rows.some((row) => !row)) return null;
    const start = Number(rows[0][1]);
    if (!rows.every((row, i) => Number(row[1]) === start + i)) return null;
    return { start, text: rows.map((row) => row[2]).join("\n") };
  }

function fileBodyHtml(trace, body, limit) {
    const parsed = trace.name === "read_file" ? splitNumberedLines(body) : null;
    return consoleNumberedHtml(parsed ? parsed.text : body, { limit, lang: consoleLangForPath(trace.path), start: parsed ? parsed.start : 1 });
  }

function kvListHtml(rows, limit = 12) {
    const items = rows.filter((row) => row && row.title).map((row) =>
      `<div class="chat-kv-row">${row.state ? `<span class="chat-kv-dot is-${deps.escapeHtml(row.state)}" aria-hidden="true"></span>` : ""}` +
      `<span class="chat-kv-title">${deps.escapeHtml(row.title)}</span>${row.detail ? `<span class="chat-kv-detail">${deps.escapeHtml(row.detail)}</span>` : ""}</div>`);
    if (!items.length) return "";
    const extra = items.length > limit ? `<div class="chat-console-more">… +${items.length - limit} more</div>` : "";
    return `<div class="chat-kv-list">${items.slice(0, limit).join("")}</div>${extra}`;
  }

function structuredToolHtml(trace, output) {
    const name = trace && trace.name;
    const text = String(output || "").trim();
    if (!text) return null;
    const json = () => { try { return JSON.parse(text); } catch (_) { return null; } };
    // Retained output can be cut mid-payload; salvage the complete objects.
    const objects = () => (text.match(/\{[^{}]*\}/g) || []).map((raw) => { try { return JSON.parse(raw); } catch (_) { return null; } }).filter(Boolean);
    if (name === "spawn_subagent" || name === "get_subagent_output") {
      const result = text.match(/<task_result>([\s\S]*?)(?:<\/task_result>|$)/);
      if (!result) return null;
      const body = result[1].trim();
      if (!body || /^The task is working in the background\./.test(body)) return `<p class="chat-tool-note">Running in the background.</p>`;
      return `<div class="chat-tool-md chat-md">${deps.renderMarkdown(body, false, [])}</div>`;
    }
    if (name === "list_subagents") {
      const data = json();
      const list = data ? [...(data.live || []), ...(data.finished || [])] : objects().filter((row) => row.id && row.status);
      if (!data && !list.length) return null;
      const rows = list.map((row) => ({
        state: row.status === "running" || row.status === "queued" ? "live" : row.status === "completed" ? "done" : row.status === "failed" ? "fail" : "idle",
        title: row.description || row.id,
        detail: [row.status, row.model].filter(Boolean).join(" · "),
      }));
      return kvListHtml(rows) || `<p class="chat-tool-note">No subagents.</p>`;
    }
    if (name === "search_models") {
      const data = json();
      const models = data && Array.isArray(data.models) ? data.models : objects().filter((row) => row.id);
      if (!models.length && !data) return null;
      return kvListHtml(models.map((row) => ({ title: row.name || row.id, detail: [row.id, row.provider].filter(Boolean).join(" · ") }))) || `<p class="chat-tool-note">No matching models.</p>`;
    }
    if (name === "search_tools") {
      const data = json();
      if (!data) return null;
      const loaded = [...(data.loaded || []), ...(data.already_loaded || [])];
      return loaded.length ? kvListHtml(loaded.map((tool) => ({ title: tool }))) : `<p class="chat-tool-note">No tools loaded.</p>`;
    }
    if (name === "scratch") {
      const data = json();
      if (!data || typeof data.slots !== "object" || !data.slots) return null;
      return kvListHtml(Object.entries(data.slots).map(([key, size]) => ({ title: key, detail: `${Number(size).toLocaleString()} chars` })));
    }
    // The list lives in the todo section; the row is its two lines.
    if (name === "todo_write") return "";
    if (name === "load_skill") {
      const start = text.search(/^#\s/m);
      if (start < 0) return null;
      return `<div class="chat-tool-md chat-md">${deps.renderMarkdown(text.slice(start), false, [])}</div>`;
    }
    if (name === "write_file" && /^wrote\s/i.test(text) && !text.includes("\n")) return "";
    return null;
  }

function webResultsHtml(results, limit = 8) {
    const rows = (results || []).map((row) => {
      const url = deps.safeUrl(row.url);
      if (!url || !/^https?:/i.test(url)) return "";
      let domain = url;
      try { domain = new URL(url).hostname.replace(/^www\./, ""); } catch (_) {}
      return `<a class="chat-web-row" href="${deps.escapeHtml(url)}" target="_blank" rel="noopener noreferrer"><span class="chat-web-title">${deps.escapeHtml(row.title || domain)}</span><span class="chat-web-domain">${deps.escapeHtml(domain)}</span></a>`;
    }).filter(Boolean);
    if (!rows.length) return "";
    const extra = rows.length > limit ? `<div class="chat-console-more">… +${rows.length - limit} more</div>` : "";
    return `<div class="chat-web-list">${rows.slice(0, limit).join("")}</div>${extra}`;
  }

function transcriptRange(trace) {
    const text = String((trace && trace.preview) || "");
    const range = text.match(/messages (\d+)-(\d+) of (\d+)/);
    if (range) return range[1] === "1" && range[2] === range[3] ? `${range[3]} messages` : `messages ${range[1]}–${range[2]} of ${range[3]}`;
    return "";
  }

function consoleArgText(value, cap = 90) {
    return toolText(String(value || "").trim(), cap);
  }

function consoleCallHtml(trace, presentation, full = false) {
    const name = trace && trace.name;
    const running = Boolean(presentation && presentation.running);
    const host = trace.host || "";
    const hostHtml = host ? `<span class="chat-tool-host" title="Machine ${deps.escapeHtml(host)}">${deps.escapeHtml(host)}</span>` : "";
    const clock = (presentation) ? deps.ccCallClockHtml(trace, presentation) : "";
    // Console: a running call reads as a terminal agent's live line, one row
    // counting up ("Running npm test · 12s"); it prints as Bash(…) once done.
    const pending = /^(queued|stopping)$/i.test(presentation && presentation.statusLabel);
    const live = (running) && !full && !deps.toolBackground(trace) && !pending ? deps.ccLiveText(trace, 1000) : "";
    if (live) return `<span class="chat-console-call is-live">${deps.escapeHtml(live)}</span>${hostHtml}${clock}`;
    if ((running) && name === "run_terminal_command" && pending) {
      return `<span class="chat-console-call is-live">${deps.escapeHtml(presentation.statusLabel)}</span>${hostHtml}${clock}`;
    }
    const verb = sentenceVerb(deps.consoleVerb(name, trace), name, presentation, trace);
    if (name === "list_subagents") {
      // A bare call keeps the shared tail too: one clock and one host badge
      // per call, like every other row.
      return `<span class="chat-console-call"><span class="chat-tool-action">${deps.escapeHtml(verb)}</span></span>${hostHtml}${clock}`;
    }
    if (name === "todo_write") {
      // The row says what the call changed: "Added 3 todos, marked 1 finished".
      const said = running ? "Updating todos" : todoChange(trace);
      const cut = said.indexOf(" ");
      return `<span class="chat-console-call is-described"><span class="chat-tool-action">${deps.escapeHtml(said.slice(0, cut))}</span>` +
        `<span class="chat-console-val">${deps.escapeHtml(said.slice(cut + 1))}</span></span>${hostHtml}${clock}`;
    }
    const described = shellDescription(trace, presentation, full);
    if (described) {
      // The description is the row's sentence (rowSentence). A description
      // that does not start with a verb keeps "Ran" before it.
      const sentence = rowSentence(described, presentation, shellExitError(trace, presentation), trace.kind === "not_run");
      const lead = sentence ? sentence.lead : verb;
      const rest = sentence ? sentence.rest : described;
      return `<span class="chat-console-call is-described"><span class="chat-tool-action">${deps.escapeHtml(lead)}</span>` +
        `${rest ? `<span class="chat-console-val">${deps.escapeHtml(rest)}</span>` : ""}</span>${hostHtml}${clock}`;
    }
    let inner = "";
    // "in src" after a pattern: where it searched, quieter than the pattern.
    let tail = "";
    // A subject written as words (a description, a title) reads in prose type.
    let prose = ["spawn_subagent", "get_subagent_output", "kill_subagent", "scratch", "create_artifact", "update_artifact", "edit_artifact", "read_artifact", "read_transcript", "remember", "recall", "forget"].includes(name);
    // A wrapped path or command breaks after a slash, never inside a name.
    const path = ["read_file", "write_file", "search_replace", "list_dir", "run_terminal_command", "get_command_output"].includes(name);
    if (["read_file", "write_file", "search_replace", "list_dir"].includes(name)) {
      // The project folder itself reads by its name, not ".".
      const short = compactPath(trace.path || ".", trace, 88);
      inner = consoleArgText(short === "." ? String(trace.path || "").split(/[\\/]/).filter(Boolean).pop() || "." : short, 88);
    } else if ((name === "run_terminal_command") && deps.ccSedEdit(displayCommand(trace))) {
      inner = consoleArgText(compactPath(deps.ccSedEdit(displayCommand(trace)).file, trace, 88), 88);
    } else if (name === "run_terminal_command") {
      inner = full ? displayCommand(trace) || "command" : consoleArgText(displayCommand(trace) || "command", 140);
    } else if (name === "get_command_output" || name === "kill_command") {
      // Wait and Stop Task name their target: the command's description, else
      // the command itself (an interrupted call carries only the job id).
      const id = trace.command_id || trace.child_id || trace.job_id;
      const described = (name === "kill_command" ? deps.ccFlat(trace.description) : "") || commandOrigin(trace)?.description;
      prose = Boolean(described);
      // A job's title is quoted, so it reads as a name mid-sentence.
      inner = described ? `“${consoleArgText(described, 140)}”` : consoleArgText(commandFor(trace) || (id ? `job ${id}` : "command"), 140);
    } else if (name === "monitor") {
      prose = Boolean(trace.description);
      inner = trace.description ? `“${consoleArgText(trace.description, 100)}”` : consoleArgText(trace.url || displayCommand(trace) || "watch", 100);
    } else if ((name === "grep" || name === "glob")) {
      // Searched "x" in src
      const pattern = consoleArgText(trace.pattern || trace.query || "", 80);
      // A search of the project folder itself names no folder ("in .").
      const where = compactPath(String(trace.path || "").trim(), trace, 60);
      inner = `"${pattern}"`;
      tail = where && where !== "." ? `in ${consoleArgText(where, 60)}` : "";
    } else if (name === "read_url") {
      // The page, not its address: no scheme, query or fragment. The row's
      // tooltip and its opened block keep the whole address.
      let page = String(trace.url || "page");
      try { const u = new URL(page); page = (u.host.replace(/^www\./, "") + u.pathname).replace(/\/$/, ""); } catch (_) {}
      inner = consoleArgText(page, 100);
    } else if (isSearchTool(name)) {
      const queries = searchQueries(trace);
      inner = queries.length ? `“${consoleArgText(queries[0], 80)}”${queries.length > 1 ? ` and ${queries.length - 1} more` : ""}` : "";
    } else if (["spawn_subagent", "get_subagent_output"].includes(name)) {
      inner = consoleArgText(agentSubject(trace) || "subagent", 90);
    } else if (name === "kill_subagent") {
      inner = consoleArgText(agentDescriptionFor(trace) || trace.child_id || "subagent", 90);
    } else if (name === "scratch") {
      inner = consoleArgText(scratchSaid(trace)[1], 90);
    } else if (["create_artifact", "update_artifact", "edit_artifact", "read_artifact"].includes(name)) {
      inner = consoleArgText(trace.title || "artifact", 80);
    } else if (name === "read_transcript") {
      // The range is the row's result ("1–40 of 120").
      inner = "";
    } else if (name === "search_models") {
      inner = trace.query ? `“${consoleArgText(trace.query, 80)}”` : "";
    } else if (["remember", "recall", "forget"].includes(name)) {
      inner = consoleArgText(trace.title || "memory", 90);
    } else if (name === "load_skill") {
      // "Loaded the skill x", or "Read file.md from the skill x" for a
      // supporting file.
      const skill = trace.preview || "skill";
      prose = Boolean(trace.path);
      inner = consoleArgText(trace.path ? `${String(trace.path).split("/").pop()} from the skill ${skill}` : skill, 90);
    } else if (unknownTool(trace, presentation)) {
      inner = consoleArgText(name, 90);
    } else {
      inner = consoleArgText(toolSubject(trace), 90);
    }
    // A file reads name first, then its folder ("config.py in app"), so a
    // narrow row cuts the folder and keeps the name.
    const file = path && name !== "run_terminal_command" && name !== "get_command_output";
    const cut = file ? inner.lastIndexOf("/", inner.length - 2) + 1 : 0;
    const dir = (text) => ` <span class="dk-dir">${deps.escapeHtml(text).replace(/\//g, "/<wbr>")}</span>`;
    const val = tail ? `<span class="dk-pat">${deps.escapeHtml(inner)}</span>${dir(tail)}`
      : !path || prose ? deps.escapeHtml(inner)
      : file ? `<span class="dk-base">${deps.escapeHtml(inner.slice(cut))}</span>${cut ? dir(`in ${inner.slice(0, cut - 1) || "/"}`) : ""}`
      : deps.escapeHtml(inner).replace(/\//g, "/<wbr>");
    const call = inner
      ? `<span class="chat-console-call${prose ? " is-described" : ""}"><span class="chat-tool-action">${deps.escapeHtml(verb)}</span><span class="chat-console-paren">(</span><span class="chat-console-val">${val}</span><span class="chat-console-paren">)</span></span>`
      : `<span class="chat-console-call"><span class="chat-tool-action">${deps.escapeHtml(verb)}</span></span>`;
    return call + hostHtml + clock;
  }

// A described shell call's line is its description; the command shows when
// the row opens. A running one already says it in its live form.
function shellDescription(trace, presentation, full) {
    if (full || trace?.name !== "run_terminal_command" || deps.ccSedEdit(displayCommand(trace))) return "";
    if (presentation?.running && !deps.toolBackground(trace)) return "";
    return deps.ccFlat(trace.description);
  }

// A row reads as a sentence: settled calls in the past ("Read config.py"),
// failed ones too, and running ones as they happen ("Searching the web for …").
const VERB_FORMS = {
  Read: ["Read", "Reading"], View: ["Viewed", "Viewing"], List: ["Listed", "Listing"], Write: ["Wrote", "Writing"], Copy: ["Copied", "Copying"],
  Edit: ["Edited", "Editing"], Run: ["Ran", "Running"], Monitor: ["Watched", "Watching"], Wait: ["Waited for", "Waiting for"],
  Stop: ["Stopped", "Stopping"], Search: ["Searched", "Searching"], "Web search": ["Searched the web for", "Searching the web for"],
  Fetch: ["Fetched", "Fetching"], Skill: ["Loaded the skill", "Loading the skill"], Draft: ["Drafted the skill", "Drafting the skill"],
  Remember: ["Remembered", "Remembering"], Recall: ["Recalled", "Recalling"],
  Forget: ["Forgot", "Forgetting"], Tools: ["Loaded tools", "Loading tools"], Transcript: ["Reread earlier messages", "Rereading earlier messages"],
  Models: ["Searched models for", "Searching models for"],
};
const ARTIFACT_VERBS = { create_artifact: "Create", update_artifact: "Update", edit_artifact: "Edit", read_artifact: "Read" };
const ARTIFACT_FORMS = { Create: ["Created", "Creating"], Update: ["Updated", "Updating"], Edit: ["Edited", "Editing"], Read: ["Read", "Reading"] };
// A verb is only what happened: a stop that found nothing to stop tried to,
// a wait that came back early checked on, a watch that was cut off stopped,
// a call the step gate held back did not run at all.
function sentenceVerb(verb, name, presentation, trace) {
    const running = Boolean(presentation?.running);
    const artifact = ARTIFACT_VERBS[name];
    if (trace?.kind === "not_run") return `Did not ${artifact ? `${artifact.toLowerCase()} the artifact` : verb === "Monitor" ? "watch" : verb === "Code" ? "run" : verb.toLowerCase()}`;
    if (artifact && presentation?.failed) return `Could not ${artifact.toLowerCase()} the artifact`;
    if (!running && trace) {
      if (unknownTool(trace, presentation)) return "Tried a tool that doesn't exist";
      if (name === "kill_command" && /^already /.test(String(trace.preview || ""))) return "Tried to stop";
      if (name === "get_command_output" && deps.executionState(trace) === "running") return "Checked on";
      if (name === "monitor" && (presentation?.interrupted || (presentation?.failed && deps.executionState(trace) === "timed_out"))) return "Stopped watching";
      if (name === "write_file" && !presentation?.failed && /^created /.test(cleanToolOutput(trace, String(trace.output || "")).trim())) return "Created";
      if (name === "load_skill" && trace.path) return "Read";
    }
    if (name === "load_skill" && trace?.path) return "Reading";
    if (name === "scratch") return scratchSaid(trace, running)[0];
    const forms = artifact ? ARTIFACT_FORMS[artifact] : VERB_FORMS[verb];
    const word = !forms ? (artifact || verb) : forms[running ? 1 : 0];
    return artifact ? `${word} the artifact` : word;
  }

const unknownTool = (trace, presentation) => Boolean(presentation?.failed && /^unknown tool\b/i.test(String(trace?.error || "")));

// A described call's sentence, split into its verb and the rest: past tense
// once it finished ("Listed the test areas"), as it happens while it runs,
// and "Failed to …" or "Stopped …ing" when it did not finish, or "Did not …"
// when it never ran, so a row never claims what did not happen. Null when the
// description does not start with a verb.
function rowSentence(described, presentation, exitError = false, notRun = false) {
    const forms = deps.ccRunningForm(described) ? deps.ccInflect(described) : null;
    if (!forms) return null;
    const lower = (text) => text.charAt(0).toLowerCase() + text.slice(1);
    if (notRun) {
      const words = `Did not ${lower(described)}`.split(" ");
      return { lead: words.slice(0, 3).join(" "), rest: words.slice(3).join(" ") };
    }
    const failed = presentation?.failed || exitError;
    const [sentence, lead] = presentation?.running ? [forms.running, 1]
      : failed ? [`Failed to ${lower(described)}`, 3]
      : presentation?.interrupted ? [`Stopped ${lower(forms.running)}`, 2] : [forms.done, 1];
    const words = sentence.split(" ");
    return { lead: words.slice(0, lead).join(" "), rest: words.slice(lead).join(" ") };
  }

const shellExitError = (trace, presentation) => presentation?.state === "warning" && deps.ccExitMeaning(displayCommand(trace), deps.shellExitCode(trace)).isError;

// A cut-short row whose sentence already says it stopped needs no "Stopped"
// after it.
function rowSaysStopped(trace, presentation) {
    if (trace?.name === "monitor") return true;
    const described = shellDescription(trace, presentation, false);
    return Boolean(described && rowSentence(described, presentation));
  }

// What a todo_write changed, against the list before it. The model re-sends
// the whole list on every call, so the list before is the newest landed call
// ahead of this one in the chat. A call that is not in the chat's own
// messages (a subagent's) has no list to compare with.
function todoChange(trace) {
    let before = [];
    for (const msg of deps.messages || []) {
      for (const other of Array.isArray(msg?.tools) ? msg.tools : []) {
        if (other === trace) return todoChangeText(before, trace.todos);
        if (other?.name === "todo_write" && other.status !== "error" && !other.error && Array.isArray(other.todos)) before = other.todos;
      }
    }
    return todoChangeText(null, trace.todos);
  }

// "Added 3 todos, marked 1 finished": the first change names the todos, the
// rest only count. before null: unknown, so only "Updated todos".
function todoChangeText(before, now) {
    const ids = (list) => new Map((Array.isArray(list) ? list : []).filter((item) => item && typeof item === "object")
      .map((item, index) => [String(item.id || index + 1), item.status]));
    if (!before) return "Updated todos";
    const was = ids(before);
    const is = ids(now);
    const count = { added: 0, completed: 0, in_progress: 0, cancelled: 0 };
    for (const [id, status] of is) {
      if (!was.has(id)) count.added += 1;
      else if (status !== was.get(id) && status in count) count[status] += 1;
    }
    const removed = [...was.keys()].filter((id) => !is.has(id)).length;
    const parts = [[count.added, "added", ""], [count.completed, "marked", " finished"], [count.in_progress, "started", ""],
      [count.cancelled, "cancelled", ""], [removed, "removed", ""]].filter(([n]) => n);
    if (!parts.length) return "Updated todos";
    const text = parts.map(([n, verb, tail], index) => `${verb} ${n}${index ? "" : n === 1 ? " todo" : " todos"}${tail}`).join(", ");
    return text.charAt(0).toUpperCase() + text.slice(1);
  }

// A scratch call in plain words, from the server's receipt: "Wrote brief
// (1,234 chars)" for one write, "brief (412 chars)" for a read, "2 slots"
// for the list. [verb, the note's name].
const SCRATCH_SAID = { Wrote: "Saved a note", "Appended to": "Added to its note", Edited: "Edited its note", Cleared: "Deleted its note", Changed: "Changed its note" };
function scratchSaid(trace, running = false) {
    const preview = String((trace && trace.preview) || "").trim();
    const wrote = preview.match(/^(Wrote|Appended to|Edited|Cleared|Changed) (\S+?)(?: \([\d,]+ chars\))?$/);
    if (wrote) return [SCRATCH_SAID[wrote[1]], wrote[2]];
    const read = preview.match(/^(\S+) \([\d,]+ chars\)$/);
    if (read) return ["Read its note", read[1]];
    if (/^\d+ slots?$/.test(preview)) return ["Checked its notes", ""];
    return [running ? "Updating its notes" : "Updated its notes", ""];
  }

function consoleOutputText(trace, failed, running) {
    if (failed) return String(trace.error || trace.summary || trace.preview || "failed").trim();
    if (typeof trace.output === "string" && trace.output) return cleanToolOutput(trace, trace.output);
    const preview = [trace.preview, trace.summary].filter((value) => {
      const text = String(value || "").trim();
      return text && text !== "still running" && text !== "background task started";
    }).join("\n\n");
    if (preview) return preview;
    if (running) return "Running…";
    if (trace.command) return String(trace.command);
    return "";
  }

// A result's own lines: no host label, and no closing server notes such as
// "(showing the first 50 matches; …)" or "(End of file — 3 lines.)".
function consoleResultRows(body) {
    const rows = String(body || "").split("\n").map((line) => line.trim()).filter(Boolean);
    while (rows.length && /^\(.*\)$/.test(rows[rows.length - 1])) rows.pop();
    return rows;
  }

function consoleMatchCount(trace) {
    const n = Number(trace && (trace.match_count ?? trace.count ?? trace.n));
    if (Number.isFinite(n) && n > 0) return n;
    const body = typeof trace?.output === "string" && trace.output ? cleanToolOutput(trace, trace.output) : trace?.preview;
    const rows = consoleResultRows(body).filter((line) => line !== "--");
    // Content matches are path:N:; context lines (path-N-) ride along.
    const hits = rows.filter((line) => /:\d+:/.test(line)).length;
    return hits || rows.length;
  }

function consoleLineCount(trace) {
    // A read whose stored text was cut carries the whole count (tool_runner._read_counts).
    if (Number.isInteger(trace?.output_lines)) return trace.output_lines;
    const preview = String((trace && (trace.preview || trace.summary)) || "");
    const named = typeof trace?.output === "string" && trace.output ? null : preview.match(/(\d+)\s+lines?\b/i);
    if (named) return Number(named[1]);
    const body = typeof trace.output === "string" && trace.output
      ? cleanToolOutput(trace, trace.output)
      : (deps.looksLikeDiff(preview) ? "" : preview);
    if (!body) return 0;
    const lines = String(body).replace(/\s+$/, "").split("\n");
    while (lines.length && /^\(.*\)$/.test(lines[lines.length - 1].trim())) lines.pop();
    return lines.length === 1 && !lines[0] ? 0 : lines.length;
  }

function consoleLangForPath(path) {
    const ext = String(path || "").split(".").pop().toLowerCase();
    const map = {
      html: "xml", htm: "xml", xml: "xml", svg: "xml",
      js: "javascript", mjs: "javascript", cjs: "javascript", jsx: "javascript",
      ts: "typescript", tsx: "typescript",
      py: "python", rb: "ruby", go: "go", rs: "rust",
      css: "css", scss: "scss", json: "json", md: "markdown",
      sh: "bash", bash: "bash", zsh: "bash", c: "c", h: "c",
      cpp: "cpp", cc: "cpp", yml: "yaml", yaml: "yaml", toml: "ini",
    };
    return map[ext] || "";
  }

// Highlighted HTML for lines of code, a string per line (an empty line's is
// empty). Highlighted together, in runs of whole lines under highlightCode's
// 100000-character limit, so a comment or string over several lines reads
// right; then cut at each newline, closing the spans open there and opening
// them again on the next line.
function highlightedLines(lang, lines) {
    const out = [];
    for (let i = 0; i < lines.length;) {
      let j = i;
      let size = 0;
      while (j < lines.length && (j === i || size + lines[j].length < 100000)) size += lines[j++].length + 1;
      const open = [];
      let line = "";
      let text = false;
      for (const part of deps.highlightCode(lang, lines.slice(i, j).join("\n")).split(/(<span[^>]*>|<\/span>|\n)/)) {
        if (part === "\n") {
          out.push(text ? line + "</span>".repeat(open.length) : "");
          line = open.join("");
          text = false;
        } else {
          if (part.startsWith("<span")) open.push(part);
          else if (part === "</span>") open.pop();
          else if (part) text = true;
          line += part;
        }
      }
      out.push(text ? line + "</span>".repeat(open.length) : "");
      i = j;
    }
    return out;
  }

function consoleNumberedHtml(text, { limit, lang, start = 1 } = {}) {
    const lines = String(text || "").replace(/\s+$/, "").split("\n");
    if (!lines.length || (lines.length === 1 && !lines[0])) return "";
    const cap = Number.isFinite(limit) ? Math.min(limit, lines.length) : lines.length;
    const width = String(start + cap - 1).length;
    const bodies = lang ? highlightedLines(lang, lines.slice(0, cap)) : null;
    const rows = lines.slice(0, cap).map((line, i) => {
      const n = String(start + i).padStart(width, " ");
      const body = bodies ? bodies[i] : deps.escapeHtml(line);
      return `<div class="chat-console-nline"><span class="chat-console-n">${n}</span><span class="chat-console-nbody">${body || " "}</span></div>`;
    }).join("");
    const extra = lines.length > cap
      ? `<div class="chat-console-more">… +${lines.length - cap} lines</div>`
      : "";
    return `<div class="chat-console-lines">${rows}</div>${extra}`;
  }

const STEP_ICONS = {
    think: '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true"><path d="M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18Z" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><path d="M12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18Z" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><path d="M15 13a4.5 4.5 0 0 1-3-4 4.5 4.5 0 0 1-3 4" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    search: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="7.2" cy="7.2" r="3.6" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M10 10.1L13.4 13.5" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>',
    read: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M8 4.1C7.2 3.2 6 2.7 4.4 2.7H2.4v9.3h2.4c1.5 0 2.6.5 3.2 1.3" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M8 4.1c.8-.9 2-1.4 3.6-1.4h2v9.3h-2.4c-1.5 0-2.6.5-3.2 1.3" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M8 4.1v8.8" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>',
    link: '<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M6.4 3.2H3.6A1.2 1.2 0 0 0 2.4 4.4v8a1.2 1.2 0 0 0 1.2 1.2h8a1.2 1.2 0 0 0 1.2-1.2V9.6" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M9.2 2.6H13.4V6.8M7.6 8.4L13.4 2.6" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    file: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3.4 4.4h9.2M3.4 8h9.2M3.4 11.6h6.2" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>',
    tool: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M8 2.6l5.4 5.4L8 13.4 2.6 8z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><circle cx="8" cy="8" r="1.1" fill="currentColor"/></svg>',
    model: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M8 2.4l5 2.8v5.6l-5 2.8-5-2.8V5.2z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M3.2 5.3L8 8l4.8-2.7M8 8v5.4" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>',
    todo: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M2.6 4.4l1.1 1.1 1.9-2.1M2.6 10.4l1.1 1.1 1.9-2.1M7.8 4.6h5.6M7.8 10.6h5.6" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    memory: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M4.2 2.6h7.6v11l-3.8-2.6-3.8 2.6z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>',
    scratch: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><rect x="3.2" y="2.8" width="9.6" height="10.8" rx="1.3" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M5.6 2v1.6M8 2v1.6M10.4 2v1.6M5.6 7h4.8M5.6 9.8h3.2" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>',
    steer: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3 12.6V8.2c0-1.7 1.3-3 3-3h7" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/><path d="M10.4 2.6L13 5.2l-2.6 2.6" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    error: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M8 2.8l5.1 8.9H2.9z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M8 6.4v2.4" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/><circle cx="8" cy="11" r="0.55" fill="currentColor"/></svg>',
    stop: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><rect x="4.8" y="4.8" width="6.4" height="6.4" rx="1.2" fill="none" stroke="currentColor" stroke-width="1.3"/></svg>',
    artifact: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><rect x="2.8" y="3.6" width="10.4" height="8.8" rx="1.4" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M5 9.1l1.6-1.9 1.5 1.6 2.1-2.6 2.1 2.9" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>',
    web: '<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><circle cx="8" cy="8" r="5.1" fill="none" stroke="currentColor" stroke-width="1.25"/><ellipse cx="8" cy="8" rx="2.15" ry="5.1" fill="none" stroke="currentColor" stroke-width="1.25"/><path d="M2.9 8h10.2" fill="none" stroke="currentColor" stroke-width="1.25"/></svg>',
    folder: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M2.6 4.7h3.2l1.1 1.4H13.4v6.4H2.6z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>',
    file: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M4.3 2.7h5.1L11.8 5.2v8.1H4.3z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M9.4 2.7v2.5h2.4M6.1 8.4h3.8M6.1 10.6h2.6" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    grep: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="7" cy="7" r="3.3" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M9.5 9.6L12.8 13M5.6 7h2.8" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>',
    glob: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M8 2.7v10.6M2.7 8h10.6M4.4 4.4l7.2 7.2M11.6 4.4l-7.2 7.2" fill="none" stroke="currentColor" stroke-width="1.25" stroke-linecap="round"/></svg>',
    write: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M4.2 2.8h5L11.7 5.3v8H4.2z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M9.2 2.8v2.5h2.5M8 7.2v4.4M5.8 9.4h4.4" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    edit: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M9.3 3.4l3.3 3.3-6.6 6.6H2.7v-3.3z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M8.2 4.5l3.3 3.3" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>',
    shell: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><rect x="2.5" y="3.2" width="11" height="9.6" rx="1.7" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M5.4 6.4l2.1 1.6-2.1 1.6M8.6 10.1h2.3" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    watch: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="8" cy="8" r="5.1" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M8 5.2v3.1l2 1.2" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    tools: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M6.2 9.8L3.4 12.6M10.4 3.2l2.4 2.4-6.1 6.1H4.3V9.3z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>',
    skill: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3.1 3.2h3.5c.8 0 1.4.3 1.4 1.1 0-.8.6-1.1 1.4-1.1h3.5v9.1H9.5c-.9 0-1.5.3-1.5 1.1 0-.8-.6-1.1-1.5-1.1H3.1z" fill="none" stroke="currentColor" stroke-width="1.25" stroke-linejoin="round"/><path d="M8 4.3v9.1" fill="none" stroke="currentColor" stroke-width="1.25"/></svg>',
    await: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M4.6 2.6h6.8M4.6 13.4h6.8M5.4 2.6c0 2.6 2.6 3.6 2.6 5.4S5.4 10.8 5.4 13.4M10.6 2.6c0 2.6-2.6 3.6-2.6 5.4s2.6 2.8 2.6 5.4" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    agent: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="5.2" cy="6.2" r="1.7" fill="none" stroke="currentColor" stroke-width="1.3"/><circle cx="10.8" cy="6.2" r="1.7" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M3.5 12.2c.4-1.6 1.5-2.5 3-2.5s2.6.9 3 2.5M9.3 9.7c.5-.3 1.1-.5 1.7-.5 1.5 0 2.6.9 3 2.5" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>',
  };

const TOOL_ICON = {
    read_file: "file",
    list_dir: "folder",
    grep: "grep",
    glob: "glob",
    write_file: "write",
    search_replace: "edit",
    copy_file: "write",
    run_terminal_command: "shell",
    get_command_output: "shell",
    kill_command: "stop",
    monitor: "watch",
    search_tools: "tools",
    load_skill: "skill",
    propose_skill: "skill",
    todo_write: "todo",
    scratch: "scratch",
    remember: "memory",
    recall: "memory",
    forget: "memory",
    read_transcript: "read",
    spawn_subagent: "agent",
    get_subagent_output: "await",
    kill_subagent: "stop",
    list_subagents: "agent",
    search_models: "model",
    read_url: "link",
    web_search: "web",
    search: "web",
    create_artifact: "artifact",
    update_artifact: "artifact",
    edit_artifact: "artifact",
    read_artifact: "artifact",
    "fuse-steer": "steer",
  };

const STACK = {
    read_file: { family: "read", verb: "Read", verbing: "Reading", one: "file", many: "files" },
    list_dir: { family: "list", verb: "Listed", verbing: "Listing", one: "directory", many: "directories" },
    grep: { family: "grep", verb: "Grepped", verbing: "Grepping", one: "pattern", many: "patterns" },
    glob: { family: "glob", verb: "Globbed", verbing: "Globbing", one: "pattern", many: "patterns" },
    write_file: { family: "write", verb: "Wrote", verbing: "Writing", one: "file", many: "files" },
    search_replace: { family: "edit", verb: "Edited", verbing: "Editing", one: "file", many: "files" },
    copy_file: { family: "copy", verb: "Copied", verbing: "Copying", one: "file", many: "files" },
  };

function visibleTraces(traces) {
    const list = Array.isArray(traces) ? traces : [];
    // A returned poll and a subsequent wait are separate invocations even
    // when they reference the same execution. Count and identify both.
    // A closing ask_user is drawn as the reply's question card (askedHtml, nextHtml), not as a row.
    return list.map((trace, index) => ({ trace, index })).filter(({ trace }) => !(trace && trace.name === "ask_user" && trace.ends_turn));
  }

function groupTraces(traces) {
    const groups = [];
    visibleTraces(traces).forEach(({ trace, index }) => {
      const last = groups[groups.length - 1];
      const key = stackKey(trace && trace.name);
      groups.push({ name: (trace && trace.name) || "unknown", key, items: [{ trace, index }] });
    });
    return groups;
  }

function normErr(s) {
    return String(s || "").replace(/\s+/g, " ").trim().toLowerCase();
  }

function failNoteHtml(message) {
    const text = String(message || "").trim();
    if (!text) return "";
    return deps.detailSectionHtml("Error", text, "is-error");
  }

function stepOpenAt(map, key) {
    return Boolean(map && map[key] === true);
  }

function searchCountFor(trace) {
    if (!trace) return 0;
    if (Array.isArray(trace.queries) && trace.queries.length) return trace.queries.length;
    return 1;
  }

function searchQueries(trace) {
    if (!trace) return [];
    if (Array.isArray(trace.queries) && trace.queries.length) return trace.queries.filter((q) => typeof q === "string" && q.trim());
    if (typeof trace.query === "string" && trace.query.trim()) return [trace.query];
    return [];
  }

// run_code: its output is what the model got, the value then "[Fuse: …]"
// lines (code_mode._calls_line, with the exact counts: reads past 40 draw
// no row). The last such line is the run's own: a value can hold an earlier
// run's (a read_result page). Rows from before the source had its own field
// carry it after the first blank line past those lines (or past the error).
function codeRunParts(trace) {
    const text = String(trace?.output || "");
    const lines = text.split("\n");
    const at = lines.findLastIndex((line) => /^\[Fuse: (\d+ calls?: |no tool calls\])/.test(line));
    const calls = at < 0 ? [] : [...lines[at].matchAll(/(\w+)×(\d+)/g)].map((m) => [m[1], Number(m[2])]);
    let end = at + 1;
    while (at >= 0 && end < lines.length && lines[end].startsWith("[Fuse: ")) end += 1;
    let result = at < 0 ? text : lines.slice(0, at).join("\n");
    // A value beside console output comes in parts of its own (code_mode._result): drawn as text.
    result = result.replace(/^<result>\n/m, "").replace(/\n<\/result>$/m, "")
      .replace(/^<console>$/m, "[console]").replace(/\n<\/console>$/m, "");
    let code = typeof trace?.code === "string" ? trace.code : "";
    if (!code && at >= 0) code = lines.slice(end).join("\n").replace(/^\n+/, "");
    else if (!code && trace?.status === "error" && text.includes("\n\n")) {
      // shortcut: an error whose console logs hold a blank line splits there.
      code = text.slice(text.indexOf("\n\n") + 2);
      result = text.slice(0, text.indexOf("\n\n"));
    }
    return { result, code, calls };
  }

  return { codeRunParts, isSearchTool, stackSpec, stackKey, toolIcon, shortToolPath, compactPath, displayCommand, toolSubject, toolAction, pageHost, stripPreview, relatedTrace, agentDescriptionFor, commandFor, commandOrigin, agentSubject, toolText, shortToolText, cleanToolOutput, splitNumberedLines, fileBodyHtml, kvListHtml, structuredToolHtml, webResultsHtml, transcriptRange, consoleArgText, consoleCallHtml, shellDescription, rowSentence, rowSaysStopped, todoChangeText, consoleOutputText, consoleMatchCount, consoleLineCount, consoleLangForPath, consoleNumberedHtml, STEP_ICONS, TOOL_ICON, STACK, visibleTraces, groupTraces, normErr, failNoteHtml, stepOpenAt, searchCountFor, searchQueries };
}
