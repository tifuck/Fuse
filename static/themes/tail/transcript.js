import { projectAssistantSegments } from '../../chat/traces/rows.js';
import { transcriptTools } from '../../chat/traces/semantics.js';

// transcript presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
const ARTIFACT_VERBS = { create_artifact: "Created", update_artifact: "Updated", edit_artifact: "Edited" };

// One card per artifact a reply made or changed, from its latest call there.
// The call row says where it happened; the card is what the reader got. An
// inline artifact being written holds its place while it is drawn.
function artifactCards(traces) {
    const byId = new Map();
    traces.forEach((trace) => {
      if (trace && trace.status === "running" && trace.name === "create_artifact" && trace.display === "inline") {
        byId.set("draft:" + trace.id, { id: "", draft: true, display: "inline", title: trace.title || "the chart" });
        return;
      }
      const verb = trace && trace.status === "done" && ARTIFACT_VERBS[trace.name];
      const id = verb ? String(trace.identifier || "") : "";
      if (!/^[A-Za-z0-9_-]{8,64}$/.test(id)) return;
      byId.delete(id);
      byId.set(id, { id, verb, title: trace.title || "Artifact", version: trace.version, format: trace.format || "", gone: trace.artifact_gone || "", display: trace.display || "" });
    });
    return [...byId.values()];
  }

function artifactCardHtml(card) {
    const meta = card.gone ? (card.gone === "archived" ? "Archived" : "Deleted")
      : [card.verb, card.version != null ? `v${card.version}` : "", card.format === "markdown" ? "Markdown" : ""].filter(Boolean).join(", ");
    const icon = deps.STEP_ICONS.artifact;
    if (card.gone) {
      return `<div class="chat-artifact-card is-gone">` +
        `<span class="chat-artifact-card-icon" aria-hidden="true">${icon}</span>` +
        `<span class="chat-artifact-card-copy"><span class="chat-artifact-card-title">${deps.escapeHtml(card.title)}</span>` +
        `<span class="chat-artifact-card-meta">${meta}</span></span></div>`;
    }
    return `<button type="button" class="chat-artifact-card" data-open-artifact="${deps.escapeHtml(card.id)}" aria-label="Open artifact ${deps.escapeHtml(card.title)}">` +
      `<span class="chat-artifact-card-icon" aria-hidden="true">${icon}</span>` +
      `<span class="chat-artifact-card-copy"><span class="chat-artifact-card-title">${deps.escapeHtml(card.title)}</span>` +
      `<span class="chat-artifact-card-meta">${deps.escapeHtml(meta)}</span></span>` +
      `<span class="chat-artifact-card-open" aria-hidden="true">Open ↗</span></button>`;
  }

// An inline artifact: its page in the reply, as tall as it says (the
// runtime sizes the frame from the page's size messages), and a caption.
function inlineArtifactHtml(card) {
    const title = deps.escapeHtml(card.title);
    if (card.draft) return `<figure class="chat-artifact-inline is-drawing" aria-busy="true"><div class="chat-artifact-inline-wait">Drawing ${title}…</div></figure>`;
    const inline = deps.artifactInline;
    const id = deps.escapeHtml(card.id);
    const version = deps.escapeHtml(String(card.version ?? ""));
    const height = inline.height(card.id, card.version);
    return `<figure class="chat-artifact-inline" data-artifact-inline="${id}">` +
      `<iframe class="chat-artifact-inline-frame" data-artifact-inline-frame data-id="${id}" data-version="${version}" src="${deps.escapeHtml(inline.url(card.id, card.version))}" title="${title}" sandbox="allow-scripts allow-forms allow-modals allow-downloads" allow="clipboard-write" referrerpolicy="no-referrer" loading="lazy"${height ? ` style="height:${height}px"` : ""}></iframe>` +
      `<figcaption class="chat-artifact-inline-cap"><span class="chat-artifact-inline-icon" aria-hidden="true">${deps.STEP_ICONS.artifact}</span>` +
      `<span class="chat-artifact-inline-title">${title}</span><span class="chat-artifact-inline-note" data-artifact-inline-note hidden></span>` +
      `<button type="button" class="chat-artifact-inline-open" data-open-artifact="${id}" aria-label="Open artifact ${title}">Open ↗</button></figcaption></figure>`;
  }

// A line holding nothing but a link to an artifact that has a card here only
// repeats the card (models put one there, as the tools used to ask).
function dropCardLinks(text, ids) {
    if (!ids.size || !text.includes("/a/")) return text;
    return text.replace(/^[ \t>*_-]*\[[^\]\n]*\]\((?:https?:\/\/[^)\s]+)?\/a\/([A-Za-z0-9_-]{8,64})\)[ \t*_.]*$/gm,
      (line, id) => (ids.has(id) ? "" : line));
  }

function activityEntriesHtml(entries, msg, live, blockKey, blockLive = false) {
    return deps.consoleActivityEntriesHtml(entries, msg, live, blockLive);

  }

// Tail: a burst of work is one strip. While it runs, line one is a tick per
// call (tall: it changed a file, failed or is running), the count and the
// turn's clock, and line two the newest thing that happened: a call, or a
// sentence of narration riding along. Settled, line two folds away and line
// one sums the burst up: how long, how many calls, what changed, what failed.
// The strip opens the calls. A burst without calls prints bare.
function burstHtml(entries, msg, blockLive, live, open, aid, last, kind) {
    const traces = entries.filter((entry) => entry.type === "tool").map((entry) => entry.trace);
    // A run_code's own calls are inside its call (its row counts them, its
    // time holds theirs): only what they changed adds up here.
    const shows = (trace) => !trace.parent && deps.ccToolClass(trace)?.kind !== "silent";
    const calls = traces.filter(shows);
    if (!calls.length) return "";
    let plus = 0, minus = 0, failed = 0, ms = 0;
    // The calls that changed a file, a run_code for the edits its code made.
    const changed = new Set();
    const files = new Set();
    for (const trace of traces) {
      const p = deps.toolPresentation(trace, live);
      if ((trace.name !== "search_replace" && trace.name !== "write_file") || p.failed || p.running) continue;
      const counts = deps.consoleEditCounts(trace);
      plus += counts.added;
      minus += counts.removed;
      files.add(String(trace.path || trace.id));
      changed.add(trace.parent ? traces.find((t) => t.id === trace.parent) : trace);
    }
    const ticks = calls.map((trace) => {
      const p = deps.toolPresentation(trace, live);
      // A call the step gate held back did not run, so it did not fail.
      const bad = trace.kind !== "not_run" && (p.failed || (trace.name === "run_terminal_command" && p.state === "warning" &&
        deps.ccExitMeaning(deps.displayCommand(trace), deps.shellExitCode(trace)).isError));
      // A copy changed files on the hosts it went to.
      const change = changed.has(trace) || (trace.name === "copy_file" && !p.failed);
      if (bad) failed += 1;
      const took = Number(trace.latency_ms ?? trace.duration_ms);
      if (Number.isFinite(took) && took > 0) ms += took;
      return `<i class="${p.running ? "is-live" : bad ? "is-bad" : p.interrupted ? "is-stop" : change ? "is-change" : trace.name === "run_terminal_command" ? "is-run" : ""}"></i>`;
    });
    // A long burst keeps its newest ticks and every failed or stopped one;
    // the count still says how many ran.
    const marked = (tick) => /"is-(?:bad|stop)"/.test(tick);
    let room = Math.max(0, 40 - ticks.filter(marked).length);
    const shown = ticks.reduceRight((kept, tick) => (marked(tick) || room-- > 0 ? [tick, ...kept] : kept), []).join("");
    const count = `${calls.length} ${calls.length === 1 ? "call" : "calls"}`;
    let head, clock = "", title = "";
    if (blockLive) {
      const base = Math.round((deps.liveElapsedSeconds(msg, true) || 0) * 1000);
      head = `<span class="tail-burst-count">${count}</span>`;
      clock = `<span class="tail-burst-clock" data-cc-clock="work" data-base="${base}" data-since="${Date.now()}">${deps.escapeHtml(deps.ccDuration(Math.max(1000, base)))}</span>`;
    } else {
      // The turn's last burst carries the turn's time and how it ended.
      const tone = last && msg.stopped ? "stop" : last && msg.error ? "fail" : "ok";
      const took = last && msg.elapsedMs != null ? Number(msg.elapsedMs) : ms;
      const edits = `${plus ? `<span class="tail-plus">+${plus}</span>` : ""}${minus ? ` <span class="tail-minus">−${minus}</span>` : ""}`;
      head = `<span class="tail-burst-sum">` +
        `<span><span class="tail-burst-mark is-${tone}">${{ ok: "✓", fail: "×", stop: "■" }[tone]}</span>${took >= 1000 ? ` <b>${deps.escapeHtml(deps.ccDuration(took))}</b>` : ""}</span>` +
        `<span class="tail-burst-calls">${count}</span>` +
        (files.size ? `<span><span class="tail-burst-files">${files.size} ${files.size === 1 ? "file" : "files"} </span>${edits}</span>` : "") +
        (failed ? `<span class="tail-fail">${failed} failed</span>` : "") + `</span>`;
      if (last && msg.endedAt) title = [msg.model ? deps.modelName(msg.model) : "", deps.ccDoneAt(msg.endedAt)].filter(Boolean).join(", ");
    }
    // The live strip replaces the dock. A pending edit has no trace yet.
    const now = kind === "preparing-edit"
      ? '<span class="tail-now" data-content-key="preparing-edit"><span class="tail-now-verb">preparing edit</span></span>'
      : nowHtml(entries, live, shows);
    return `<button type="button" class="tail-burst" data-activity-summary aria-expanded="${open ? "true" : "false"}" aria-controls="${aid}"${title ? ` title="${deps.escapeHtml(title)}"` : ""}>` +
      `<span class="tail-burst-l1"><span class="tail-burst-chev" aria-hidden="true">${blockLive ? '<i class="tail-dot"></i>' : deps.STEP_CHEVRON}</span>` +
      `<span class="tail-ticks" aria-hidden="true">${shown}</span>${head}<span class="tail-burst-stat">${clock}</span></span>` +
      // Kept once settled, so it folds away rather than vanishing.
      `<span class="tail-burst-l2"${blockLive ? "" : ' aria-hidden="true"'}><span class="tail-burst-l2-in">${now}</span></span></button>`;
  }

// Line two of a strip: the newest call or sentence. Each gets its own node
// (data-content-key), so a new one rolls in and an update to it does not.
function nowHtml(entries, live, shows) {
    const entry = [...entries].reverse().find((item) => item.type === "tool" ? shows(item.trace)
      : item.type === "content" ? String(item.text || "").trim() : item.type === "reasoning");
    if (!entry) return "";
    if (entry.type !== "tool") {
      const say = entry.type === "content" ? deps.ccFlat(entry.text).replace(/`([^`]*)`/g, "$1") : "thinking";
      return `<span class="tail-now is-say" data-content-key="now-${entry.segmentIndex}"><span class="tail-now-subj">${deps.escapeHtml(say)}</span></span>`;
    }
    const trace = entry.trace;
    const p = deps.toolPresentation(trace, live);
    // A path keeps its file name: the folders give way first.
    const path = ["read_file", "write_file", "search_replace", "list_dir"].includes(trace.name) ? deps.compactPath(trace.path || ".", trace) : "";
    const cut = path.lastIndexOf("/") + 1;
    const subject = path
      ? `<span class="tail-now-subj is-path"><span class="tail-now-dir">${deps.escapeHtml(path.slice(0, cut))}</span><span class="tail-now-file">${deps.escapeHtml(path.slice(cut))}</span></span>`
      : `<span class="tail-now-subj">${deps.escapeHtml((trace.name === "run_terminal_command" && deps.ccFlat(trace.description)) || deps.ccFlat(deps.toolSubject(trace)))}</span>`;
    let result = "";
    if (trace.kind === "not_run") result = "not run";
    else if (p.failed) result = '<span class="tail-fail">failed</span>';
    else if (p.state === "done" && trace.name === "write_file") result = deps.consoleResultLine(trace, p);
    else if (p.state === "done" && trace.name === "search_replace") {
      const counts = deps.consoleEditCounts(trace);
      result = `${counts.added ? `<span class="tail-plus">+${counts.added}</span>` : ""}${counts.removed ? ` <span class="tail-minus">−${counts.removed}</span>` : ""}`;
    }
    const verb = trace.name === "search_replace" && p.running && trace.status !== "queued" ? "editing" : deps.consoleVerb(trace.name, trace);
    return `<span class="tail-now" data-content-key="now-${deps.escapeHtml(String(trace.id))}"><span class="tail-now-verb">${deps.escapeHtml(verb)}</span>` +
      `${subject}${result ? `<span class="tail-now-res">${result}</span>` : ""}</span>`;
  }

function activityBlockHtml(entries, msg, live, blockIndex, showElapsed, turnLive = live, stepsHtml = null) {
    const key = String(blockIndex);
    const aid = "chat-activity-" + ++deps.activitySeq;
    const traces = entries.filter((entry) => entry.type === "tool").map((entry) => entry.trace);
    const reasoning = entries.filter((entry) => entry.type === "reasoning").map((entry) => entry.text).join("");
    const groups = deps.groupTraces(traces);
    const waiting = live && !entries.length;
    if (waiting) return "";
    const blockMsg = { ...msg, reasoning, content: "" };
    const kind = deps.activityKind(blockMsg, groups, live);
    const stepLive = turnLive || Boolean(msg.tools_live);
    const steps = stepsHtml ?? activityEntriesHtml(entries, msg, stepLive, key, live);
    // A burst is folded until its line is opened (assistant-disclosure.js).
    // It is known by its first call (else its first segment), which stays put
    // when the blocks before it change; its index does not.
    const burst = "burst-" + (traces[0]?.id || `seg-${entries[0]?.segmentIndex}`);
    const open = Boolean(msg.stepOpen?.[burst]);
    const summary = burstHtml(entries, msg, live, stepLive, open, aid, showElapsed, kind);
    const classes = ["chat-activity"];
    if (open || !summary) classes.push("is-open");
    // A model wait/background handoff must not hide already-rendered tools.
    if (kind) classes.push(kind === "waiting" ? "is-pending-phase" : `is-${kind}`);
    if (!summary) classes.push("is-bare");
    else if (live) classes.push("tail-live");
    if (!live && msg.stopped) classes.push("is-stopped");
    if (!live && msg.error) classes.push("is-failed");
    return (
      `<section class="${classes.join(" ")}" data-activity data-activity-block="${key}" data-burst="${deps.escapeHtml(burst)}">` +
      summary +
      `<div class="chat-activity-panel" id="${aid}" role="region" aria-label="Activity details"><div class="chat-activity-panel-inner"><ol class="chat-timeline">${steps}</ol></div></div>` +
      "</section>"
    );
  }

// A row of an activity block on the page, by the key its descriptor carries
// (activity-groups.js consoleActivityRows): its data-step, a thought inside a
// line by its data-thought.
function rowKey(el) {
    return el.dataset.step ?? (el.dataset.thought != null ? `thought-${el.dataset.thought}` : "");
  }

// The one element some markup draws, or null when it draws none or several.
function oneElement(html) {
    const fresh = document.createElement("template");
    fresh.innerHTML = html;
    return fresh.content.childElementCount === 1 ? fresh.content.firstElementChild : null;
  }

// A row keeps what it was drawn from (_rowSig, and a line's own text in
// _shellSig), and so do the rows inside a line.
function stampRows(el, row) {
    el._rowSig = row.sig;
    el._shellSig = row.shellSig;
    const list = row.rows && row.inner(el);
    if (list) stampList(list, row.rows);
  }

function stampList(list, rows) {
    const byKey = new Map(rows.map((row) => [row.key, row]));
    for (const el of list.children) {
      const row = byKey.get(rowKey(el));
      if (row) stampRows(el, row);
    }
  }

// Only the rows that changed are drawn again: a new call adds its row, a call
// that settles redraws its own, and every other row keeps its node (with its
// open state, scroll offsets and focus). A line whose own text reads the same
// keeps it and patches only the rows under it. False when the page's rows do
// not match the descriptors (an unkeyed or repeated row, one that draws as
// several elements): the caller then draws the whole block.
function patchRows(list, rows) {
    const old = new Map();
    for (const el of list.children) {
      const key = rowKey(el);
      if (!key || old.has(key)) return false;
      old.set(key, el);
    }
    // Rows that draw nothing (a line of hidden calls) are remembered too, so
    // they are not drawn again to find that out.
    const empty = list._emptyRows || new Map();
    list._emptyRows = new Map();
    const drop = (el) => { deps.transcriptDomOptions.dispose(el); el.remove(); };
    const next = [];
    for (const row of rows) {
      let el = old.get(row.key);
      old.delete(row.key);
      if (el ? el._rowSig === row.sig : empty.get(row.key) === row.sig) {
        if (el) next.push(el);
        else list._emptyRows.set(row.key, row.sig);
        continue;
      }
      const inner = el && row.rows && row.inner(el);
      if (inner) {
        if (el._shellSig !== row.shellSig) {
          const shell = oneElement(row.html(false));
          if (!shell || rowKey(shell) !== row.key) return false;
          FuseChatDOM.patch(el, shell, { ...deps.transcriptDomOptions, island: (node) => node === inner || deps.transcriptDomOptions.island(node) });
        }
        if (!patchRows(inner, row.rows)) return false;
        el._rowSig = row.sig;
        el._shellSig = row.shellSig;
      } else {
        const html = row.html();
        if (!html) {
          if (el) drop(el);
          list._emptyRows.set(row.key, row.sig);
          continue;
        }
        const fresh = oneElement(html);
        if (!fresh || rowKey(fresh) !== row.key) return false;
        if (el) FuseChatDOM.patch(el, fresh, deps.transcriptDomOptions);
        else el = fresh;
        stampRows(el, row);
      }
      next.push(el);
    }
    // Gone rows leave first, so the rows that stay are never moved (a moved
    // node loses its scroll offsets and focus).
    old.forEach(drop);
    let cursor = list.firstElementChild;
    for (const el of next) {
      if (el === cursor) cursor = cursor.nextElementSibling;
      else list.insertBefore(el, cursor);
    }
    return true;
  }

// The reply's own parts, found once: a search for one that sits after the
// flow walked every row of the flow first, on every repaint.
function replyParts(article) {
    const find = (name) => article.querySelector(`[${name}]`);
    return { flow: find("data-flow"), err: find("data-err"), foot: find("data-foot"), meta: find("data-meta"), notice: find("data-notice"),
      citations: find("data-citations"), sourceGrid: find("data-source-grid"), sourceCount: find("data-source-count"),
      inline: find("data-artifact-inline-list"), cards: find("data-artifact-cards"), errActions: find("data-err-actions"),
      speak: find("data-speak") };
  }

// A live thought is marked clipped once it outgrows its window. Its size is
// read here, after layout, where reading forces none: read right after its
// text was written, it forced a layout on every streamed frame.
let clipObserver = null;
function watchClip(peek) {
    if (!peek._live) {
      peek.classList.remove("is-clipped");
      // A settled thought is not watched: the observer would keep it after it leaves.
      if (peek._clipWatched) {
        peek._clipWatched = false;
        clipObserver.unobserve(peek);
        if (peek.firstElementChild) clipObserver.unobserve(peek.firstElementChild);
      }
      return;
    }
    if (peek._clipWatched) return;
    peek._clipWatched = true;
    clipObserver ||= new ResizeObserver((entries) => entries.forEach(({ target }) => {
      const box = target.closest("[data-reason-preview]");
      if (!box?.isConnected) {
        clipObserver.unobserve(target);
        if (box) box._clipWatched = false;
        return;
      }
      box.classList.toggle("is-clipped", Boolean(box._live) && box.scrollHeight > box.clientHeight + 1);
    }));
    clipObserver.observe(peek);
    if (peek.firstElementChild) clipObserver.observe(peek.firstElementChild);
  }

// Run notices (provider retries, cut-off calls, limits) sit where they
// happened; only a trailing run of them is passed in, newest line bright.
function noticeBlockHtml(lines, live) {
    return `<ul class="chat-notice${live ? " is-live" : ""}" data-run-notice role="status" aria-label="Fuse status">` +
      lines.map((line, i) => `<li class="chat-notice-line${live && i === lines.length - 1 ? " is-current" : ""}">${deps.escapeHtml(line)}</li>`).join("") +
      "</ul>";
  }

function markerBlockHtml(block) {
    if (block.markerKind === "resume") {
      return `<ul class="chat-notice" data-resume-marker role="status" aria-label="Fuse status"><li class="chat-notice-line">${deps.escapeHtml(block.text)}</li></ul>`;
    }
    return deps.compactionMarkHtml(block.text, block.summary);
  }

// Background results handed to the model mid-reply: the same rows a wake
// turn shows for them (consoleAutoStepsHtml), at the point they landed.
function deliveryBlockHtml(block, msg) {
    const steps = deps.consoleAutoStepsHtml({ autoSteps: block.results, stepOpen: msg.stepOpen });
    return `<div class="chat-auto-steps is-delivery" data-delivery="${block.segmentIndex}" role="group" aria-label="Background results"${steps ? "" : " hidden"}>` +
      `<ol class="chat-timeline">${steps}</ol></div>`;
  }

function visibleAssistantError(msg) {
    if (!msg.error) return "";
    const index = deps.messages.findIndex(item => item === msg || (msg.id && item.id === msg.id));
    if (index >= 0 && deps.messages.slice(index + 1).some(item => item.role === "user")) return "";
    return String(msg.error).replace(/\s+/g, " ").trim();
  }

function syncNotices(box, lines, live) {
    if (!box) return;
    const key = lines.join("\n") + "\0" + (live ? 1 : 0);
    if (box._key === key) return;
    box._key = key;
    box.hidden = !lines.length;
    box.classList.toggle("is-live", Boolean(live));
    box.innerHTML = lines.map((line, i) =>
      `<li class="chat-notice-line${live && i === lines.length - 1 ? " is-current" : ""}">${deps.escapeHtml(line)}</li>`).join("");
  }

function updateAssistant(article, msg, live) {
    // Off-screen historical responses are hydrated from the latest message
    // object when they enter the viewport, rather than on every sync event.
    if (!article || article.hasAttribute("data-deferred-message")) return;
    // Drawn here, so the runtime's unchanged-reply skip (transcript/paint.js) must not trust its key.
    article._paintKey = null;
    if (deps.log.contains(article) && article.dataset.messageId && article.dataset.messageId !== msg.id) { deps.pendingFullPaint = true; return; }
    article._rebind?.(msg);
    if (deps.toolMotions.has(article)) { deps.motionPaints.set(article, { msg, live }); return; }
    if (deps.toolGestureOwner === article && article.isConnected) {
      deps.pendingToolPaint = { article, msg, live };
      return;
    }
    const own = article._parts ||= replyParts(article);
    const { flow, err, foot, meta } = own;
    // A collapsed call's output is drawn as the call opens (tool-rows.js
    // fillLazyBody), before the disclosure handler measures or tails it.
    if (!article._lazyBodies) {
      article._lazyBodies = true;
      article.addEventListener("click", (event) => {
        const li = event.target.closest?.("[data-step]");
        if (li && event.target.closest("[data-step-toggle], .chat-console-hang")) deps.fillLazyBody(li);
      }, true);
    }
    const traces = transcriptTools(msg.tools);
    const isNotice = (part) => part && part.type === "marker" && part.kind === "notice";
    const hasMarker = Array.isArray(msg.segments) && msg.segments.some((part) => part && ((part.type === "marker" && !isNotice(part)) || part.type === "delivery"));
    const errText = visibleAssistantError(msg);
    const segments = deps.assistantSegments(msg);
    // A run notice is status for the step it interrupted: shown while nothing
    // has followed it in a live turn, or beside the failure it ended in.
    let noticeFrom = segments.length;
    while (noticeFrom && isNotice(segments[noticeFrom - 1])) noticeFrom -= 1;
    const showNotices = Boolean(live || errText);
    const runNotices = showNotices ? segments.slice(noticeFrom).map((part) => part.text || "").filter(Boolean) : [];
    // msg.notice holds end-of-turn status (interrupted, stalled). A plain
    // "Stopped." is left out: the turn line already says Stopped.
    // Older messages also kept every retry line there, so it shows only on a
    // turn that is live or did not finish cleanly.
    const noticeLines = live || errText || msg.stopped
      ? String(msg.notice || "").split("\n").map((line) => line.trim()).filter((line) => line && line !== "Stopped.")
      : [];
    const hasOutput = Boolean((msg.content || "").trim() || (msg.reasoning || "").trim() || errText || noticeLines.length || runNotices.length || traces.length || msg.permissions?.length || hasMarker);
    article.hidden = !hasOutput;
    const sourceMap = new Map();
    traces.forEach((trace) => {
      const rows = trace.results || (trace.name === "fetch_url" && trace.status === "done" && trace.url ? [{ url: trace.url, status: "read" }] : []);
      rows.filter((row) => /^https?:/i.test(deps.safeUrl(row.url))).forEach((row) => {
        const prior = sourceMap.get(row.url) || {};
        sourceMap.set(row.url, { ...prior, ...row, status: prior.status === "read" || row.status === "read" || trace.name === "fetch_url" ? "read" : "found" });
      });
    });
    const content = String(msg.content || "");
    const sources = [...sourceMap.values()].map((row) => ({ ...row, cited: content.includes(row.url) }));
    const citations = own.citations;
    const inActivity = Boolean(traces.length);
    // Hidden states are compared before they are written: a streamed frame
    // repeats them all, and a repeated write is still a DOM mutation.
    const noCitations = inActivity || !sources.length || !msg.content;
    if (citations.hidden !== noCitations) citations.hidden = noCitations;
    const sourceGrid = own.sourceGrid;
    const sourceSignature = JSON.stringify(sources);
    if (sourceGrid._src !== sourceSignature) {
      sourceGrid._src = sourceSignature;
      sourceGrid.innerHTML = deps.sourceList(sources);
      own.sourceCount.textContent = `${sources.length} ${sources.length === 1 ? "source" : "sources"}`;
    }
    const catalog = sources.map((row) => row.url);
    const allCards = artifactCards(traces);
    const cardIds = new Set(allCards.map((card) => card.id).filter(Boolean));
    const isInline = (card) => card.display === "inline" && !card.gone;
    const inlineCards = allCards.filter(isInline);
    const cards = allCards.filter((card) => !isInline(card));
    const inlineEl = own.inline;
    if (inlineEl) {
      const inlineSig = JSON.stringify(inlineCards);
      if (inlineEl._sig !== inlineSig) {
        inlineEl._sig = inlineSig;
        inlineEl.innerHTML = inlineCards.map(inlineArtifactHtml).join("");
      }
      if (inlineEl.hidden !== !inlineCards.length) inlineEl.hidden = !inlineCards.length;
    }
    const cardsEl = own.cards;

    if (cardsEl) {
      const cardSig = JSON.stringify(cards);
      if (cardsEl._sig !== cardSig) {
        cardsEl._sig = cardSig;
        cardsEl.innerHTML = cards.map(artifactCardHtml).join("");
      }
      if (cardsEl.hidden !== !cards.length) cardsEl.hidden = !cards.length;
    }
    const permById = new Map((msg.permissions || []).map((perm) => [perm.id, perm]));
    const normalized = projectAssistantSegments(msg, segments, traces, deps).flatMap((entry) => {
      const { segmentIndex, part } = entry;
      if (!part) return [entry];
      if (isNotice(part)) return showNotices && segmentIndex >= noticeFrom && part.text ? [{ type: "notice", segmentIndex, text: part.text }] : [];
      if (part.type === "marker") {
        // A compaction shows only its handoff, as the first message of the
        // new session; a prune or a compaction without one shows nothing.
        const kind = part.kind || "compaction";
        if (kind === "prune" || (kind === "compaction" && !part.summary)) return [];
        return [{ type: "marker", segmentIndex, text: part.text || "", kind, summary: part.summary || "" }];
      }
      if (part.type === "permission") {
        const found = permById.get(part.id);
        if (!found || found.kind === "tool_permission") return [];
        return [{ type: "permission", segmentIndex, perm: found }];
      }
      // Thinking hidden (Show thinking, /thinking): no view prints thoughts.
      if (part.type === "reasoning" && !deps.showThinking) return [];
      if (part.type === "reasoning" && live && segmentIndex === segments.length - 1) return [{ type: part.type, text: part.text || "", segmentIndex }];
      return typeof part.text === "string" && part.text ? [{ type: part.type, text: part.text, segmentIndex }] : [];
    });
    const blocks = [];
    normalized.forEach((part) => {
      if (part.type === "permission") {
        blocks.push({ kind: "permission", entries: [part] });
        return;
      }
      if (part.type === "marker") {
        blocks.push({ kind: "marker", markerKind: part.kind, text: part.text, summary: part.summary || "" });
        return;
      }
      if (part.type === "delivery") {
        const last = blocks[blocks.length - 1];
        const results = part.results || [{ ...part.result, stepKey: part.stepKey }];
        if (last && last.kind === "delivery") last.results.push(...results);
        else blocks.push({ kind: "delivery", segmentIndex: part.segmentIndex, results: [...results] });
        return;
      }
      if (part.type === "notice") {
        const last = blocks[blocks.length - 1];
        if (last && last.kind === "notices") last.lines.push(part.text);
        else blocks.push({ kind: "notices", lines: [part.text] });
        return;
      }
      const kind = part.type === "content" ? "content" : "activity";
      const last = blocks[blocks.length - 1];
      if (last && last.kind === kind) last.entries.push(part);
      else blocks.push({ kind, entries: [part] });
    });
    // Tail: a short sentence between bursts of work rides the burst's second
    // line, so the work reads as one strip; a longer one, and the answer, stay
    // on the page. Live, the newest sentence rides along until it runs long.
    const brief = (block) => {
      const text = block.entries.map((entry) => entry.text).join("").trim();
      return text.length <= 200 && !text.includes("\n");
    };
    for (let i = 0; i < blocks.length; i += 1) {
      const block = blocks[i];
      if (block.kind !== "content" || !brief(block)) continue;
      const prev = blocks[i - 1], next = blocks[i + 1];
      if (next?.kind === "activity") {
        if (prev?.kind === "activity") {
          prev.entries.push(...block.entries, ...next.entries);
          blocks.splice(i, 2);
        } else {
          next.entries.unshift(...block.entries);
          blocks.splice(i, 1);
        }
        i -= 1;
      } else if (!next && live && prev?.kind === "activity") {
        prev.entries.push(...block.entries);
        blocks.splice(i, 1);
      }
    }
    const lastActivity = blocks.map((block) => block.kind).lastIndexOf("activity");
    const liveGroups = deps.groupTraces(traces);
    const liveKind = deps.activityKind(msg, liveGroups, live);
    // Structure only: types, ids and immutable marker text. Including segment
    // text here would send every streamed delta down the shape-change path;
    // text growth is handled per block by the settled/tail markdown streamer
    // below.
    const structure = segments.map((part) => part?.type === "marker"
      ? `marker:${part.kind || ""}:${part.text || ""}:${part.summary || ""}`
      : part?.type === "delivery" ? `delivery:${String(part.text || "").length}`
      : `${part?.type || ""}:${part.id || ""}`).join("|");
    const permSig = (msg.permissions || []).map((p) => `${p.id}:${p.status}`).join("|");
    const traceById = new Map(traces.map((trace) => [trace && trace.id, trace]));
    // Console prints a thought only once it lands, and its live summary line
    // reads the run's phase; streamed thinking text alone repaints nothing.
    const consoleLive = (live);
    const phase = consoleLive ? deps.runPhase(msg) : "";
    const streamingReason = consoleLive && phase !== "calling" && segments.length && segments[segments.length - 1]?.type === "reasoning" ? segments.length - 1 : -1;
    const stepLive = live || Boolean(msg.tools_live);
    // The last block is the live one. So is a burst whose call still runs
    // when only the results its script already waited for come after it.
    const isLive = (block, blockIndex) => live && (blockIndex === blocks.length - 1 ||
      (block.kind === "activity" && blocks[blockIndex + 1].kind === "delivery" &&
        block.entries.some(({ trace }) => trace && deps.toolPresentation(trace, true).running && !deps.toolBackground(trace))));
    const entrySigs = (block, blockIndex) => {
      const sigs = block.entries.map((entry) => {
        if (entry.type !== "tool") return `r:${entry.segmentIndex}:${entry.segmentIndex === streamingReason ? "" : entry.text || ""}`;
        const trace = entry.trace;
        const running = Boolean(trace && deps.toolPresentation(trace, stepLive).running);
        return `t:${trace && trace.id}:${deps.tracesSig([trace, ...(entry.promotedCalls || [])])}:${running}`;
      });
      if (isLive(block, blockIndex)) sigs.push(`ph:${phase}:${liveKind}`);
      return sigs;
    };
    const blockSig = (block, blockIndex) => {
      if (block.kind === "activity") return entrySigs(block, blockIndex).join("~");
      if (block.kind === "marker") return `m:${block.markerKind}:${block.text}:${block.summary || ""}`;
      if (block.kind === "delivery") return `d:${block.segmentIndex}:${deps.tracesSig(block.results)}`;
      if (block.kind === "notices") return `n:${Boolean(live)}:${block.lines.join("\n")}`;
      if (block.kind === "permission") return `p:${block.entries[0] && block.entries[0].perm && block.entries[0].perm.id}`;
      return `c:${blockIndex}`;
    };
    // showThinking changes which blocks exist without changing the segment
    // structure, so it belongs to the shape: a toggle must reach the rebuild.
    const sig = `${Boolean(live)}|${"console"}|${deps.showThinking}|${liveKind}|${structure}|${blocks.map((block) => block.kind).join(",")}|${permSig}|${runNotices.length}|${Boolean(msg.stopped)}|${Boolean(msg.error)}|${Boolean(msg.tools_live)}`;
    // What else a block is drawn from: a block whose key reads the same keeps
    // its node through a change of shape.
    const blockKey = (block, blockIndex, blockSigNow = blockSig(block, blockIndex)) => `${blockSigNow}|${block.kind === "permission" ? JSON.stringify(block.entries[0].perm) : ""}|` +
      `${Boolean(live)}|${isLive(block, blockIndex)}|${blockIndex === lastActivity}|${deps.showThinking}|${Boolean(msg.stopped)}|${Boolean(msg.error)}|${Boolean(msg.tools_live)}`;
    // An activity block draws its frame (the summary line, the classes around
    // its rows) apart from its rows, so a new or changed call redraws its own
    // row, never the whole block (patchRows).
    const activityParts = (block, blockIndex) => {
      const blockLive = isLive(block, blockIndex);
      const showElapsed = !live && blockIndex === lastActivity;
      const rows = deps.consoleActivityRows(block.entries, msg, stepLive, blockLive);
      return {
        rows,
        ctx: `${stepLive}|${blockLive}|${deps.showThinking}`,
        frame: () => activityBlockHtml(block.entries, msg, blockLive, blockIndex, showElapsed, live, ""),
        html: () => activityBlockHtml(block.entries, msg, blockLive, blockIndex, showElapsed, live, rows.map((row) => row.html()).join("")),
      };
    };
    const timelineOf = (node) => node?.querySelector(":scope > .chat-activity-panel > .chat-activity-panel-inner > .chat-timeline");
    const drawActivity = (node, parts) => {
      const timeline = timelineOf(node);
      if (timeline && node._rowCtx === parts.ctx) {
        const frame = parts.frame();
        const wrap = frame.replace(/chat-activity-\d+/g, "");
        const fresh = node._wrapSig === wrap ? null : oneElement(frame);
        if (fresh) {
          FuseChatDOM.patch(node, fresh, { ...deps.transcriptDomOptions, island: (el) => el === timeline || deps.transcriptDomOptions.island(el) });
          node._wrapSig = wrap;
        }
        // Losing the last visible call can replace the strip with a bare thought.
        if (node.contains(timeline) && patchRows(timeline, parts.rows)) return node;
      }
      const incoming = oneElement(parts.html());
      if (!incoming) return node;
      if (node) FuseChatDOM.patch(node, incoming, deps.transcriptDomOptions);
      else node = incoming;
      node._rowCtx = parts.ctx;
      node._wrapSig = parts.frame().replace(/chat-activity-\d+/g, "");
      const list = timelineOf(node);
      if (list) {
        list._emptyRows = null;
        stampList(list, parts.rows);
      }
      return node;
    };
    let reasoningPositions = null;
    const sameShape = flow._sig === sig && flow.childElementCount === blocks.length;
    if (sameShape) {
      // One running tool must not remount the settled rows beside it. Replacing
      // a row that is already open replays its expand animation.
      blocks.forEach((block, blockIndex) => {
        const next = blockSig(block, blockIndex);
        const node = flow.children[blockIndex];
        if (!node || node._blockSig === next || block.kind === "content") return;
        if (block.kind !== "activity") {
          const html = block.kind === "permission"
            ? deps.permissionCardHtml(block.entries[0].perm, msg)
            : block.kind === "delivery" ? deliveryBlockHtml(block, msg)
            : block.kind === "notices" ? noticeBlockHtml(block.lines, live) : markerBlockHtml(block);
          if (node.outerHTML === html) { node._blockSig = next; node._blockKey = blockKey(block, blockIndex, next); return; }
          const fresh = document.createElement("template");
          fresh.innerHTML = html;
          const replacement = fresh.content.firstElementChild;
          if (!replacement) return;
          // A delivery that gained a result keeps the rows it had, with their scroll offsets and focus.
          if (block.kind === "delivery") {
            FuseChatDOM.patch(node, replacement, deps.transcriptDomOptions);
            node._blockSig = next;
            node._blockKey = blockKey(block, blockIndex, next);
            return;
          }
          replacement._blockSig = next;
          replacement._blockKey = blockKey(block, blockIndex, next);
          node.replaceWith(replacement);
          return;
        }
        drawActivity(node, activityParts(block, blockIndex));
        node._blockSig = next;
        node._blockKey = blockKey(block, blockIndex, next);
      });
    } else {
      reasoningPositions = new Map([...flow.querySelectorAll("[data-reason-preview]")].map(el =>
        [el.dataset.reasonPreview, deps.thinkingPosition(el)]));
      const focused = flow.contains(document.activeElement) ? document.activeElement : null;
      const focusedStep = focused?.closest("[data-step]")?.dataset.step;
      const focusedControl = focused?.matches(".chat-step-caret") ? ".chat-step-caret" : focused?.matches(".chat-step-toggle") ? ".chat-step-toggle" : focused?.matches(".chat-think-size") ? ".chat-think-size" : focused?.matches(".chat-step-open") ? ".chat-step-open" : "";
      const focusedThinking = focused?.matches("[data-reason-preview]") ? focused.dataset.reasonPreview : null;
      const focusedSection = focused?.matches("[data-copy-tool]") ? focused.closest("[data-tool-section]")?.dataset.toolSection : "";
      const preKey = (el, i) => el.closest(".is-completion-row")?.dataset.step || (el.closest("[data-tool-section]") ? `${el.closest("[data-step]")?.dataset.step}:${el.closest("[data-tool-section]").dataset.toolSection}` : `pre-${i}`);
      const positions = new Map([...flow.querySelectorAll("pre")].map((el, i) => [preKey(el, i), [el.scrollLeft, el.scrollTop, el._tailed]]));



      flow._sig = sig;
      // A new segment draws only the blocks it changed: every block that reads
      // the same keeps its node, and an activity block that gained a call adds
      // that call's row (drawActivity).
      const old = [...flow.children];
      const sigs = blocks.map(blockSig);
      const keys = blocks.map((block, blockIndex) => blockKey(block, blockIndex, sigs[blockIndex]));
      const next = blocks.map((block, blockIndex) => {
        const node = old[blockIndex];
        if (node && node._blockKey === keys[blockIndex]) return node;
        if (block.kind === "activity") return drawActivity(node?.dataset.activityBlock === String(blockIndex) ? node : null, activityParts(block, blockIndex));
        if (block.kind === "content") {
          // Its text is painted below, into the same node while it is the same block.
          if (node?.dataset.contentBlock === String(blockIndex)) return node;
          const writing = live && blockIndex === blocks.length - 1;
          return oneElement(`<div class="chat-md${writing ? " is-writing" : ""}" data-content-block="${blockIndex}"></div>`);
        }
        const fresh = oneElement(block.kind === "permission" ? deps.permissionCardHtml(block.entries[0].perm, msg)
          : block.kind === "marker" ? markerBlockHtml(block)
          : block.kind === "delivery" ? deliveryBlockHtml(block, msg) : noticeBlockHtml(block.lines, live));
        if (!fresh || !node || node.tagName !== fresh.tagName || FuseChatDOM.identity(node) !== FuseChatDOM.identity(fresh)) return fresh;
        FuseChatDOM.patch(node, fresh, deps.transcriptDomOptions);
        return node;
      });
      const kept = new Set(next);
      old.forEach((node) => {
        if (kept.has(node)) return;
        deps.transcriptDomOptions.dispose(node);
        node.remove();
      });
      let cursor = flow.firstElementChild;
      next.forEach((node, blockIndex) => {
        if (!node) return;
        node._blockSig = sigs[blockIndex];
        node._blockKey = keys[blockIndex];
        if (node === cursor) cursor = cursor.nextElementSibling;
        else flow.insertBefore(node, cursor);
      });
      flow.querySelectorAll("pre").forEach((el, i) => {
        const position = positions.get(preKey(el, i));
        if (!position) return;
        // Writing an offset forces a layout: a block never scrolled keeps its zero.
        if (position[0] || position[1]) { el.scrollLeft = position[0]; el.scrollTop = position[1]; }
        el._tailed = position[2];
      });
      deps.hydratePermissionCards(flow);
      if (focusedStep && focusedControl) {
        flow.querySelector(`[data-step="${CSS.escape(focusedStep)}"] > .chat-step-main > .chat-step-head > ${focusedControl}`)?.focus({ preventScroll: true });
      }
      if (focusedStep && focusedSection) flow.querySelector(`[data-step="${CSS.escape(focusedStep)}"] [data-tool-section="${CSS.escape(focusedSection)}"] [data-copy-tool]`)?.focus({ preventScroll: true });
      if (focusedThinking != null) flow.querySelector(`[data-reason-preview="${CSS.escape(focusedThinking)}"]`)?.focus({ preventScroll: true });
    }
    deps.tailConsoleOutput(flow);
    const thoughts = normalized.filter((part) => part.type === "reasoning");
    // One search for the live thought windows, not two per thought.
    const peeks = new Map();
    if (thoughts.length) flow.querySelectorAll("[data-reason-preview]").forEach((el) => { if (!peeks.has(el.dataset.reasonPreview)) peeks.set(el.dataset.reasonPreview, el); });
    thoughts.forEach((part) => {
      const peek = peeks.get(String(part.segmentIndex));
      const li = peek?.closest(`[data-step="think-${part.segmentIndex}"]`);
      if (!li || !peek) return;
      const later = normalized.some((entry) => entry.segmentIndex > part.segmentIndex);
      const liveThink = Boolean(live && !later);
      let source = String(part.text || "").trim();
      if ((li.dataset.reasonIds)) {
        const ids = new Set(li.dataset.reasonIds.split(","));
        source = normalized
          .filter((entry) => entry.type === "reasoning" && ids.has(String(entry.segmentIndex)))
          .map((entry) => String(entry.text || "").trim())
          .filter(Boolean)
          .join("\n\n");
      }
      // A settled preview whose text is unchanged kept its node and scroll
      // offset through the patch. Reading its position anyway forced a
      // layout per message whenever a snapshot repainted a long transcript.
      const unchanged = !reasoningPositions && peek._thinking && !liveThink && peek._source === source && peek._live === liveThink;
      const saved = unchanged ? null : reasoningPositions?.get(String(part.segmentIndex)) || (peek._thinking ? deps.thinkingPosition(peek) : null);
      deps.initThinking(peek);
      const wasMode = li.dataset.thinkMode;
      const settling = li.classList.contains("is-live-think") && !liveThink;
      li.classList.toggle("is-live-think", liveThink);
      deps.syncThinkingMode(li, msg, settling && Boolean(wasMode) && !deps.reduceMotion.matches);
      if (unchanged) return;
      if (peek._source !== source || peek._live !== liveThink) {
        peek._source = source; peek._live = liveThink;
        deps.streamMarkdown(peek.firstElementChild, source, liveThink, catalog);
        watchClip(peek);
      }
      if (reasoningPositions?.has(String(part.segmentIndex)) && saved) {
        peek.scrollTop = saved.top;
        peek._thinking.lastTop = peek.scrollTop;
        peek._thinking.initialized = saved.initialized;
      }
      if (saved && !saved.pinned) {
        deps.stopThinkingFollow(peek);
        peek.scrollTop = saved.top;
      } else if (liveThink || saved?.pinned && saved?.initialized) {
        peek._thinking.follow = true;
        deps.followThinking(peek, !saved?.initialized);
      } else if (!liveThink) peek._thinking.follow = false;
    });
    blocks.forEach((block, blockIndex) => {
      if (block.kind !== "content") return;
      const at = flow.children[blockIndex];
      const md = at?.dataset.contentBlock === String(blockIndex) ? at : flow.querySelector(`[data-content-block="${blockIndex}"]`);
      if (!md) return;
      const text = dropCardLinks(block.entries.map((entry) => entry.text).join(""), cardIds);
      const writing = live && blockIndex === blocks.length - 1;
      // Drawn while writing, it is drawn again once settled: a fence the
      // reply left open was streamed plain, and the settled draw highlights it.
      const srcKey = text + "\0" + catalog.join("\n") + "\0" + writing;
      md.classList.toggle("is-writing", writing);
      if (md._src === srcKey) return;
      // Re-rendered code blocks keep a position the reader scrolled them to,
      // recorded as they scroll (the list the paced reveal in markdown-stream.js
      // keeps): reading every block's offsets on each update forced a layout.
      // Only a scrolled block is written back, as each write forces one too.
      if (!md._revealPre) {
        md._revealPre = [];
        md.addEventListener("scroll", (event) => {
          if (event.target.tagName !== "PRE") return;
          md._revealPre[[...md.querySelectorAll("pre")].indexOf(event.target)] = [event.target.scrollLeft, event.target.scrollTop];
        }, { capture: true, passive: true });
      }
      deps.paintContentBlock(md, text, writing, catalog, srcKey);
      if (md._revealPre.some(Boolean)) md.querySelectorAll("pre").forEach((el, i) => {
        const saved = md._revealPre[i];
        if (saved && (saved[0] || saved[1])) { el.scrollLeft = saved[0]; el.scrollTop = saved[1]; }
      });
    });
    deps.syncActivityElapsed(article, msg, live);
    deps.syncActivitySpin(article, msg, live);
    if (live) deps.startLiveClock();
    const toolFailKeys = traces
      .filter((t) => deps.toolFailed(t))
      .map((t) => deps.normErr(t.error || "failed"));
    const errDup = Boolean(errText && toolFailKeys.includes(deps.normErr(errText)));
    if (errText && !errDup) {
      if (err.hidden) err.hidden = false;
      if (err._text !== errText) {
        err._text = errText;
        err.dataset.tone = deps.parseProviderError(errText).tone;
        err.innerHTML = deps.providerErrorHtml(errText);
      }
    } else if (!err.hidden || err._text) {
      err.hidden = true;
      err._text = "";
      err.textContent = "";
    }
    syncNotices(own.notice, noticeLines, live);
    // A failed final turn can pick up where it stopped: Continue keeps the
    // work already done (the failed run's history is retained), unlike Retry,
    // which discards the turn and replays the prompt from scratch.
    const errActions = own.errActions;
    if (errActions) {
      const last = deps.messages[deps.messages.length - 1] === msg || (msg.id && deps.messages.at(-1)?.id === msg.id);
      const noActions = !(errText && !live && last);
      if (errActions.hidden !== noActions) errActions.hidden = noActions;
      const button = errActions.querySelector("[data-continue]");
      if (button && !button._bound) {
        button._bound = true;
        button.addEventListener("click", (event) => {
          event.preventDefault();
          deps.continueAssistant?.();
        });
      }
    }
    const turnLine = (!live) && hasOutput ? deps.ccTurnLineHtml(msg, msg === deps.messages[deps.messages.length - 1]) : "";
    if (turnLine) {
      foot.hidden = false;
      meta.innerHTML = `<span class="chat-console-turn">${turnLine}</span>`;
    } else if (!live && hasOutput) {
      // Tail: a turn that ended well says so on its last strip.
      foot.hidden = false;
      if (meta.firstChild) meta.textContent = "";
    } else if (!foot.hidden) {
      foot.hidden = true;
    }
    // Read aloud shows only where the site's text to speech passed its Test.
    const speakable = Boolean(window.FuseChatSpeak) && !live && hasOutput && Boolean(String(msg.content || "").trim());
    if (own.speak && own.speak.hidden === speakable) own.speak.hidden = !speakable;
    // A redrawn button for the reply being read shows it pressed.
    const pressed = String(Boolean(window.FuseChatSpeak?.playing(msg.id)));
    if (own.speak && own.speak.getAttribute("aria-pressed") !== pressed) own.speak.setAttribute("aria-pressed", pressed);
    // Drawn: the runtime's unchanged-reply skip may trust its key now.
    return true;
  }

  return { activityEntriesHtml, activityBlockHtml, visibleAssistantError, updateAssistant };
}
