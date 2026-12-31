// The pane beside the transcript (a sheet on a phone): a call's output, the
// files the chat changed, and its agents and background commands.
// The output view is the open call's own .chat-console-full, fixed over the
// pane by CSS (styles/tail.css), so the runtime keeps patching a live call as
// in every theme; this module only decides which call is open and which view
// shows. Dependencies are live getters supplied by index.js.
const CHANGE_TOOLS = new Set(["search_replace", "write_file"]);

export function create(deps) {
  const root = document.querySelector("[data-chat]");
  const pane = root?.querySelector("[data-tail-pane]");
  if (!pane) return {};
  const esc = (value) => deps.escapeHtml(value);
  const log = root.querySelector("[data-chat-log]");
  const toggle = root.querySelector("[data-tail-pane-toggle]");
  const badge = root.querySelector("[data-tail-pane-badge]");
  const changesEl = pane.querySelector("[data-tail-changes]");
  const countEl = (name) => pane.querySelector(`[data-tail-count="${name}"]`);
  const shown = () => root.dataset.tailPane || "";
  // Reserve the shell's 24rem for chat after pinned history. Border boxes
  // stay stable when a docked pane adds padding inside the stage.
  const stage = root.querySelector(".chat-stage");
  const layout = new ResizeObserver(() => {
    const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
    root.toggleAttribute("data-tail-dock", stage.clientWidth - pane.offsetWidth >= 24 * rem);
  });
  layout.observe(stage, { box: "border-box" });
  layout.observe(pane);
  const phone = window.matchMedia("(max-width: 800px)");
  // ↔ beside the close button widens the pane for a wide diff (the terminal has its own).
  pane.querySelector("[data-tail-pane-close]")?.insertAdjacentHTML("beforebegin",
    '<button type="button" class="tail-pane-wide" data-tail-wide aria-pressed="false" aria-label="Wider" title="Wider">' +
    '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M2 8h12M5 5L2 8l3 3M11 5l3 3-3 3" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg></button>');
  let last = "changes";
  // The pane slides; the open call's body, fixed over it, rides along (styles/tail.css).
  const still = window.matchMedia("(prefers-reduced-motion: reduce)");
  const paneMs = () => still.matches ? 0 : phone.matches ? 280 : 220;
  let opening = 0;
  let closing = 0;
  let closingCalls = [];
  // Opened by a call: the pane closes when that call does.
  let byCall = false;

  // A call inside another call's output opens in place, not in the pane.
  const paneCalls = () => [...root.querySelectorAll("li.chat-step.is-console-call.is-console-expanded")]
    .filter((li) => !li.parentElement.closest(".chat-console-full"));
  // Only a call on screen can show there: a folded burst, or the transcript
  // not being read (main or a subagent's), hides one that is open.
  const shownCalls = () => paneCalls().filter((li) => li.getClientRects().length);
  // The pane shows one call, the one opened last: any other drawn open (a
  // layout switch, a reply drawn later, both restored open) closes.
  let current = "";
  function keepOne() {
    const open = shownCalls();
    const keep = open.find((li) => li.dataset.step === current) || open[open.length - 1];
    open.forEach((li) => { if (li !== keep) closeCall(li); });
    return keep;
  }

  function closeCall(li) {
    li.classList.remove("is-console-expanded");
    li.querySelector(":scope > .chat-step-main .chat-console-hang")?.classList.remove("is-expanded");
    li.querySelectorAll(":scope > .chat-step-main > .chat-step-head [data-step-toggle]").forEach((el) => el.setAttribute("aria-expanded", "false"));
    const owner = li.closest("article")?._message;
    if (!owner) return;
    (owner.stepOpen ||= {})[li.dataset.step] = false;
    deps.saveDisclosures(owner);
  }

  // A finished call's line counts, worked out once (the diff may be parsed
  // for them); kept with what they were read from, as calls change in place.
  const editCounts = new WeakMap();
  function countsFor(trace) {
    const from = [trace.added, trace.lines_added, trace.removed, trace.lines_removed, trace.preview?.length, trace.output?.length, trace.content?.length].join();
    const kept = editCounts.get(trace);
    if (kept?.from === from) return kept.counts;
    const counts = deps.consoleEditCounts(trace);
    editCounts.set(trace, { from, counts });
    return counts;
  }

  // Every file the chat's finished edits and writes touched, newest first,
  // with the lines they added and removed and the call to open for it.
  function changedFiles() {
    const files = new Map();
    for (const msg of deps.messages || []) {
      if (!msg || msg.role !== "assistant") continue;
      (msg.tools || []).forEach((trace, index) => {
        if (trace?.name === "copy_file") {
          // A copy changed its destinations, not its source: each host that took the file.
          if (deps.toolPresentation(trace, false).running) return;
          for (const dest of trace.dests || []) {
            if (!dest || dest.status !== "done" || !dest.path) continue;
            const key = `${dest.host}:${dest.path}`;
            const file = files.get(key) || { path: key, added: 0, removed: 0, edits: 0, copied: true };
            file.edits += 1;
            file.step = deps.toolKey(trace, index);
            file.message = msg.id || "";
            file.label = `${dest.host}:${deps.compactPath(dest.path, trace, 56)}`;
            files.delete(key);
            files.set(key, file);
          }
          return;
        }
        if (!trace || !CHANGE_TOOLS.has(trace.name) || !trace.path) return;
        const state = deps.toolPresentation(trace, false);
        if (state.failed || state.interrupted || state.running) return;
        const counts = countsFor(trace);
        const file = files.get(trace.path) || { path: String(trace.path), added: 0, removed: 0, edits: 0 };
        file.added += counts.added;
        file.removed += counts.removed;
        file.edits += 1;
        file.step = deps.toolKey(trace, index);
        file.message = msg.id || "";
        file.label = deps.compactPath(trace.path, trace, 64);
        files.delete(trace.path);
        files.set(trace.path, file);
      });
    }
    return [...files.values()].reverse();
  }

  function changeRowHtml(file) {
    const cut = file.label.lastIndexOf("/") + 1;
    const stat = file.added || file.removed
      ? `<span class="tail-plus">+${file.added}</span>${file.removed ? ` <span class="tail-minus">−${file.removed}</span>` : ""}` : file.copied ? "copied" : "written";
    return `<button type="button" class="tail-change" data-tail-change="${esc(file.step)}" data-tail-message="${esc(file.message)}" title="${esc(file.path)}">` +
      `<span class="tail-change-path"><i>${esc(file.label.slice(0, cut))}</i>${esc(file.label.slice(cut))}</span>` +
      (file.edits > 1 ? `<span class="tail-change-edits">${file.edits} edits</span>` : "") +
      `<span class="tail-change-leader" aria-hidden="true"></span><span class="tail-change-stat">${stat}</span></button>`;
  }

  function renderChanges() {
    const files = changedFiles();
    const count = countEl("changes");
    if (count) count.textContent = files.length ? String(files.length) : "";
    const html = files.length ? files.map(changeRowHtml).join("") : '<p class="tail-pane-empty">No files changed in this chat yet.</p>';
    if (changesEl && changesEl._html !== html) changesEl.innerHTML = changesEl._html = html;
  }

  // The tab counts every agent and background command; the top bar's badge
  // only what is still running, so it reads while the pane is closed. The
  // button itself shows while the pane has something: an agent, a command or
  // a changed file (or it is open).
  function syncAgents() {
    const all = root.querySelectorAll('[data-agents-list] [data-agent-row]:not([data-agent-row="main"]), [data-jobs-list] [data-job-row]').length;
    const running = root.querySelectorAll("[data-agents-list] :is([data-agent-stop], [data-agent-force]), [data-jobs-list] .chat-jobs-row.is-running").length;
    const count = countEl("agents");
    if (count && count.textContent !== (all ? String(all) : "")) count.textContent = all ? String(all) : "";
    // The strip draws only some rows (finished agents fold away): ask the runtime.
    const has = Boolean(shown() || all || deps.agentsRows?.length || deps.jobsRows?.length || changedFiles().length);
    if (toggle && toggle.hidden === has) toggle.hidden = !has;
    if (!badge) return;
    if (badge.hidden !== !running) badge.hidden = !running;
    if (badge.textContent !== String(running || "")) badge.textContent = String(running || "");
  }

  // The terminal tab is the runtime's to open (static/chat/terminal.js): it
  // asks for it, and the runtime's "fuse-terminal" brings it here.
  const terminalOpen = () => "terminalOpen" in root.dataset;
  const setTerminal = (open) => document.dispatchEvent(new CustomEvent("fuse-terminal-set", { detail: { open } }));

  function show(view, fromCall = false) {
    if (view === "terminal" && !terminalOpen()) { setTerminal(true); return; }
    if (closing) {
      clearTimeout(closing);
      closing = 0;
      delete root.dataset.tailClosing;
      const stale = closingCalls;
      closingCalls = [];
      if (view !== "output") stale.forEach(closeCall);
    }
    if (!shown() && paneMs()) {
      root.dataset.tailOpening = "";
      clearTimeout(opening);
      opening = setTimeout(() => { opening = 0; delete root.dataset.tailOpening; }, paneMs());
    }
    byCall = shown() ? byCall && fromCall : fromCall;
    root.dataset.tailPane = last = view;
    pane.querySelectorAll("[data-tail-tab]").forEach((tab) => tab.setAttribute("aria-pressed", String(tab.dataset.tailTab === view)));
    toggle?.setAttribute("aria-expanded", "true");
    renderChanges();
    syncAgents();
    if (view !== "terminal" && terminalOpen()) setTerminal(false);
  }

  // closed: the call whose own row closed it; its body slides away with the pane too.
  function hide(closed = null) {
    const view = shown();
    if (!view) return;
    delete root.dataset.tailPane;
    byCall = false;
    toggle?.setAttribute("aria-expanded", "false");
    syncAgents();
    if (terminalOpen()) setTerminal(false);
    // An open call's body stays over the pane until it has slid away.
    const calls = paneCalls();
    if (closed) {
      closed.querySelector(":scope > .chat-step-main .chat-console-hang")?.classList.add("is-expanded");
      calls.push(closed);
    }
    const ms = view === "output" && calls.length ? paneMs() : 0;
    if (!ms) { calls.forEach(closeCall); return; }
    root.dataset.tailClosing = view;
    clearTimeout(closing);
    closingCalls = calls;
    closing = setTimeout(() => {
      closing = 0;
      delete root.dataset.tailClosing;
      const stale = closingCalls;
      closingCalls = [];
      stale.forEach(closeCall);
    }, ms);
  }

  document.addEventListener("fuse-terminal", (event) => {
    if (event.detail?.open) { if (shown() !== "terminal") show("terminal"); }
    else if (shown() === "terminal") hide();
  });

  // Wide and full: the terminal wants columns the side pane does not have.
  // A phone has no wide: the terminal is a panel under the prompt, or full.
  const WIDE = "fuse.tail.terminalWide";
  const setWide = (size) => {
    if (size) root.dataset.tailWide = size;
    else delete root.dataset.tailWide;
    pane.querySelectorAll("[data-tail-wide]").forEach((el) => el.setAttribute("aria-pressed", String(Boolean(size))));
    try { localStorage.setItem(WIDE, size); } catch (_) {}
  };
  try { const saved = localStorage.getItem(WIDE); setWide(saved === "wide" || saved === "full" ? saved : ""); } catch (_) {}

  // Opens the call behind a changed file: its burst, then the call itself. A
  // call run_code made is a row in that run's tree: the run opens first. A
  // reply drawn as a shell (older history, or one scrolled far past) has no
  // rows: its load control draws it first.
  function showStep(step, message) {
    const find = () => log?.querySelector(`[data-step="${CSS.escape(step)}"]`);
    let row = find();
    if (!row && message) {
      [...log.children].find((el) => el.dataset.messageId === message && el.hasAttribute("data-deferred-message"))?.querySelector("[data-load-earlier]")?.click();
      row = find();
    }
    const li = row?.closest("li.chat-step");
    if (!li) return;
    const toggle = (el) => el.querySelector(":scope > .chat-step-main > .chat-step-head [data-step-toggle]");
    const burst = li.closest("[data-activity]");
    if (burst && !burst.classList.contains("is-open")) burst.querySelector("button[data-activity-summary]")?.click();
    if (!li.classList.contains("is-console-expanded")) toggle(li)?.click();
    if (row !== li && toggle(row)?.getAttribute("aria-expanded") === "false") toggle(row).click();
    deps.pauseThreadFollow?.();
    row.scrollIntoView({ block: "center" });
    holdRow(row);
    current = li.dataset.step;
    keepOne();
    if (shown() !== "output") show("output");
  }

  // Turns near a jump's row that were never on screen lay out at their real
  // size over the next frames (content-visibility), which would carry the
  // row away: it is held where it landed until they settle or the reader
  // scrolls.
  const READER_INPUT = ["wheel", "touchstart", "pointerdown", "keydown"];
  let releaseHold = null;
  function holdRow(row) {
    releaseHold?.();
    const thread = log?.closest("[data-chat-thread]");
    if (!thread || typeof ResizeObserver !== "function") return;
    const top = row.getBoundingClientRect().top;
    const hold = new ResizeObserver(() => {
      const moved = row.isConnected ? row.getBoundingClientRect().top - top : 0;
      if (Math.abs(moved) < 1) return;
      if (deps.pinScrollTop) deps.pinScrollTop(thread, thread.scrollTop + moved);
      else thread.scrollTop += moved;
    });
    const release = () => {
      if (releaseHold === release) releaseHold = null;
      hold.disconnect();
      clearTimeout(timer);
      READER_INPUT.forEach((type) => thread.removeEventListener(type, release));
    };
    releaseHold = release;
    const timer = setTimeout(release, 600);
    READER_INPUT.forEach((type) => thread.addEventListener(type, release, { passive: true }));
    hold.observe(log);
  }

  document.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    if (target.closest("[data-tail-pane-toggle]")) { if (shown()) hide(); else show(last); return; }
    if (target.closest("[data-tail-pane-close]")) { hide(); return; }
    if (target.closest("[data-tail-wide]") && shown() === "output") { setWide(root.dataset.tailWide ? "" : "wide"); return; }
    if (target.closest("[data-tail-wide]")) { setWide((phone.matches ? { "": "full", wide: "full" } : { "": "wide", wide: "full" })[root.dataset.tailWide || ""] || ""); return; }
    const tab = target.closest("[data-tail-tab]");
    if (tab) { show(tab.dataset.tailTab); return; }
    const change = target.closest("[data-tail-change]");
    if (change) { showStep(change.dataset.tailChange, change.dataset.tailMessage); return; }
    if (target.closest("[data-activity-summary]")) later();
    const li = target.closest("li.chat-step.is-console-call");
    if (!li || !root.contains(li) || li.parentElement.closest(".chat-console-full")) return;
    if (li.classList.contains("is-console-expanded")) {
      current = li.dataset.step;
      keepOne();
      if (shown() !== "output") show("output", !shown());
    } else if (shown() === "output" && byCall && !shownCalls().length) hide(li);
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    if (!shown()) return;
    // A menu or dialog on screen takes Escape first (their shells stay in the page, unsized, while closed).
    const layers = document.querySelectorAll('[role="menu"]:not([hidden]), [role="listbox"]:not([hidden]), [role="dialog"]:not([hidden]), dialog[open]');
    if ([...layers].some((layer) => layer.getBoundingClientRect().width > 0)) return;
    hide();
  });

  // What the page shows changes under the pane (a reply streams, another chat
  // opens, a reload restores an open call): one pass a frame keeps it true.
  let queued = false;
  function sync() {
    queued = false;
    const open = Boolean(keepOne());
    if (!shown() && open && !closing) show("output", true);
    else if (shown() === "output" && byCall && !open) hide();
    // The tabs, the Changes count with them, show only with the pane; opening it draws them (show).
    if (shown()) renderChanges();
    syncAgents();
  }
  const later = () => { if (!queued) { queued = true; requestAnimationFrame(sync); } };
  const drawn = new MutationObserver((records) => {
    if (records.some((r) => r.type === "childList" || r.target.matches?.("[data-activity], li.chat-step"))) later();
  });
  [log, root.querySelector("[data-agent-log-body]")].forEach((el) => {
    if (el) drawn.observe(el, { childList: true, subtree: true, attributes: true, attributeFilter: ["class"] });
  });
  const strip = root.querySelector("[data-work-strip]");
  if (strip) new MutationObserver(later).observe(strip, { childList: true, subtree: true, attributes: true, attributeFilter: ["class", "hidden"] });

  // Reading a subagent's transcript: its list is how to get back to main.
  let inAgent = root.classList.contains("is-agent-view");
  new MutationObserver(() => {
    const now = root.classList.contains("is-agent-view");
    if (now !== inAgent) later();
    if (now && !inAgent) show("agents");
    inAgent = now;
  }).observe(root, { attributes: true, attributeFilter: ["class"] });

  // Where the chat works, for the status bar. The runtime updates the project
  // chip whenever the chat's project changes; that is the cue to read it.
  const chip = root.querySelector("[data-project-chip]");
  const where = root.querySelector("[data-tail-where]");
  function syncWhere() {
    const bound = chip.hidden ? null : deps.sessionProject();
    const host = String(bound?.host_alias || "");
    const path = String(bound?.remote_path || "");
    where.querySelector("[data-tail-host]").textContent = host;
    where.querySelector("[data-tail-path]").textContent = path;
    where.hidden = !host && !path;
  }
  if (chip && where) {
    new MutationObserver(syncWhere).observe(chip, { attributes: true, attributeFilter: ["title", "hidden"] });
    syncWhere();
  }

  later();
  return {};
}
