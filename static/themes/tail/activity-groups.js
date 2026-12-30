import { skillTally } from '../../chat/traces/results.js';
import { transcriptTools } from '../../chat/traces/semantics.js';

// activity-groups presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
function ccTurnLineHtml(msg, latest) {
    if (msg.elapsedMs == null) return "";
    const pendingAgents = latest ? (deps.agentsRows || []).filter((row) => deps.agentLive(row.status)).length : 0;
    const still = latest ? deps.ccStillRunningText() : "";
    // Tail: the turn's receipt. What it cost and what it changed, on one line.
    const tone = msg.stopped ? "stop" : msg.error ? "fail" : pendingAgents || still ? "wait" : "ok";
    // A turn that ended well says so on its last strip (transcript.js burstHtml).
    if (tone === "ok") return "";
    const head = `<span class="chat-console-turn-mark is-${tone}" aria-hidden="true">${{ ok: "✓", fail: "×", stop: "■", wait: "…" }[tone]}</span> `;
    if (pendingAgents) {
      return `${head}<span>Waiting for <b>${pendingAgents}</b> background ${pendingAgents === 1 ? "agent" : "agents"} to finish</span>`;
    }
    if (tone === "wait") return `${head}<span>${deps.escapeHtml(still)} still running</span>`;
    // A stopped or failed turn never finished, so it says so instead of "done".
    const outcome = msg.stopped ? "Stopped" : msg.error ? "Failed" : "";
    const done = outcome ? "" : deps.ccDoneAt(msg.endedAt);
    let plus = 0, minus = 0, failed = 0, calls = 0;
    const files = new Set();
    transcriptTools(msg.tools).forEach((trace) => {
      if (!trace || deps.ccToolClass(trace)?.kind === "silent" || (trace.name === "ask_user" && trace.status !== "error")) return;
      const p = deps.toolPresentation(trace, false);
      // A run_code's own calls are inside its call: only their edits count.
      // A call the step gate held back did not run, so it did not fail.
      if (!trace.parent) {
        calls += 1;
        if (trace.kind !== "not_run" && (p.failed || (trace.name === "run_terminal_command" && p.state === "warning" &&
          deps.ccExitMeaning(deps.displayCommand(trace), deps.shellExitCode(trace)).isError))) failed += 1;
      }
      if (trace.name === "copy_file") {
        // Each host that took the file is a changed file, with no line counts.
        (trace.dests || []).forEach((dest) => { if (dest?.status === "done") files.add(`${dest.host}:${dest.path}`); });
      }
      if (!p.failed && (trace.name === "search_replace" || trace.name === "write_file")) {
        const counts = deps.consoleEditCounts(trace);
        files.add(String(trace.path || trace.id));
        plus += counts.added;
        minus += counts.removed;
      }
    });
    const parts = [
      `<b>${outcome ? outcome.toLowerCase() : "done"}</b>`,
      deps.escapeHtml(deps.ccDuration(Math.max(0, Number(msg.elapsedMs) || 0))),
      calls ? `${calls} ${calls === 1 ? "call" : "calls"}` : "",
      // Copies change files without line counts: a turn of only copies shows no +0.
      files.size ? `${files.size} ${files.size === 1 ? "file" : "files"}${plus || minus ? ` <span class="tail-plus">+${plus}</span>` : ""}${minus ? ` <span class="tail-minus">−${minus}</span>` : ""}` : "",
      failed ? `<span class="tail-fail">${failed} failed</span>` : "",
      msg.model ? `<span class="chat-console-model" title="${deps.escapeHtml(msg.model)}">${deps.escapeHtml(deps.modelName(msg.model))}</span>` : "",
      done ? deps.escapeHtml(done) : "",
      still ? `${deps.escapeHtml(still)} still running` : "",
    ].filter(Boolean);
    return `${head}<span class="tail-receipt">${parts.map((part) => `<span>${part}</span>`).join("")}</span>` +
      ccPeakHtml(msg._hostPeak);
  }

// The machine's peak load during the turn (live-dock.js keepHostPeak).
function ccPeakHtml(peak) {
    if (!peak) return "";
    const value = (key) => `<span style="color: ${deps.escapeHtml(peak[key + "Tone"])}">${peak[key]}%</span>`;
    return `<span class="chat-console-turn-peak">peak cpu ${value("cpu")} ram ${value("ram")}</span>`;
  }

function ccShellHint(trace) {
    const command = deps.displayCommand(trace);
    const nl = command.indexOf("\n");
    const first = (nl === -1 ? command : command.slice(0, nl)).trim();
    if (first.startsWith("#") && !first.startsWith("#!") &&
        !(nl !== -1 && command.slice(nl + 1).split("\n").some((line) => line.trim() && !line.trim().startsWith("#")))) {
      const note = first.replace(/^#+\s*/, "");
      if (note && !/[\x00-\x1f\x7f-\x9f]/.test(note)) return deps.ccClip(note, 300);
    }
    const lines = command.split("\n").map(deps.ccFlat).filter(Boolean);
    return lines.length ? deps.ccClip("$ " + lines.join("\n"), 300) : "";
  }

function ccPathHint(trace) {
    const path = String((trace && trace.path) || "").trim();
    return path ? deps.ccClip(deps.ccFlat(deps.shortToolPath(path, trace)), 300) : "";
  }

function ccActivityText(trace, cap = 50) {
    const name = trace.name;
    if (name === "run_terminal_command") {
      const command = deps.displayCommand(trace);
      return command ? deps.ccFlat(`Running ${deps.ccClip(deps.ccFlat(command), cap)}`) : "Running command";
    }
    if (name === "read_file") return trace.path ? `${deps.ccImageRead(trace) ? "Viewing" : "Reading"} ${ccPathHint(trace)}` : "Reading file";
    if (name === "grep") return trace.pattern ? deps.ccFlat(`Searching for ${deps.ccClip(trace.pattern, cap)}`) : "Searching";
    if (name === "glob") return trace.pattern ? deps.ccFlat(`Finding ${deps.ccClip(trace.pattern, cap)}`) : "Finding files";
    if (name === "list_dir") return trace.path ? `Listing ${ccPathHint(trace)}` : "Listing directory";
    return "";
  }

function ccRunning(trace) {
    return deps.toolPresentation(trace, true).running && !deps.toolBackground(trace);
  }

function ccSince(trace) {
    const started = Number(trace.started_ms);
    if (Number.isFinite(started) && started > 0) return started;
    return (trace._since ||= Date.now() - Math.max(0, Number(trace.elapsed_ms) || 0));
  }

function ccHeadline(items, msg) {
    const last = items[items.length - 1];
    if (!last || last.type !== "tool") return "";
    const activity = msg?.id === deps.activeRun?.message_id ? deps.activeRun?.activity : msg?._activity;
    const busy = items.some((item) => item.type === "tool" && ccRunning(item.entry.trace));
    if (activity?.phase ? activity.phase !== "tools" : !busy) return "";
    return ccLiveText(last.entry.trace);
  }

function ccLiveText(trace, cap) {
    if (!CC_LIVE_TOOLS.has(trace && trace.name)) return "";
    const description = deps.ccFlat(trace.description);
    const text = description ? deps.ccRunningForm(description) ?? description : ccActivityText(trace, cap);
    return text ? text.charAt(0).toUpperCase() + text.slice(1) : "";
  }

function ccElapsedText(since) {
    const ms = Date.now() - since;
    return ms >= 2000 ? ` ${deps.ccDuration(ms)}` : "";
  }

function ccShellSuffix(since, lines) {
    const seconds = Math.floor((Date.now() - since) / 1000);
    if (seconds < 2) return "";
    const took = deps.ccDuration(seconds * 1000);
    return lines > 0 ? ` (${took}, ${lines} ${lines === 1 ? "line" : "lines"})` : ` (${took})`;
  }

function ccThinkClock(base, since) {
    return deps.ccDuration(Math.max(1000, base + (since ? Date.now() - since : 0)));
  }

function syncConsoleClocks(root) {
    root.querySelectorAll("[data-cc-clock]").forEach((el) => {
      const since = Number(el.dataset.since) || 0;
      const kind = el.dataset.ccClock;
      const text = kind === "think" ? ccThinkClock(Number(el.dataset.base) || 0, since)
        : kind === "work" ? deps.ccDuration(Math.max(1000, (Number(el.dataset.base) || 0) + (since ? Date.now() - since : 0)))
        : kind === "suffix" ? ccShellSuffix(since, Number(el.dataset.lines) || 0)
        : ccElapsedText(since);
      FuseChatDOM.setText(el, text);
    });
  }

// The live clock asks workClocksLive, then syncWorkClocks, on each tick:
// one search of the page serves both.
let workClocks = null;
function liveWorkClocks() {
    if (!workClocks) {
      workClocks = document.querySelectorAll('[data-cc-clock="work"]');
      queueMicrotask(() => { workClocks = null; });
    }
    return workClocks;
  }

function workClocksLive() {
    return liveWorkClocks().length > 0;
  }

function syncWorkClocks() {
    liveWorkClocks().forEach((el) => {
      const base = Number(el.dataset.base) || 0;
      const since = Number(el.dataset.since) || 0;
      const text = deps.ccDuration(Math.max(1000, base + (since ? Date.now() - since : 0)));
      FuseChatDOM.setText(el, text);
    });
  }

// A line's own rows: its thoughts, and its calls (a collapsed call's output
// waits for its open, tool-rows.js).
function ccThoughtRowHtml(item) {
    return `<li class="chat-step is-console-thought" data-thought="${item.segmentIndex}">` +
      `<span class="chat-step-node" aria-hidden="true"></span>` +
      `<div class="chat-step-main">` +
      `<div class="chat-console-thought chat-think-markdown">${deps.renderMarkdown(item.text, false)}</div></div></li>`;
  }

function ccGroupRowHtml(item, live, openMap) {
    return item.type === "think" ? ccThoughtRowHtml(item)
      : deps.toolStepHtml(item.entry.trace, item.key, live, deps.stepOpenAt(openMap, item.key), openMap, { lazy: true });
  }

// rowsHtml: the line's rows as drawn, "" for its own line alone.
function ccGroupHtml(group, msg, live, active, openMap, thinking, rowsHtml) {
    // A live thought's line keeps the key it will have once the thought lands.
    const key = "cgroup-" + (group.items[0]?.key || `think-${group.liveThought}`);


    const open = group.items.length > 0 && group.items.some((item) => deps.stepOpenAt(openMap, "cgroup-" + item.key));
    let search = 0;
    let readOps = 0;
    let list = 0;
    let bash = 0;
    let todos = 0;
    let gitOpBash = 0;
    let thoughtMs = 0;
    let thought = false;
    let latestThought;
    let hint;
    let errored = false;
    let runningSince = 0;
    let shell = null;
    const readPaths = new Set();
    const imagePaths = new Set();
    const searchArgs = [];
    const commits = [];
    const pushes = [];
    const branches = [];
    const prs = [];
    group.items.forEach((item) => {
      if (item.type === "think") {
        thought = true;
        thoughtMs += item.ms;
        latestThought = item.text;
        return;
      }
      latestThought = undefined;
      const trace = item.entry.trace;
      const presentation = deps.toolPresentation(trace, live);
      if (presentation.failed) errored = true;
      if (presentation.running && !deps.toolBackground(trace)) {
        const since = ccSince(trace);
        runningSince = Math.max(runningSince, since);
        if (trace.name === "run_terminal_command" && (!shell || since < shell.since)) {
          const out = typeof trace.output === "string" ? trace.output.replace(/\s+$/, "") : "";
          shell = { since, lines: out ? out.split("\n").length : 0 };
        }
      }
      const cls = item.cls;
      if (cls.kind === "silent") return;
      if (cls.kind === "todo") {
        todos += 1;
        return;
      }
      if (cls.kind === "bash") {
        bash += 1;
        hint = ccShellHint(trace) || hint;
        const ops = !presentation.running && typeof trace.output === "string" ? deps.ccGitOps(deps.displayCommand(trace), trace.output) : null;
        if (ops) {
          gitOpBash += 1;
          if (ops.commit) commits.push(ops.commit);
          if (ops.push) pushes.push(ops.push);
          if (ops.branch) branches.push(ops.branch);
          if (ops.pr) prs.push(ops.pr);
        }
      } else if (cls.kind === "list") {
        list += 1;
        hint = (cls.shell ? ccShellHint(trace) : ccPathHint(trace)) || hint;
      } else if (cls.kind === "search") {
        search += 1;
        const pattern = cls.shell ? "" : deps.ccClip(deps.ccFlat(trace.pattern || trace.query), 300);
        if (pattern) {
          searchArgs.push(pattern);
          hint = `"${pattern}"`;
        }
      } else if (cls.image) {
        imagePaths.add(String(trace.path));
        hint = ccPathHint(trace) || hint;
      } else if (!cls.shell && trace.path) {
        readPaths.add(String(trace.path));
        hint = ccPathHint(trace) || hint;
      } else {
        readOps += 1;
        if (cls.shell) hint = ccShellHint(trace) || hint;
      }
    });
    if (active && thinking && !group.items.length) thought = true;
    // Path reads count distinct files (two reads of one path are one file);
    // shell reads (cat, head, …) have no path to dedupe and count their calls.
    // Both sides always count: a path read plus a shell read is two files.
    const reads = readPaths.size + readOps;
    const images = imagePaths.size;
    const shells = Math.max(0, bash - gitOpBash);
    if (!thought && !search && !reads && !images && !list && !shells && !gitOpBash && !todos) return "";

    const parts = [];
    if (thought) {
      const since = active && thinking ? thinking.since : 0;
      const clock = since
        ? `<b data-cc-clock="think" data-base="${Math.round(thoughtMs)}" data-since="${since}">${ccThinkClock(thoughtMs, since)}</b>`
        : `<b>${ccThinkClock(thoughtMs, 0)}</b>`;
      parts.push(`${active ? "Thinking" : "Thought"} for ${clock}`);
    }
    const add = (verb, rest) => {
      const word = parts.length ? verb : verb.charAt(0).toUpperCase() + verb.slice(1);
      parts.push(rest ? `${deps.escapeHtml(word)} ${rest}` : deps.escapeHtml(word));
    };
    const bold = (text) => `<b>${deps.escapeHtml(text)}</b>`;
    for (const [kind, verb] of [["committed", "committed"], ["amended", "amended commit"], ["cherry-picked", "cherry-picked"]]) {
      const shas = commits.filter((commit) => commit.kind === kind).map((commit) => commit.sha);
      if (shas.length) add(verb, bold(shas.join(", ")));
    }
    if (pushes.length) add("pushed to", bold([...new Set(pushes)].join(", ")));
    branches.forEach((branch) => add(branch.action === "merged" ? "merged" : "rebased onto", bold(branch.ref)));
    prs.forEach((pr) => add(CC_PR_VERBS[pr.action] || pr.action, bold(pr.url && pr.url.includes("/-/merge_requests/") ? `MR !${pr.number}` : `PR #${pr.number}`)));
    if (search) add(active ? "searching for" : "searched for", `<b>${search}</b> ${search === 1 ? "pattern" : "patterns"}`);
    if (reads) add(active ? "reading" : "read", `<b>${reads}</b> ${reads === 1 ? "file" : "files"}`);
    if (images) add(active ? "viewing" : "viewed", `<b>${images}</b> ${images === 1 ? "image" : "images"}`);
    if (list) add(active ? "listing" : "listed", `<b>${list}</b> ${list === 1 ? "directory" : "directories"}`);
    if (shells) add(active ? "running" : "ran", `<b>${shells}</b> shell ${shells === 1 ? "command" : "commands"}`);
    if (todos) add(active ? "updating" : "updated", todos === 1 ? "todos" : `todos <b>${todos}</b> times`);

    const headline = active ? ccHeadline(group.items, msg) : "";
    const elapsed = active && runningSince
      ? `<span class="chat-console-dim" data-cc-clock="elapsed" data-since="${runningSince}">${ccElapsedText(runningSince)}</span>` : "";
    const label = (headline ? deps.escapeHtml(headline) : parts.join(", ")) + elapsed + (active && !headline ? "…" : "");

    let hintHtml = "";
    if (active && latestThought !== undefined) {
      hintHtml = `<span class="chat-console-thinkhint">${deps.escapeHtml(deps.ccClip(deps.ccFlat(latestThought), 3000))}</span>`;
    } else if (active) {
      const text = hint ?? (searchArgs.length ? `"${searchArgs[searchArgs.length - 1]}"` : "");
      if (text) {
        const lines = deps.ccClip(text, 700).split("\n");
        const suffix = shell
          ? `<span data-cc-clock="suffix" data-since="${shell.since}" data-lines="${shell.lines}">${ccShellSuffix(shell.since, shell.lines)}</span>` : "";
        hintHtml = lines.map((line, i) => `<span class="chat-console-hint-line">${deps.escapeHtml(line)}${i === lines.length - 1 ? suffix : ""}</span>`).join("");
      }
    }
    const hang = (body, cls = "") => `<div class="chat-console-hang${cls}"><span class="chat-console-branch" aria-hidden="true">└</span><div class="chat-console-hang-body">${body}</div></div>`;
    const rows = rowsHtml ?? group.items.map((item) => ccGroupRowHtml(item, live, openMap)).join("");
    const state = active ? `is-running${errored ? " is-errored" : ""}` : "is-done";
    // A streaming thought: the transcript fills [data-reason-preview] and
    // keeps it pinned to the newest line (thinking-disclosure.js).
    if (!group.items.length && group.liveThought !== undefined) {
      return (
        `<li class="chat-step is-console-group is-console-live-think ${state}" data-step="think-${group.liveThought}"${group.reasonIds?.length > 1 ? ` data-reason-ids="${group.reasonIds.join(",")}"` : ""}>` +
        `<span class="chat-step-node" aria-hidden="true"></span>` +
        `<div class="chat-step-main">` +
        `<div class="chat-step-head"><button type="button" class="chat-step-toggle" data-step-toggle aria-expanded="false"><span class="chat-step-label">${label}</span></button></div>` +
        `<div class="chat-think-window"><div class="chat-console-think-peek" data-reason-preview="${group.liveThought}" role="group" aria-label="Live thinking"><div class="chat-console-thought chat-think-markdown"></div></div></div>` +
        `</div></li>`
      );
    }
    return (
      `<li class="chat-step is-console-group ${state}${open ? " is-console-expanded" : ""}" data-step="${deps.escapeHtml(key)}">` +
      `<span class="chat-step-node" aria-hidden="true"></span>` +
      `<div class="chat-step-main">` +
      `<div class="chat-step-head">` + (group.items.length
        ? `<button type="button" class="chat-step-toggle" data-step-toggle aria-expanded="${open ? "true" : "false"}"><span class="chat-step-label">${label}</span></button>`
        : `<div class="chat-step-toggle"><span class="chat-step-label">${label}</span></div>`) + `</div>` +
      // A failed or interrupted member says so on its own row once the line
      // is opened; the folded line is only its summary.
      (hintHtml ? hang(hintHtml, " is-group-hint") : "") +
      `<div class="chat-console-bundle"><ol class="chat-timeline">${rows}</ol></div>` +
      `</div></li>`
    );
  }

function consoleActivityEntriesHtml(entries, msg, live, blockLive = false) {
    return consoleActivityRows(entries, msg, live, blockLive).map((row) => row.html()).join("");
  }

// A block's rows, each with its key (its data-step), what it is drawn from
// (sig) and how to draw it, so the transcript draws again only the rows that
// changed. A summary line also lists its own rows; html(false) draws its line
// alone, shellSig is what that line is drawn from.
function consoleActivityRows(entries, msg, live, blockLive = false) {
    const stepOpen = msg.stepOpen || {};
    const times = deps.consoleFreezeThoughtTimes(msg, live);
    const segs = deps.assistantSegments(msg);
    let lastReasonIndex = -1;
    segs.forEach((seg, index) => { if (seg && seg.type === "reasoning") lastReasonIndex = index; });
    const phase = deps.runPhase(msg);
    const streamingLast = Boolean(live && lastReasonIndex >= 0 && !segs.some((seg, index) => index > lastReasonIndex) && phase !== "calling" && phase !== "tools");
    const rows = [];

    let group = null;
    let thinking = null;
    const flush = () => {
      if (group) rows.push(group);
      group = null;
    };
    // Tail: the burst line above folds a block's calls, so every call prints
    // on its own row. A silent call (search_tools) stays hidden unless it was
    // cut short: then it says what the run was doing.
    const holds = (entry, cls) => cls.kind !== "silent" || deps.toolPresentation(entry.trace, live).interrupted;
    let i = 0;
    while (i < entries.length) {
      const entry = entries[i];
      // Thinking hidden: thoughts neither print nor end a line; the status
      // line says when the model is thinking.
      if (entry.type === "reasoning" && !deps.showThinking) {
        i += 1;
        continue;
      }
      if (entry.type === "reasoning") {
        const run = [entry];
        let j = i + 1;
        // A hidden call can separate two independently timed thoughts.
        while (j < entries.length && entries[j].type === "reasoning" &&
          entries[j].segmentIndex === entry.segmentIndex + run.length) run.push(entries[j++]);
        i = j;
        const last = run[run.length - 1];
        const streamingThought = streamingLast && last.segmentIndex === lastReasonIndex;
        // Console: a thought after calls ends the line, where Claude Code
        // ends one at narration (the API marks such thinking as narration).
        if (group && (streamingThought || run.some((item) => String(item.text || "").trim()))) {
          group.endedByThought = true;
          flush();
        }
        if (streamingThought) {
          const clock = msg._thoughtClock || { liveStart: 0 };
          thinking = { since: Date.now() - Math.max(0, (deps.liveElapsedSeconds(msg, live) || 0) * 1000 - (clock.liveStart || 0)) };
          // Console: the line it ended stays settled, so the thought's
          // clock runs on a line of its own (Claude Code runs it on the
          // live line, which a thought does not end there).
          // Also after a call on its own row (running, or the newest one).
          rows.push({ items: [], liveThought: last.segmentIndex, reasonIds: run.map((item) => item.segmentIndex) });
          continue;
        }
        const text = run.map((item) => String(item.text || "").trim()).filter(Boolean).join("\n\n");
        if (!text) continue;
        const key = `think-${last.segmentIndex}`;
        (group ||= { items: [] }).items.push({ type: "think", key, text, ms: times[key] || 1000, segmentIndex: last.segmentIndex });
        continue;
      }
      i += 1;
      // A sentence that rode the strip's second line keeps its place here.
      if (entry.type === "content") {
        flush();
        rows.push({ say: entry });
        continue;
      }
      if (entry.type !== "tool") continue;
      const key = deps.toolKey(entry.trace, entry.index);
      // run_code's calls follow it (chat_output.py orders them) and hang under it.
      if (entry.trace.name === "run_code") {
        const calls = [];
        while (i < entries.length && entries[i].type === "tool" && entries[i].trace.parent === entry.trace.id) {
          const call = entries[i++];
          calls.push({ trace: call.trace, key: deps.toolKey(call.trace, call.index) });
        }
        flush();
        rows.push({ entry, key, calls, promotedCalls: entry.promotedCalls || [] });
        continue;
      }
      const cls = deps.ccToolClass(entry.trace);
      if (cls && !holds(entry, cls)) {
        (group ||= { items: [] }).items.push({ type: "tool", entry, cls, key });
        continue;
      }
      flush();
      // Skills loaded together: a line that counts them, then each skill's
      // own row with └ for its verb.
      if (entry.trace.name === "load_skill" && !entry.trace.path) {
        const skills = [{ entry, key }];
        while (i < entries.length && entries[i].type === "tool" && entries[i].trace.name === "load_skill" && !entries[i].trace.path) {
          const next = entries[i++];
          skills.push({ entry: next, key: deps.toolKey(next.trace, next.index) });
        }
        if (skills.length > 1) {
          rows.push({ skills });
          continue;
        }
      }
      // Keep refusals as expandable calls: a tooltip cannot show the reason on touch.
      if (entry.trace.name === "spawn_subagent" && !deps.toolPresentation(entry.trace, live).failed) {
        const agents = [{ entry, key }];
        while (i < entries.length && entries[i].type === "tool" && entries[i].trace.name === "spawn_subagent" && !deps.toolPresentation(entries[i].trace, live).failed) {
          const next = entries[i++];
          agents.push({ entry: next, key: deps.toolKey(next.trace, next.index) });
        }
        if (agents.length > 1) {
          rows.push({ agents });
          continue;
        }
      }
      rows.push({ entry, key });
    }
    flush();
    const lastRow = rows[rows.length - 1];
    // A call is drawn from its fields and from how it shows now: its state
    // can follow the run's (a stop), not only its own.
    const callSig = (trace) => `${deps.tracesSig([trace])}:${deps.toolPresentation(trace, live).state}`;
    const callRow = (item) => ({ key: item.key, sig: callSig(item.entry.trace), html: () => ccGroupRowHtml(item, live, stepOpen) });
    return rows.flatMap((row) => {
      if (row.say) {
        const text = String(row.say.text || "").trim();
        return { key: `say-${row.say.segmentIndex}`, sig: text,
          html: () => `<li class="chat-step is-tail-say" data-step="say-${row.say.segmentIndex}">${deps.renderMarkdown(text, false)}</li>` };
      }
      if (row.skills) {
        return [{ key: `skills-${row.skills[0].key}`, sig: row.skills.map(({ entry }) => callSig(entry.trace)).join(","), html: () => skillsHeadHtml(row.skills, live) },
          ...row.skills.map(({ entry, key }) => ({ key, sig: `${callSig(entry.trace)}:skill`,
            html: () => deps.toolStepHtml(entry.trace, key, live, deps.stepOpenAt(stepOpen, key), stepOpen, { lazy: true, line: skillLine(entry.trace) }) }))];
      }
      if (row.agents) {
        return { key: `agents-${deps.executionIdentity(row.agents[0].entry.trace)}`, sig: row.agents.map(({ entry }) => callSig(entry.trace)).join(","),
          html: () => deps.ccAgentsGroupHtml(row.agents, live) };
      }
      // A script starts folded like any row, running or not: its line counts
      // its calls as they come, so it never opens and then folds by itself.
      if (row.calls) {
        return { key: row.key, sig: [row.entry.trace, ...row.calls.map((call) => call.trace), ...row.promotedCalls].map(callSig).join(","),
          html: () => deps.toolStepHtml(row.entry.trace, row.key, live, deps.stepOpenAt(stepOpen, row.key), stepOpen, { calls: row.calls, promotedCalls: row.promotedCalls }) };
      }
      if (!row.items) return callRow(row);
      const current = row === lastRow && !row.endedByThought;
      // Console keeps calls off a live line, so only a thought makes it live.
      const active = Boolean(blockLive && current && ((row.liveThought !== undefined)));
      const items = row.items.map((item) => item.type === "think"
        ? { key: `thought-${item.segmentIndex}`, sig: `${item.ms}:${item.text}`, html: () => ccThoughtRowHtml(item) }
        : callRow(item));
      // A live line also reads the run's phase (ccHeadline); its clocks tick on their own.
      const shellSig = `${active}|${active ? deps.runPhase(msg) : ""}|${Boolean(current && thinking)}|${row.liveThought}|${items.map((item) => item.sig).join(",")}`;
      return {
        key: row.items.length ? `cgroup-${row.items[0].key}` : `think-${row.liveThought}`,
        sig: shellSig,
        shellSig,
        rows: items,
        html: (nested = true) => ccGroupHtml(row, msg, live, active, stepOpen, current ? thinking : null, nested ? items.map((item) => item.html()).join("") : ""),
        inner: (li) => li.querySelector(":scope > .chat-step-main > .chat-console-bundle > .chat-timeline"),
      };
    });
  }

// The line over skills loaded together: skill, then how many.
function skillsHeadHtml(run, live) {
    const running = run.some(({ entry }) => deps.toolPresentation(entry.trace, live).running);
    const state = running ? "running" : "done";
    const line = `<span class="chat-console-call"><span class="chat-tool-action">skill</span><span class="chat-console-paren">(</span>` +
      `<span class="chat-console-val">${skillTally(run.map(({ entry }) => entry.trace))}</span><span class="chat-console-paren">)</span></span>`;
    return (
      `<li class="chat-step is-console-call is-skill is-${state}" data-tool="load_skill" data-state="${state}" data-step="skills-${deps.escapeHtml(run[0].key)}">` +
      `<span class="chat-step-node" aria-hidden="true"></span><div class="chat-step-main">${deps.toolHeadHtml({ line, expandable: false, contextHost: "" })}</div></li>`
    );
  }

// One of them: └ where the verb goes, then its name.
function skillLine(trace) {
    return `<span class="chat-console-call"><span class="chat-tool-action is-branch">└</span><span class="chat-console-paren">(</span>` +
      `<span class="chat-console-val">${deps.escapeHtml(deps.ccFlat(trace.preview) || "skill")}</span><span class="chat-console-paren">)</span></span>`;
  }

const CC_PR_VERBS = { created: "created", edited: "edited", merged: "merged", commented: "commented on", closed: "closed",
    reopened: "reopened", ready: "marked ready", draft: "marked draft", "auto-merge-enabled": "enabled auto-merge on",
    "auto-merge-disabled": "disabled auto-merge on" };

const CC_LIVE_TOOLS = new Set(["run_terminal_command", "read_file", "grep", "glob", "list_dir"]);

  return { ccTurnLineHtml, ccShellHint, ccPathHint, ccActivityText, ccRunning, ccSince, ccHeadline, ccLiveText, ccElapsedText, ccShellSuffix, ccThinkClock, syncConsoleClocks, workClocksLive, syncWorkClocks, ccGroupHtml, consoleActivityEntriesHtml, consoleActivityRows, CC_PR_VERBS, CC_LIVE_TOOLS };
}
