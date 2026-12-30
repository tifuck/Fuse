// Message hydration, paint scheduling, recaps.
import { S } from '../state.js';
import { fromHtml, messageRunLive } from '../core.js';
import { waitingText } from '../agents/live.js';
import { messageProjectionKey, visibleStart } from '../traces/rows.js';

let dockTimer = 0;

function whenIdle(fn) {
  if (typeof window.requestIdleCallback === "function") window.requestIdleCallback(fn, { timeout: 2000 });
  else window.setTimeout(fn, 200);
}

// Disclosure is device-local UI state, never part of the server transcript.
// Retain a bounded set of boolean maps for reloads and thread navigation.
const DISCLOSURE_STORE = "fuse.chat.disclosures.v1";

function assistantSegments(msg) {
  // Historical question text is shown by paintRecaps, not as a tool row.
  const asked = new Set((msg.tools || []).filter((t) => t && t.name === "ask_user" && t.status !== "error").map((t) => t.id));
  const parts = segmentsOf(msg);
  return asked.size ? parts.filter((part) => !(part && part.type === "tool" && asked.has(part.id))) : parts;
}

function segmentsOf(msg) {
  if (Array.isArray(msg.segments)) return msg.segments;
  const legacy = [];
  if (msg.reasoning) legacy.push({ type: "reasoning", text: msg.reasoning });
  (msg.tools || []).forEach((trace) => {
    if (trace.id) legacy.push({ type: "tool", id: trace.id });
  });
  (msg.permissions || []).forEach((perm) => {
    if (perm.id && perm.kind !== "tool_permission") legacy.push({ type: "permission", id: perm.id });
  });
  if (msg.content) legacy.push({ type: "content", text: msg.content });
  return legacy;
}

// A reply that arrives in the open thread settles in (see .is-arriving).
function markArriving(article) {
  article.classList.add("is-arriving");
  const settle = (event) => {
    if (event.target !== article) return;
    article.classList.remove("is-arriving");
    article.removeEventListener("animationend", settle);
  };
  article.addEventListener("animationend", settle);
}

// What a user turn's article is drawn from. An automated one shows only the
// results no earlier message does.
const autoProjection = (msg) => msg.auto ? messageProjectionKey(msg, S) : "";
const userSignature = (msg, index) =>
  JSON.stringify([index, msg.content, msg.attachments, msg.auto, msg.autoSteps, msg.noActions, autoProjection(msg)]);

export function drawUser(ui, msg, index) {
  const article = ui.renderUser(msg, index);
  article.dataset.messageId = msg.id || "";
  article._userSignature = userSignature(msg, index);
  article._autoProj = autoProjection(msg);
  return article;
}

// Frame-coalesced repaint entry points. Sync events can arrive dozens of
// times per second across many subagents; state updates stay eager and
// cheap, while the DOM repaint runs at most once per animation frame.
let _paintLastQueued = false;

export function createPaint(ctx) {
  const { agents, artifacts, composer, context, follow, images, sidebar, traces, ui } = ctx;
    function playTranscriptFx() {
    S.root.classList.remove("is-docking");
    S.root.classList.add("is-entering");
    if (dockTimer) window.clearTimeout(dockTimer);
    dockTimer = window.setTimeout(() => {
      dockTimer = 0;
      S.root.classList.remove("is-entering");
    }, 480);
  }

    function setActive(on) {
    const wasEmpty = S.root.classList.contains("is-empty");
    S.root.classList.toggle("is-active", on);
    S.root.classList.toggle("is-empty", !on);
    if (on && wasEmpty) composer.playDockTransition();
    if (!on && dockTimer) {
      window.clearTimeout(dockTimer);
      dockTimer = 0;
      S.root.classList.remove("is-docking");
      S.root.classList.remove("is-entering");
    }
    if (on) S.root.classList.remove("is-composing");
    S.log.hidden = !on;
    sidebar.syncTitle();
    composer.syncEmptyComposer();
    context.syncContextMeter();
  }

    // While only the newest messages of a streamed snapshot are loaded, the
  // transcript is display-only: a save would replace the whole thread with
  // the tail. acceptThread clears it when the complete snapshot lands.
  function setPartialTranscript(on) {
    S.partialTranscript = on;
    S.root.toggleAttribute("data-transcript-partial", on);
  }

    function disclosureKey(msg) {
    // A subagent's history ids (app/chat_views.py) only count its own rows.
    const child = String(msg.id || "").startsWith("agent-") ? `${S.agentViewId}:` : "";
    return S.currentId && msg.id ? `${S.currentId}:${child}${msg.id}` : "";
  }

    function saveDisclosures(msg) {
    const key = disclosureKey(msg);
    if (!key) return;
    try {
      const saved = JSON.parse(sessionStorage.getItem(DISCLOSURE_STORE) || "{}");
      delete saved[key];
      saved[key] = { stepOpen: msg.stepOpen || {}, activityOpenMap: msg.activityOpenMap || {} };
      sessionStorage.setItem(DISCLOSURE_STORE, JSON.stringify(Object.fromEntries(Object.entries(saved).slice(-100))));
    } catch (_) {}
  }

    function restoreDisclosures(msg) {
    const key = disclosureKey(msg);
    if (!key) return;
    try {
      const saved = JSON.parse(sessionStorage.getItem(DISCLOSURE_STORE) || "{}")[key];
      for (const field of ["stepOpen", "activityOpenMap"]) {
        if (!msg[field] && saved?.[field] && typeof saved[field] === "object") {
          msg[field] = Object.fromEntries(Object.entries(saved[field]).filter(([, value]) => typeof value === "boolean"));
        }
      }
    } catch (_) {}
  }

    function runPhase(msg) {
    return (msg?.id === S.activeRun?.message_id ? S.activeRun?.activity : msg?._activity)?.phase || "";
  }

    const transcriptDomOptions = {
    island: node => node.hasAttribute("data-reason-preview") || node.hasAttribute("data-content-block") || node.dataset.step?.startsWith("think-"),
    dispose: node => { if (node.nodeType === 1) ui.disposeThinking(node); },
  };

    // Shells that came into view hydrate a few per frame, nearest the view
  // first, so a fast scroll through history never stacks every reply (and its
  // layouts) into one frame.
  const HISTORY_MARGIN = 600;
  const HYDRATE_PER_FRAME = 2;
  // Newest messages drawn at once; older replies start as shells.
  const EAGER_MESSAGES = 2;
  const hydrateQueue = new Map();
  let hydrateFrame = 0;
  // A drawn reply this far from the view (in viewports) turns back into a
  // shell of its height once more than DRAWN_BUDGET replies are drawn, so
  // reading a long chat does not keep every reply's tree in the page and a
  // chat of moderate length never redraws one.
  const RETIRE_MARGIN = "400%";
  // Never within reach of the hydrate margin, however short the view.
  const RETIRE_MIN = 3 * HISTORY_MARGIN;
  const DRAWN_BUDGET = 40;
  const retireQueue = new Set();
  let retirePending = false;
  // Drawn on request (see hydrateHistoricalMessage), held until near the view.
  const revealed = new WeakSet();

    const historyObserver = typeof IntersectionObserver === "function" ? new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (!entry.isIntersecting) { hydrateQueue.delete(entry.target); continue; }
      const view = entry.rootBounds;
      const box = entry.boundingClientRect;
      hydrateQueue.set(entry.target, view ? Math.max(0, view.top + HISTORY_MARGIN - box.bottom, box.top - view.bottom + HISTORY_MARGIN) : 0);
    }
    if (hydrateQueue.size && !hydrateFrame) hydrateFrame = requestAnimationFrame(flushHydration);
  }, { root: S.thread, rootMargin: `${HISTORY_MARGIN}px 0px` }) : null;

    const retireObserver = historyObserver && new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (!entry.isIntersecting) retireQueue.add(entry.target);
      else {
        retireQueue.delete(entry.target);
        revealed.delete(entry.target);
      }
    }
    if (retireQueue.size && !retirePending) {
      retirePending = true;
      whenIdle(retireFarReplies);
    }
  }, { root: S.thread, rootMargin: `${RETIRE_MARGIN} 0px` });

    function retireWhenFar(article) {
    retireObserver?.observe(article);
  }

    function forgetArticle(article) {
    historyObserver?.unobserve(article);
    retireObserver?.unobserve(article);
    hydrateQueue.delete(article);
    retireQueue.delete(article);
  }

    // A reply the reader is using stays drawn wherever it is: the newest or
  // live one, one just drawn on request, one holding focus, the selection or
  // a disclosure the reader opened (stepOpen; rows a theme opens by default
  // draw the same again), playing media or an artifact page, and one
  // mid-gesture or animating.
  function inUse(article, msg) {
    if (msg === S.messages[S.messages.length - 1] || (S.activeRun && msg.id === S.activeRun.message_id) || messageRunLive(msg)) return true;
    if (revealed.has(article) || article.hidden || article === S.toolGestureOwner || S.toolMotions?.has(article) || article.contains(document.activeElement)) return true;
    const selection = document.getSelection();
    if (selection?.rangeCount && !selection.isCollapsed && selection.containsNode(article, true)) return true;
    if (Object.values(msg.stepOpen || {}).includes(true) || article.querySelector("details[open], iframe, dialog[open]")) return true;
    return [...article.querySelectorAll("audio, video")].some(media => !media.paused);
  }

    // Off-screen work, farthest first: every box is read before the first
  // swap. A reply below the view moves nothing on screen; for one above it,
  // the reading position is kept as hydration keeps it.
  function retireFarReplies() {
    retirePending = false;
    // A hidden transcript (another chat loading, a subagent's on screen)
    // intersects nothing; its replies wait for the next real scroll.
    if (!retireQueue.size || S.log.hidden || S.agentsOpen) return;
    const byId = new Map(viewMessages().map(msg => [msg.id, msg]));
    const far = [];
    for (const article of retireQueue) {
      const msg = byId.get(article.dataset.messageId);
      if (!article.isConnected || article.hasAttribute("data-deferred-message") || msg?.role !== "assistant") forgetArticle(article);
      else if (!inUse(article, msg)) far.push([article, msg]);
    }
    let drawn = 0;
    for (const el of S.log.children) if (el.classList.contains("is-assistant") && !el.hasAttribute("data-deferred-message")) drawn += 1;
    if (!far.length || drawn <= DRAWN_BUDGET) return;
    const view = S.thread.getBoundingClientRect();
    const boxes = new Map(far.map(([article]) => [article, article.getBoundingClientRect()]));
    const distance = ([article]) => { const box = boxes.get(article); return Math.max(view.top - box.bottom, box.top - view.bottom); };
    far.sort((a, b) => distance(b) - distance(a));
    const near = far.findIndex(entry => distance(entry) <= RETIRE_MIN);
    far.length = Math.min(near < 0 ? far.length : near, drawn - DRAWN_BUDGET);
    if (!far.length) return;
    const viewport = far.some(([article]) => boxes.get(article).bottom <= view.top) ? follow.captureThreadViewport(undefined, new Set(far.map(([article]) => article))) : null;
    far.forEach(([article, msg]) => {
      forgetArticle(article);
      ui.disposeThinking(article);
      const shell = deferredShell(msg);
      shell.style.minHeight = shell.style.height = `${boxes.get(article).height}px`;
      article.replaceWith(shell);
    });
    if (viewport) follow.restoreThreadViewport(viewport);
  }

    function flushHydration() {
    hydrateFrame = 0;
    const batch = [...hydrateQueue].sort((a, b) => a[1] - b[1]).slice(0, HYDRATE_PER_FRAME).map(([shell]) => shell);
    batch.forEach(shell => hydrateQueue.delete(shell));
    hydrateHistoricalMessages(batch);
    if (hydrateQueue.size) hydrateFrame = requestAnimationFrame(flushHydration);
  }

    // Drawn on request (its "load" control, a reload's reading position, a
  // jump to one of its calls): held drawn until it has come near the view.
  function hydrateHistoricalMessage(shell) {
    hydrateQueue.delete(shell);
    const [article] = hydrateHistoricalMessages([shell]);
    if (article) revealed.add(article);
    return article || null;
  }

    // The drawn article of a shown message, drawn now if it is a shell, for
  // a feature that looks up one of its calls or steps (jump to a command or
  // a changed file); null when the view does not show the message.
  function revealMessage(id) {
    const article = [...S.log.children].find(el => el.dataset.messageId === id) || null;
    return article?.hasAttribute("data-deferred-message") ? hydrateHistoricalMessage(article) : article;
  }

    // One measure before and one after the whole batch: every shell rendered
  // detached first, then all swapped in.
  function hydrateHistoricalMessages(shells) {
    const shown = new Map(viewMessages().map(msg => [msg.id, msg]));
    const ready = [];
    for (const shell of shells) {
      if (!shell.isConnected || !shell.hasAttribute("data-deferred-message")) { historyObserver?.unobserve(shell); continue; }
      const msg = shown.get(shell.dataset.messageId);
      if (msg) ready.push([shell, msg]);
    }
    if (!ready.length) return [];
    const viewport = follow.captureThreadViewport(undefined, new Set(ready.map(([shell]) => shell)));
    const articles = ready.map(([shell, msg]) => {
      historyObserver?.unobserve(shell);
      const article = ui.renderAssistant(msg, false);
      article.dataset.messageId = msg.id;
      article._paintKey = assistantKey(article, msg);
      return article;
    });
    ready.forEach(([shell], i) => {
      shell.replaceWith(articles[i]);
      paintRecaps(articles[i]);
      retireWhenFar(articles[i]);
    });
    // Loading older history is not new model output: a followed view snaps to
    // the end, a read one keeps its lines where they were.
    if (viewport.following && S.stickToBottom) follow.scrollThread();
    else follow.restoreThreadViewport(viewport);
    return articles;
  }

    // What a settled reply's article is drawn from: its message, which one the
  // article holds, the page state the theme reads for it, and what the rest of
  // the chat says of its background work. Strings compare
  // by value, objects by their JSON, calls by tracesSig.
  function assistantKey(article, msg) {
    const key = [article._message === msg, S.showThinking, ui.visibleAssistantError(msg), messageProjectionKey(msg, S), traces.tracesSig(msg.tools)];
    const push = (name, value) => key.push(name, value && typeof value === "object" ? JSON.stringify(value) : value);
    for (const [name, value] of Object.entries(msg)) {
      if (name === "tools") continue;
      if (name !== "segments" || !Array.isArray(value)) { push(name, value); continue; }
      for (const part of value) {
        if (!part || typeof part !== "object") { push("", part); continue; }
        key.push(Object.keys(part).length);
        for (const [field, data] of Object.entries(part)) push(field, data);
      }
    }
    return key;
  }

    // A snapshot or full paint repeats every reply. A settled one that is not
  // the newest keeps its article when nothing it is drawn from changed; the
  // theme clears the key whenever it draws the article itself. `unchanged`:
  // the snapshot left the message as it was (sync/apply.js), so only the page
  // state and the rest of the chat, which the key starts with, can have moved.
  function syncAssistant(article, msg, live, unchanged = false) {
    const settled = !live && S.messages[S.messages.length - 1] !== msg && !article.hasAttribute("data-deferred-message");
    const kept = settled && article._paintKey;
    if (kept) {
      if (unchanged && kept[0] === (article._message === msg) && kept[1] === S.showThinking && kept[2] === ui.visibleAssistantError(msg) &&
          kept[3] === messageProjectionKey(msg, S)) return;
      const key = assistantKey(article, msg);
      if (kept.length === key.length && kept.every((value, i) => value === key[i])) return;
    }
    // The theme says whether it drew: one that only queued the draw (a fold
    // animating, a press on a row) leaves the key to that later draw.
    const drawn = ui.updateAssistant(article, msg, live);
    article._paintKey = settled && drawn ? assistantKey(article, msg) : null;
  }

    // One parse of the theme's shell markup, cloned for every older reply.
  let shellHtml = "";
  let shellNode = null;

    function deferredShell(msg) {
    const html = ui.deferredShellHtml();
    if (html !== shellHtml) {
      shellHtml = html;
      shellNode = fromHtml(html);
    }
    const shell = shellNode.cloneNode(true);
    shell.dataset.messageId = msg.id;
    shell.querySelector("[data-load-earlier]")?.addEventListener("click", () => hydrateHistoricalMessage(shell));
    historyObserver.observe(shell);
    return shell;
  }

    function renderTranscriptMessage(msg, index, live, older) {
    // Keep stable, indexed shells so editing/rewinding and run updates still
    // address the complete server-owned transcript. Expensive markdown, tool
    // trees and syntax highlighting for old answers are created on demand.
    if (msg.role === "marker" || msg.kind === "compaction" || msg.compaction) return agents.agentSeedArticle(msg, index);
    if (historyObserver && msg.role === "assistant" && !live && older &&
        (msg.content || msg.reasoning || msg.tools?.length || msg.permissions?.length || ui.visibleAssistantError(msg))) {
      return deferredShell(msg);
    }
    return msg.role === "user" ? drawUser(ui, msg, index) : ui.renderAssistant(msg, live);
  }

    // An opened chat draws only its newest messages, and a long one's older
  // messages arrive after (sidebar/threads.js). Shells still in view are
  // drawn before the first frame is painted, so nothing pops in at the
  // bottom. Turns off screen lay out at a placeholder size until rendered
  // (content-visibility), so the view is measured once the frame's layout has
  // run: in a resize observation, which runs again after each fill.
  function fillView() {
    if (!historyObserver || typeof ResizeObserver !== "function") return;
    const thread = S.currentId;
    let passes = 0;
    const filler = new ResizeObserver(() => {
      const view = S.thread.getBoundingClientRect();
      const shells = [];
      for (let el = S.log.lastElementChild; el && thread === S.currentId; el = el.previousElementSibling) {
        if (el.hidden) continue;
        const box = el.getBoundingClientRect();
        if (box.bottom <= view.top) break;
        if (box.top < view.bottom && el.hasAttribute("data-deferred-message")) shells.push(el);
      }
      if (!shells.length || ++passes > 4) filler.disconnect();
      else hydrateHistoricalMessages(shells);
    });
    filler.observe(S.log);
    requestAnimationFrame(() => requestAnimationFrame(() => filler.disconnect()));
  }

    // A compacted thread shows the session the model still has: the rows from
  // the latest handoff on, under its summary unless a reply there carries it.
  function viewMessages() {
    const cut = S.contextCut;
    const start = visibleStart(S);
    if (start < 0) return S.messages;
    const rows = S.messages.slice(start);
    return cut.summary ? [{ id: "compaction:" + cut.id, role: "marker", compaction: true, summary: cut.summary }, ...rows] : rows;
  }

    function visibleRecaps(data) {
    const dismissed = S.dismissedRecapAnchors.get(data.id);
    return (Array.isArray(data.recaps) ? data.recaps : []).filter(row => !dismissed?.has(String(row.anchor_id)));
  }

    function dismissRecaps(remember = true) {
    if (remember && S.currentId && S.threadRecaps.length) {
      const dismissed = S.dismissedRecapAnchors.get(S.currentId) || new Set();
      S.threadRecaps.forEach(row => dismissed.add(String(row.anchor_id)));
      S.dismissedRecapAnchors.set(S.currentId, dismissed);
    }
    S.threadRecaps = [];
    S.log.querySelectorAll("[data-recap], [data-recap-next]:not(.chat-asked)").forEach(node => node.remove());
    syncSuggestion();
  }

  function legacyQuestion(msg) {
    if (msg?.error || msg?.stopped || !Array.isArray(msg?.tools)) return null;
    const last = msg.tools.findLast((t) => t && !t.parent);
    if (!last || last.name !== "ask_user" || last.status !== "done" || !last.ends_turn) return null;
    return last.question ? String(last.question) : null;
  }

    // Snapshots and recap events replace the list, not individual rows.
  let indexedRecaps, byAnchor;
  function recapAt(id) {
    if (indexedRecaps !== S.threadRecaps) {
      indexedRecaps = S.threadRecaps;
      byAnchor = new Map(indexedRecaps.map(row => [String(row.anchor_id), row]));
    }
    return byAnchor.get(String(id));
  }

  // Suggested replies come only from chat_recaps.
  function currentSuggestions() {
    const last = S.messages[S.messages.length - 1];
    if (!S.suggestionsEnabled || last?.role !== "assistant") return [];
    const row = recapAt(last.id);
    return Array.isArray(row?.next) ? row.next : [];
  }

    // The first suggestion is the composer's placeholder (the gray text Tab
  // takes), with a Tab button for touch.
  function syncSuggestion() {
    if (!S.input) return;
    const first = currentSuggestions()[0] || "";
    const lastId = S.messages[S.messages.length - 1]?.id || "";
    const key = first ? `${lastId}\0${first}` : "";
    S.suggestion = first && key !== S.suggestionHidden ? first : "";
    if (!S.suggestion) S.basePlaceholder = S.basePlaceholder || S.input.dataset.placeholder || S.input.placeholder;
    const wanted = S.suggestion || S.basePlaceholder || "";
    if (S.input.dataset.placeholder !== wanted) {
      S.input.dataset.placeholder = wanted;
      S.input.placeholder = wanted;
    }
    const accept = S.form?.querySelector("[data-suggest-accept]");
    if (accept) accept.hidden = !S.suggestion || Boolean(S.input.value) || S.pendingAttachments.length > 0;
    const items = currentSuggestions();
    const staged = S.input.value.trim();
    S.log.querySelectorAll("[data-suggest-fill]").forEach((btn) => {
      const idx = Number(btn.dataset.suggestFill);
      const picked = Boolean(staged && items[idx] && staged === items[idx]);
      btn.classList.toggle("is-picked", picked);
      btn.setAttribute("aria-pressed", picked ? "true" : "false");
    });
  }

    function acceptSuggestion(text = S.suggestion) {
    if (!text) return;
    S.input.value = text;
    S.input.dispatchEvent(new Event("input", { bubbles: true }));
    S.input.focus();
    S.input.setSelectionRange(text.length, text.length);
  }

    function hideSuggestion() {
    const lastId = S.messages[S.messages.length - 1]?.id || "";
    S.suggestionHidden = S.suggestion ? `${lastId}\0${S.suggestion}` : "";
    syncSuggestion();
  }

    // The first child of `el` with the attribute. The recap and its home sit at
  // a fixed depth, so a long reply's subtree is never searched for them.
  function childWith(el, name) {
    for (const child of el.children) if (child.hasAttribute(name)) return child;
    return null;
  }

    function paintRecaps(target = null) {
    const next = ui.nextHtml ? currentSuggestions() : [];
    const nextAnchor = next.length ? String(S.messages[S.messages.length - 1].id) : "";
    const nextHtml = next.length ? ui.nextHtml(next) : "";
    for (const article of target ? [target] : S.log.children) {
      const text = String(recapAt(article.dataset.messageId)?.text || "");
      // A theme may give the recap a home in the reply ([data-recap-home], a
      // child or grandchild); else the article's end. The card goes above the
      // reply's footer ([data-foot]), the recap right under it.
      let home = article;
      for (const child of article.children) {
        const found = child.hasAttribute("data-recap-home") ? child : childWith(child, "data-recap-home");
        if (found) { home = found; break; }
      }
      let node = childWith(home, "data-recap");
      const card = childWith(home, "data-recap-next");
      const deferred = article.hasAttribute("data-deferred-message");
      const asked = !deferred && ui.askedHtml && legacyQuestion(article._message);
      const cardHtml = deferred ? "" : article.dataset.messageId === nextAnchor ? nextHtml : asked ? ui.askedHtml(asked) : "";
      if (!cardHtml) card?.remove();
      else if (card?.dataset.html !== cardHtml) {
        const fresh = fromHtml(cardHtml);
        fresh.dataset.html = cardHtml;
        if (card) card.replaceWith(fresh); else home.insertBefore(fresh, childWith(home, "data-foot"));
      }
      if (!text || deferred) { node?.remove(); continue; }
      if (node?.dataset.text !== text) {
        const fresh = fromHtml(ui.recapHtml(text));
        fresh.dataset.text = text;
        const foot = childWith(home, "data-foot");
        if (node) node.replaceWith(fresh); else if (foot) foot.after(fresh); else home.append(fresh);
      }
    }
    if (!target) {
      syncSuggestion();
      // In-place snapshots (sync/apply.js) also come here, without paint().
      images.sync();
    }
  }

    // What the settled transcript's end was last drawn waiting for.
  let waitingShown = "";

    // Background work that starts or ends redraws the line that names it:
  // the newest reply's, or the handoff's while a compacted chat has no reply
  // yet. The reply's own calls cannot be relied on for it: a compaction
  // drops them.
  function syncWaiting() {
    const text = waitingText(S.agentsRows, S.jobsRows);
    const end = S.log.lastElementChild;
    const handoff = S.log.querySelector(":scope > .chat-turn.is-marker");
    const line = handoff?.querySelector("[data-compact-wait]");
    const html = handoff && handoff === end && text ? ui.waitLineHtml(text) : "";
    if (!html) line?.remove();
    else if (line?.dataset.text !== text) {
      const fresh = fromHtml(html);
      fresh.dataset.text = text;
      if (line) line.replaceWith(fresh); else handoff.append(fresh);
    }
    if (text === waitingShown || S.streaming || traces.runIsActive(S.activeRun)) return;
    waitingShown = text;
    const msg = S.messages.at(-1);
    if (msg?.role === "assistant" && end?.dataset.messageId === msg.id && !end.hasAttribute("data-deferred-message")) ui.updateAssistant(end, msg, false);
  }

    function paint() {
    if (S.toolGestureOwner && S.log.contains(S.toolGestureOwner)) { S.pendingFullPaint = true; return; }
    traces.foldAutoCommandResults(S.messages);
    traces.reconcileBgTraces([...S.completedJobs.values()], false);
    const viewport = follow.captureThreadViewport();
    const opened = S.log._threadId !== S.currentId;
    const existing = new Map(opened ? [] : [...S.log.children].map(el => [el.dataset.messageId, el]));
    const keep = new Set();
    let cursor = S.log.firstElementChild;
    const shown = viewMessages();
    const positions = shown === S.messages ? null : new Map(S.messages.map((msg, i) => [msg, i]));
    shown.forEach((msg, shownIndex) => {
      // Actions and edits address S.messages, which a compacted view starts partway into.
      const index = positions ? positions.get(msg) ?? -1 : shownIndex;
      const live = msg.role === "assistant" && messageRunLive(msg);
      const signature = msg.role === "user" ? userSignature(msg, index)
        : msg.role === "marker" ? msg.summary : "";
      let article = existing.get(msg.id);
      const reusable = article && article.classList.contains(msg.role === "assistant" ? "is-assistant" : msg.role === "marker" ? "is-marker" : "is-user") &&
        (msg.role === "assistant" || article._userSignature === signature) && !(live && article.hasAttribute("data-deferred-message"));
      if (!reusable) {
        const old = article;
        article = renderTranscriptMessage(msg, index, live, shownIndex < shown.length - EAGER_MESSAGES);
        if (!old && !cursor && msg.role === "assistant" && S.log._threadId === S.currentId && S.log.childElementCount) markArriving(article);
        if (old) { ui.disposeThinking(old); forgetArticle(old); old.replaceWith(article); if (cursor === old) cursor = article; }
      } else if (msg.role === "assistant") {
        for (const key of ["stepOpen", "activityOpenMap"]) if (!msg[key] && article._message?.[key]) msg[key] = article._message[key];
      }
      article.dataset.messageId = msg.id || "";
      if (msg.role !== "user") article._userSignature = signature;
      if (article !== cursor) S.log.insertBefore(article, cursor);
      cursor = article.nextElementSibling;
      keep.add(article);
      if (reusable && msg.role === "assistant") syncAssistant(article, msg, live);
      if (msg.role === "assistant" && !article.hasAttribute("data-deferred-message")) retireWhenFar(article);
    });
    for (const article of [...S.log.children]) if (!keep.has(article)) { ui.disposeThinking(article); forgetArticle(article); article.remove(); }
    S.log._threadId = S.currentId;
    if (opened) waitingShown = waitingText(S.agentsRows, S.jobsRows);
    syncWaiting();
    paintRecaps();
    setActive(S.messages.length > 0);
    artifacts.rememberLatestArtifact();
    composer.syncComposer();
    context.syncContextMeter();
    ui.syncLiveDock();
    follow.restoreThreadViewport(viewport);
    if (viewport.threadId !== S.currentId) follow.scrollThread();
    fillView();
  }

    function schedulePaintLast() {
    if (_paintLastQueued) return;
    _paintLastQueued = true;
    requestAnimationFrame(() => {
      _paintLastQueued = false;
      paintLast();
    });
  }

    // What the live reply now says can end or repeat work an earlier turn shows.
  function syncProjections(painted) {
    const rows = new Map(S.messages.map((msg, index) => [msg.id, { msg, index }]));
    for (const article of [...S.log.children]) {
      const { msg, index } = rows.get(article.dataset.messageId) || {};
      if (!msg || article === painted || article.hasAttribute("data-deferred-message")) continue;
      if (msg.role === "assistant") {
        if (article._paintKey?.[3] !== messageProjectionKey(msg, S)) syncAssistant(article, msg, false);
      } else if (msg.role === "user" && msg.auto && article._autoProj !== messageProjectionKey(msg, S)) {
        if (article === S.toolGestureOwner) S.pendingFullPaint = true;
        else article.replaceWith(drawUser(ui, msg, index));
      }
    }
  }

    function paintLast() {
    const msg = traces.runIsActive(S.activeRun) ? activeAssistant() : S.messages[S.messages.length - 1];
    const last = msg === S.messages.at(-1) ? S.log.lastElementChild : traces.articleFor(msg);
    if (!msg || msg.role !== "assistant" || !last || !last.classList.contains("is-assistant") || last.dataset.messageId !== msg.id) {
      paint();
      return;
    }
    // A reader following the bottom is pinned again by the thread's
    // ResizeObserver once layout has run (chat.js); measuring around the
    // update would force that layout here, every streamed frame.
    const viewport = S.stickToBottom ? null : follow.captureThreadViewport();
    ui.updateAssistant(last, msg, messageRunLive(msg));
    syncProjections(last);
    paintRecaps(last);
    // A streamed frame leaves the pane and the header alone unless what they
    // show moved: a write there, even of the same text, restyles the transcript.
    artifacts.rememberLatestArtifact(true);
    images.sync(true);
    if (S.log.hidden || !S.root.classList.contains("is-active") || S.root.classList.contains("is-composing")) setActive(true);
    composer.syncComposer();
    if (S.streaming) {
      const now = Date.now();
      if (now - S.contextRecountAt >= 400) {
        S.contextRecountAt = now;
        context.liveStreamEstimate();
      }
    } else context.syncContextMeter();
    ui.syncLiveDock();
    if (viewport) follow.restoreThreadViewport(viewport);
  }

    function activeAssistant() {
    if (S.activeRun?.message_id) return S.messages.findLast(msg => msg.role === "assistant" && msg.id === S.activeRun.message_id) || null;
    return S.messages.findLast((msg) => msg.role === "assistant");
  }

  return {
    activeAssistant,
    dismissRecaps,
    acceptSuggestion,
    currentSuggestions,
    hideSuggestion,
    syncSuggestion,
    syncWaiting,
    hydrateHistoricalMessage,
    paint,
    paintRecaps,
    playTranscriptFx,
    restoreDisclosures,
    retireWhenFar,
    revealMessage,
    runPhase,
    saveDisclosures,
    schedulePaintLast,
    setActive,
    setPartialTranscript,
    syncAssistant,
    transcriptDomOptions,
    viewMessages,
    visibleRecaps,
    assistantSegments,
    markArriving,
    whenIdle,
  };
}

export { assistantSegments, markArriving, whenIdle };
