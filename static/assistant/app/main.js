// The assistant's ongoing conversation and its live activity drawer.
import { render as avatarSvg } from "../avatar/render.js";
import { paintPortrait } from "../avatar/pose.js";
import * as S from "./state.js";
import { api, commandId, serverNow, setCsrf } from "./net.js";
import { createStream } from "./stream.js";
import { mountAssistantVoice } from "./voice.js";
import { chatUrl, esc, renderMarkdown, wireMarkdown } from "./md.js";
import { ICONS, delegationCard, handoffLine, messageBody, waitingCard, workRow } from "./cards.js";
import { activityGroups, handoffState, railHtml, summarizes, windowStart, workspaceWindow } from "./workspace.js";
import { createSearch } from "./search.js";
import { buzz, createToast, fitViewport, holdable, portrait, reducedMotion } from "./controls.js";
import { sep } from "../../chat/sep.js";
import { FROM_KEY, backTarget, isAssistantKey } from "../../chat/assistant-core.js";

const config = JSON.parse(document.getElementById("assistant-config").textContent);
setCsrf(config.csrf);
const session = workspaceWindow();
if (document.hidden) session.leave(Date.now());
// The model the assistant's turns use (GET /assistant/state model); "" until there is one.
let turnModel = config.model || "";

// The chat this tab came from (static/chat/assistant.js): Chats, Esc on the
// page and Ctrl/Cmd+J go back to it.
let back = "";
try { back = backTarget(sessionStorage.getItem(FROM_KEY)); } catch (_) {}
// The top bar's way back sits where the chat's header toggle sits.
const backHref = back || "/chat";
const fromChat = /[?&]t=/.test(back);
const backLabel = fromChat ? "Back to chat" : "Chats";

const app = {
  model: S.initialModel(config),
  brief: {},
  settled: null,
  delegations: new Map(),
  updates: new Set(),
  debug: false,
  older: [],
  more: true,
  flash: null,
  status: "connecting",
  removed: new Map(),
  items: new Map(),
};

// ---- shell ----------------------------------------------------------------

const mount = document.querySelector("[data-assistant]");
mount.innerHTML = '<div class="as" data-mode="thread">' +
  '<header class="as-top">' +
  '<div class="as-who"><button type="button" class="as-av" data-av="hero"></button><b data-name></b></div>' +
  '<div class="as-nav"><button type="button" class="as-ib as-set" data-act="search" aria-label="Search chats" title="Search chats" aria-haspopup="dialog">' + ICONS.search + '<span>Search</span></button>' +
  '<button type="button" class="as-ib as-set" data-act="history" aria-label="History" title="History">' + ICONS.history + '<span>History</span></button>' +
  '<button type="button" class="as-ib as-set as-toggle-activity" data-act="activity" aria-label="Activity" title="Activity" aria-haspopup="dialog">' + ICONS.activity + '<span>Activity</span><b class="as-count" data-count></b></button>' +
  '<button type="button" class="as-ib as-set" data-act="menu" aria-label="Settings" title="Settings" aria-haspopup="dialog">' + ICONS.settings + '<span>Settings</span></button>' +
  '<a class="as-back" href="' + esc(backHref) + '" aria-label="' + backLabel + '" title="' + backLabel + ' (Ctrl+J)">' + ICONS.chats +
  '<span class="as-back-l">' + backLabel + '</span><span class="as-back-s">' + (fromChat ? "Chat" : "Chats") + "</span></a>" +
  "</div></header>" +
  '<div class="as-stage"><main class="as-scroll" data-scroll aria-label="Conversation" tabindex="0"><div class="as-column" data-column>' +
  '<button type="button" class="as-act is-ghost as-older" data-act="older" hidden>Earlier messages</button>' +
  '<section class="as-intro" data-welcome hidden></section>' +
  '<div class="as-log" data-log role="log" aria-label="Messages"></div>' +
  '<p class="as-live" data-live role="status"></p></div></main>' +
  '<footer class="as-dock"><div class="as-column">' +
  '<button class="as-act as-latest" data-act="latest" hidden>Latest messages ↓</button>' +
  '<button type="button" class="as-act as-update" data-act="update" aria-live="polite" hidden></button>' +
  '<form class="as-composer" data-composer>' +
  '<button type="button" class="as-act as-source" data-source data-act="detach" hidden></button>' +
  '<textarea rows="1" data-input aria-label="Message" enterkeyhint="send"></textarea>' +
  '<div class="as-tools"><button type="button" class="as-model" data-act="model" aria-haspopup="dialog"></button>' +
  '<span class="as-spacer"></span><button class="as-act is-pri as-send" data-send type="submit">' + ICONS.send + '</button></div>' +
  '</form></div></footer></div>' +
  '<aside class="as-rail" data-rail aria-label="Active work" hidden>' +
  '<header><h2>Activity</h2><button class="as-ib" data-act="collapse-rail" aria-label="Hide sidebar" title="Hide sidebar">' + ICONS.next + '</button></header>' +
  '<div data-groups></div><button class="as-act is-ghost" data-act="activity">All activity ' + ICONS.next + '</button></aside>' +
  '<dialog class="as-sheet as-activity" data-activity aria-labelledby="as-activity-title"><div class="as-sheet-in">' +
  '<header class="as-sheet-head"><h2 id="as-activity-title">Activity</h2>' +
  '<button class="as-ib" data-act="close" aria-label="Close activity">' + ICONS.x + '</button></header>' +
  '<div class="as-board">' +
  '<div class="as-btext as-md" data-btext></div>' +
  '<div class="as-brief"><span class="as-since" data-since role="status"></span>' +
  '<button class="as-act is-ghost" data-act="brief">Refresh brief</button></div>' +
  '<div class="as-md as-written" data-written></div>' +
  '<nav class="as-stats" data-stats aria-label="At a glance"></nav>' +
  '<div class="as-panels" data-panels></div></div></div></dialog>' +
  '<div class="as-toast" data-toast role="status" aria-live="polite"></div>' +
  "</div>";

const root = mount.firstElementChild;
const $ = (sel) => root.querySelector(sel);
const el = {
  drawer: $("[data-activity]"), name: $("[data-name]"), who: $(".as-who"), avatar: $("[data-av]"),
  since: $("[data-since]"), btext: $("[data-btext]"), stats: $("[data-stats]"), panels: $("[data-panels]"),
  count: $("[data-count]"), welcome: $("[data-welcome]"), written: $("[data-written]"),
  rail: $("[data-rail]"), groups: $("[data-groups]"), history: $('[data-act="history"]'), source: $("[data-source]"),
  scroll: $("[data-scroll]"), log: $("[data-log]"), live: $("[data-live]"), older: $('[data-act="older"]'), latest: $('[data-act="latest"]'),
  update: $('[data-act="update"]'), input: $("[data-input]"), form: $("[data-composer]"), send: $("[data-send]"), model: $('[data-act="model"]'), brief: $('[data-act="brief"]'),
};
portrait(el.avatar);
wireMarkdown(root);
const toast = createToast($("[data-toast]"));
let source = null;
function selectSource(hit) {
  source = hit;
  el.source.hidden = !hit;
  if (hit) {
    const title = [hit.project_name, hit.title || "New chat"].filter(Boolean).join(" / ");
    el.source.innerHTML = ICONS.chats + '<span>' + esc(title) + '</span>' + ICONS.x;
    el.source.title = "Remove source: " + title;
  }
  el.input.focus({ preventScroll: true });
}
const openSearch = createSearch(root, config.projects || [], selectSource);
let collapsed = false;
let hydrated = false;
let freshUnread = false;

// ---- derived --------------------------------------------------------------

function messages() {
  return (app.model.thread && app.model.thread.messages) || [];
}

function running() {
  const run = app.model.thread && app.model.thread.run;
  return Boolean(run && ["queued", "running"].includes(run.status));
}

function hidden(key) {
  const at = app.removed.get(key);
  return at && Date.now() - at < 20000;
}

function lists() {
  const own = app.settled ? S.threadNeeds(messages(), app.settled) : [];
  const sourceAcks = new Set(own.map((i) => i.ack).filter(Boolean));
  const needs = [...own, ...S.visibleNeeds(app.model.board.needs, app.settled).filter((i) => !sourceAcks.has(i.ack))]
    .filter((i) => !hidden(S.itemKey(i)));
  const moving = (app.model.board.moving || []).filter((i) => !hidden(S.itemKey(i)));
  return { needs, moving };
}

function avatarState(needs, moving) {
  return S.avatarState({
    flash: app.flash, thinking: running(), waiting: S.tagCounts(needs, moving).waiting, failed: S.tagCounts(needs, moving).failed,
    moving: moving.length, quiet: app.model.profile.settings && app.model.profile.settings.quiet, now: new Date(),
  });
}

// ---- paint ----------------------------------------------------------------

function paintAvatar(state) {
  const { name, avatar } = app.model.profile;
  const slot = el.avatar;
  const sig = JSON.stringify([avatar, state, name]);
  if (slot.dataset.sig === sig) return;
  slot.dataset.sig = sig;
  slot.title = "Pet " + name;
  slot.setAttribute("aria-label", slot.title);
  paintPortrait(slot, avatar, state, "as-hero");
  slot.dataset.state = state;
}

const drawn = new WeakMap();
function setHtml(node, html) {
  if (drawn.get(node) === html) return false;
  node.innerHTML = html;
  drawn.set(node, html);
  return true;
}

function wire(scope) {
  scope.querySelectorAll("[data-hold]:not([data-wired])").forEach((btn) => {
    btn.dataset.wired = "";
    holdable(btn, {
      onDone: () => act(btn.dataset.act, btn.dataset.key, btn),
      onTap: () => toast("Hold to " + (btn.dataset.act === "confirm" ? "confirm" : btn.dataset.act)),
    });
  });
}

// One count per panel, a button that brings the panel into view.
function statHtml(p) {
  const n = p.items.length;
  return '<button type="button" class="as-stat is-' + p.id + (n ? "" : " is-zero") + '" data-act="jump" data-to="' + p.id + '"' +
    (n || p.keep ? "" : " disabled") + ' aria-label="' + esc(n + " " + p.label.toLowerCase()) + '"><b>' + n + '</b><span><i class="as-dot is-' + p.tone + '"></i>' + esc(p.short) + "</span></button>";
}

function panelHtml(p, now, needs) {
  const body = !p.items.length ? '<p class="as-empty">' + ICONS.check + "<span>" + esc(p.empty || "") + "</span></p>"
    : p.items.map((i) => i.delegation ? delegationCard(i, needs) : p.work ? workRow(i, now)
      : waitingCard(i, { now, settled: app.settled, projects: config.projects, priority: important(i) ? "Important" : "Routine" })).join("");
  return '<section class="as-panel is-' + p.id + '" data-panel="' + p.id + '" tabindex="-1" aria-labelledby="as-ph-' + p.id + '">' +
    '<header class="as-ph"><i class="as-dot is-' + p.tone + '"></i><h2 id="as-ph-' + p.id + '">' + esc(p.label) + '</h2><span class="as-count">' + (p.items.length || "") + "</span></header>" +
    '<div class="as-pb">' + body + "</div></section>";
}

function reveal(panel) {
  if (!panel) return;
  panel.scrollIntoView({ block: "start", behavior: reducedMotion() ? "auto" : "smooth" });
  panel.focus({ preventScroll: true });
}

function openActivity() {
  el.drawer.append(notice);
  el.drawer.showModal();
  markSeen();
}

// Point to new returns outside the viewport without appending a second message.
function updateLink() {
  const id = app.updates.values().next().value;
  const item = app.delegations.get(id);
  el.update.hidden = !item;
  if (!item) {
    el.update.textContent = "";
    return;
  }
  const card = el.log.querySelector('[data-delegation="' + CSS.escape(id) + '"]');
  const bounds = el.scroll.getBoundingClientRect();
  const top = card?.getBoundingClientRect().top;
  if (top >= bounds.top && top < bounds.bottom - 60 && !el.drawer.open) {
    app.updates.delete(id);
    return updateLink();
  }
  const status = item.delegation.status;
  const label = status === "completed" ? "Result ready" : status.charAt(0).toUpperCase() + status.slice(1);
  el.update.textContent = label + ": " + S.itemTitle(item);
  el.update.dataset.id = id;
}

let pinned = true;
function follow() {
  if (!el.welcome.hidden) pinned = true;
  else if (pinned) el.scroll.scrollTop = el.scroll.scrollHeight;
  el.latest.hidden = pinned;
  updateLink();
}
el.scroll.addEventListener("scroll", () => {
  pinned = !el.welcome.hidden || el.scroll.scrollHeight - el.scroll.clientHeight - el.scroll.scrollTop < 48;
  el.latest.hidden = pinned;
  if (app.updates.size) updateLink();
});
const observer = new ResizeObserver(follow);
observer.observe(el.scroll);
observer.observe($("[data-column]"));

// Keep existing rows (selection, open details and focus) while the tail streams.
const rows = new Map();
const dayFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
let shown = 40;
function paintThread(needs) {
  const displayed = new Set();
  const all = messages();
  const pending = S.pendingQuestion(all, app.settled);
  const start = windowStart(all, session.boundary);
  const visible = [...app.older, ...all.slice(Math.max(start, all.length - shown))].filter((m) => !m.auto && (m.role === "assistant" || S.isUserTurn(m)));
  const reports = new Map();
  for (const { delegation: d } of app.delegations.values()) {
    if (d.summary_message_id) reports.set(d.summary_message_id, d);
  }
  let lastDay = "";
  const keep = new Set();
  let before = el.log.firstElementChild;
  for (const m of visible) {
    const id = m.id;
    if (!id || keep.has(id)) continue;
    keep.add(id);
    let row = rows.get(id);
    if (!row) {
      const node = document.createElement("article");
      node.className = "as-msg is-" + m.role;
      node.dataset.message = id;
      row = { node };
      rows.set(id, row);
    }
    const { node } = row;
    const active = running() && app.model.thread.run.message_id === id;
    const report = reports.get(id);
    const question = pending?.messageId === id ? pending.id : null;
    if (row.message !== m || row.active || active || row.report !== report || (row.returns?.length && row.working !== running()) || row.question !== question || row.settled !== app.settled || row.debug !== app.debug ||
        row.returns.some((id) => displayed.has(id)) || (row.returns.length && row.board !== app.model.board)) {
      row.items = new Map();
      row.returns = [];
      row.board = app.model.board;
      const delegation = (id) => {
        const item = app.delegations.get(id);
        if (!item) {
          // A direct Act trace can arrive before a board invalidation.
          if (active && !row.requested?.has(id)) {
            (row.requested ??= new Set()).add(id);
            scheduleBoard(250);
          }
          return null;
        }
        if (displayed.has(id)) return "";
        displayed.add(id);
        row.returns.push(id);
        const d = item.delegation;
        if (!d.summarize) return delegationCard(item, needs);
        if (d.summary_status === "completed" || (d.summary_status === "running" && running())) return "";
        if (d.summary_status === "failed") {
          const reason = d.status === "completed" ? "Summary unavailable" + sep() + "View report" : "Work " + d.status + sep() + "Review";
          return handoffLine(id, reason, false);
        }
        const blocker = d.status === "held" || needs.some((i) => d.chat && i.public_id === d.chat && ["ask", "question"].includes(i.kind));
        if (blocker) return handoffLine(id, "Waiting for your input", false);
        if (d.status === "completed") return handoffLine(id, "Preparing your answer…");
        if (!item.active) return handoffLine(id, d.detail || "Work " + d.status, false);
        return handoffLine(id, d.status === "queued" ? "Request queued…" : "Waiting for the project…");
      };
      const handoff = handoffState(m, app.settled, app.delegations);
      let html = messageBody(m, { pending, settled: app.settled, items: row.items, debug: app.debug, projects: config.projects, delegation, handoff, active });
      if (report?.chat && !active && html) html += '<a class="as-citation" href="' + esc(chatUrl(report.chat)) + '">Source chat ' + ICONS.open + '</a>';
      const expanded = app.debug && node.querySelector(".as-debug[open]");
      const wasApproval = node.querySelector(".as-card.is-proposal");
      const beforeHeight = wasApproval ? node.offsetHeight : 0;
      if (setHtml(node, html)) {
        wire(node);
        if (expanded) node.querySelector(".as-debug")?.setAttribute("open", "");
        node.hidden = !html;
        if (html && hydrated && !reducedMotion() && !document.hidden && (row.active && !active || wasApproval && handoff)) {
          const shrink = beforeHeight > node.offsetHeight;
          node.animate([
            { opacity: 0.2, transform: "translateY(4px)", ...(shrink && { height: beforeHeight + "px" }) },
            { opacity: 1, transform: "none", ...(shrink && { height: node.offsetHeight + "px" }) },
          ], { duration: 230, easing: "cubic-bezier(.2,.8,.2,1)" });
        }
      }
      Object.assign(row, { message: m, report, active, working: running(), question, settled: app.settled, debug: app.debug });
    }
    for (const id of row.returns) displayed.add(id);
    for (const [key, value] of row.items) app.items.set(key, value);
    if (!node.hidden && m.created_at) {
      const at = new Date(m.created_at);
      const day = Number.isFinite(at.getTime()) ? dayFormat.format(at) : "";
      if (lastDay && day && day !== lastDay) node.dataset.day = day;
      else delete node.dataset.day;
      lastDay = day;
    }
    node.setAttribute("aria-label", m.role === "user" ? "You" : app.model.profile.name);
    if (before !== node) el.log.insertBefore(node, before);
    before = node.nextElementSibling;
  }
  for (const [id, row] of rows) {
    if (keep.has(id)) continue;
    row.node.remove();
    rows.delete(id);
  }
  hydrated = Boolean(app.model.thread && app.settled);
  const welcome = hydrated && !running() && !el.log.querySelector(":scope > article:not([hidden])");
  const host = welcome ? el.welcome : el.who;
  if (el.avatar.parentElement !== host) {
    el.welcome.hidden = !welcome;
    el.who.classList.toggle("is-idle", welcome);
    root.dataset.mode = welcome ? "brief" : "thread";
    host.prepend(el.avatar);
  }
  el.history.classList.toggle("is-unread", freshUnread);
  el.history.title = freshUnread ? "New answer" + sep() + "Show history" : "History";
  el.history.setAttribute("aria-label", el.history.title);
  el.older.hidden = !app.more || !visible.length || !session.expanded;
  const status = { session: "Signed out. Refresh to sign in.", reconnecting: "Reconnecting…", offline: "Offline" }[app.status];
  const run = app.model.thread?.run;
  const working = running() || sending;
  const live = status || (!app.model.thread ? "Loading conversation…" : working ?
    reports.has(run?.message_id) ? "Summarizing…" : "Working…" : "");
  const indicator = status ? '<i class="as-dot is-err"></i>' : '<i class="as-spin" aria-hidden="true"></i>';
  setHtml(el.live, live ? indicator + live : "");
  el.input.placeholder = (running() ? "Steer " : "Message ") + app.model.profile.name + "…";
  const sendLabel = running() ? "Steer" : "Send";
  el.send.title = sendLabel + " (Enter)";
  el.send.setAttribute("aria-label", sendLabel);
  el.send.disabled = sending || !el.input.value.trim();
  const model = config.models?.flatMap((g) => g.models).find((m) => m.id === turnModel);
  setHtml(el.model, '<span>' + esc(model?.name || turnModel || "Choose model") + '</span>' + ICONS.next);
  follow();
}

function openHistory() {
  const reveal = session.boundary || freshUnread;
  session.restore();
  if (reveal) {
    freshUnread = false;
    shown = Math.max(shown, 40);
    pinned = true;
    paintNow();
    loadThread();
    return;
  }
  return loadOlder();
}

async function loadOlder() {
  if (el.older.disabled) return;
  el.older.disabled = true;
  try {
    if (shown < messages().length) shown += 40;
    else {
      const first = app.older[0] || messages().find((m) => m.id && !m.auto);
      const data = await api("/assistant/history?before=" + encodeURIComponent(first?.id || "") + "&limit=40");
      if (!session.expanded) return;
      app.older.unshift(...data.messages);
      app.more = data.more && data.messages.length > 0;
      if (!data.messages.length) toast("Beginning of conversation");
    }
    const anchor = el.log.firstElementChild;
    const top = anchor?.getBoundingClientRect().top;
    pinned = false;
    paintNow();
    if (anchor) el.scroll.scrollTop += anchor.getBoundingClientRect().top - top;
  } catch (error) {
    toast(error.message);
  } finally {
    el.older.disabled = false;
  }
}

function important(item) {
  const priority = item.priority || item.importance;
  return item.important ?? (priority ? priority !== "routine" : !["notice", "unread"].includes(item.kind));
}

function paintNow() {
  const now = new Date();
  const { needs, moving } = lists();
  const urgent = needs.filter(important);
  const routine = needs.filter((i) => !important(i));
  app.items = new Map();
  for (const i of [...needs, ...moving, ...app.delegations.values()]) app.items.set(S.itemKey(i), { item: i });
  const panels = S.boardPanels([...urgent, ...routine], moving, app.delegations);
  const working = panels.find((p) => p.work).items;
  el.name.textContent = app.model.profile.name;
  const groups = activityGroups(needs, working, app.model.board);
  const actionable = groups[0].reduce((n, g) => n + g.rows.length, 0);
  el.count.textContent = actionable || working.length || needs.length || "";
  el.count.classList.toggle("is-important", Boolean(urgent.length));
  el.count.parentElement.setAttribute("aria-label", "Activity: " + urgent.length + " important, " + routine.length + " routine, " + working.length + " in progress");
  const hasWork = groups.some((list) => list.length);
  el.rail.hidden = !hasWork || collapsed;
  root.classList.toggle("has-rail", !el.rail.hidden);
  setHtml(el.groups, railHtml(groups, app.model.board.overflow));
  const summary = renderMarkdown(S.briefFallback(needs, moving));
  setHtml(el.btext, summary);
  const b = app.brief;
  el.brief.hidden = !app.model.profile.settings?.features?.brief;
  el.brief.disabled = Boolean(b.pending);
  el.since.textContent = b.pending ? "Writing brief…" : b.text && b.generated_at ? "Written " + S.relTime(b.generated_at, now) : "Live from your chats";
  setHtml(el.written, !el.brief.hidden && !b.pending && b.text ? renderMarkdown(b.text) : "");
  setHtml(el.stats, panels.filter((p) => p.stat).map(statHtml).join(""));
  if (setHtml(el.panels, panels.filter((p) => p.keep || p.items.length).map((p) => panelHtml(p, now, needs)).join(""))) wire(el.panels);
  paintAvatar(avatarState(needs, working));
  paintThread(needs);
}

let frame = 0;
function paint() {
  if (frame) return;
  frame = requestAnimationFrame(() => {
    frame = 0;
    paintNow();
  });
}

function flash(state, ms = 1800) {
  app.flash = state;
  paint();
  clearTimeout(flash.timer);
  flash.timer = setTimeout(() => {
    app.flash = null;
    paint();
  }, ms);
}

// ---- data -----------------------------------------------------------------

let threadLoad = null;
let threadAgain = false;
let threadRetryTimer = 0;
let threadRetryAttempt = 0;
function loadThread() {
  clearTimeout(threadRetryTimer);
  if (threadLoad) {
    threadAgain = true;
    return threadLoad;
  }
  threadLoad = api("/chat/threads/" + encodeURIComponent(app.model.threadId) + (session.peek ? "?peek=1" : ""))
    .then((t) => {
      threadRetryAttempt = 0;
      acceptThread(t);
    })
    .catch((error) => {
      console.warn("assistant thread", error);
      if (error && error.status === 401) {
        app.status = "session";
        paint();
        return;
      }
      if (!streamStarted) {
        app.status = navigator.onLine ? "reconnecting" : "offline";
        paint();
        const delay = Math.min(30000, 700 * 2 ** Math.min(threadRetryAttempt++, 6)) * (0.75 + Math.random() * 0.5);
        threadRetryTimer = setTimeout(loadThread, delay);
      }
    })
    .finally(() => {
      threadLoad = null;
      if (threadAgain) {
        threadAgain = false;
        loadThread();
      }
    });
  return threadLoad;
}

function applyWindow(t, cached = false) {
  const reset = session.accept(t, serverNow(), cached);
  if (reset) {
    shown = 40;
    app.older = [];
    app.more = true;
    pinned = true;
  }
  const cut = windowStart(t.messages, session.boundary);
  freshUnread = Boolean(t.unread && cut && cut === t.messages.length);
  return reset;
}

let streamStarted = false;
function acceptThread(t) {
  if (!t || !Array.isArray(t.messages)) return;
  const prev = app.model.thread;
  if (prev && t.revision < prev.revision) return;
  if (!applyWindow(t) && prev) shown += Math.max(0, t.messages.length - prev.messages.length);
  if (t.unread && !freshUnread && !document.hidden && t.event_cursor != null) {
    // A peek never reads a hidden result. A visible, newer answer can now be acknowledged.
    api("/chat/threads/" + encodeURIComponent(app.model.threadId) + "?observed_cursor=" + encodeURIComponent(t.event_cursor)).catch(() => {});
  }
  const live = Boolean(t.run && ["queued", "running"].includes(t.run.status));
  const sameLive = streamStarted && live && prev && prev.run && ["queued", "running"].includes(prev.run.status) &&
    prev.run.id === t.run.id && Number(t.event_cursor) < stream.cursor;
  const keepLive = sameLive ? (prev.messages || []).find((m) => m.id === t.run.message_id) || null : null;
  const nextThread = keepLive
    ? { ...t, messages: t.messages.map((m) => (m.id === keepLive.id ? keepLive : m)), run: { ...t.run, status: prev.run.status } }
    : t;
  app.model = { ...app.model, thread: nextThread };
  if (!streamStarted) {
    streamStarted = true;
    stream.start(t.event_cursor);
  } else if (live && Number(t.event_cursor) < stream.cursor && !keepLive) {
    // The live reply is durable only to its stamped cursor: replay from there.
    stream.start(t.event_cursor);
  }
  paint();
}

let boardTimer = 0;
let boardEpoch = 0;
function scheduleBoard(ms = 1200) {
  clearTimeout(boardTimer);
  boardTimer = setTimeout(async () => {
    if (document.hidden) return;
    const epoch = ++boardEpoch;
    loadReceipts();
    try {
      const data = await api("/assistant/state?workspace=1");
      if (epoch !== boardEpoch) return;
      const f = S.boardFlash(app.model.board, data.board);
      app.model = { ...app.model, board: data.board, profile: data.profile };
      if (typeof data.model === "string") turnModel = data.model;
      if (f) flash(f);
      paint();
    } catch (_) {}
  }, ms);
}

let briefEpoch = 0;
function clearBrief() {
  briefEpoch += 1;
  app.brief = {};
}

async function loadBrief() {
  if (app.brief.pending) return;
  const epoch = ++briefEpoch;
  app.brief.pending = true;
  paint();
  try {
    const data = await api("/assistant/brief");
    if (epoch !== briefEpoch) return;
    app.brief = data;
    if (data.pending) setTimeout(() => {
      if (epoch !== briefEpoch) return;
      app.brief.pending = false;
      toast("Brief not ready. Try refreshing again.");
      paint();
    }, 35000);
    else if (!data.text) toast("No written brief available.");
  } catch (error) {
    if (epoch !== briefEpoch) return;
    app.brief.pending = false;
    toast(error.message);
  }
  paint();
  markSeen();
}

let seenFor = null;
function markSeen() {
  const fp = app.brief.fingerprint;
  if (!el.drawer.open || !fp || app.brief.pending || seenFor === fp || document.visibilityState !== "visible") return;
  seenFor = fp;
  setTimeout(() => api("/assistant/seen", { method: "POST", body: { fingerprint: fp } }).catch(() => {}), 1500);
}

async function handleEvents(events) {
  let refresh = false;
  for (const event of events) {
    const p = event.payload || {};
    if ((event.type === "assistant.updated" && p.profile) || (event.type === "assistant.board" && p.board)) boardEpoch += 1;
    if ((event.type === "assistant.board" && p.invalidated) || event.type === "assistant.dismissed") {
      boardEpoch += 1;
      if (event.type === "assistant.dismissed") {
        clearBrief();
        if (p.ack) app.settled = { ...app.settled, [p.ack]: { state: "dismissed" } };
      }
      refresh = true;
    } else if (event.type === "assistant.updated") scheduleBoard(250);
    if (event.type === "run.completed" && event.thread_id === app.model.threadId) refresh = true;
    const out = S.reduce(app.model, event);
    app.model = out.model;
    for (const fx of out.effects) {
      if (fx === "thread") loadThread();
      else if (fx === "brief" && app.brief.pending) {
        briefEpoch += 1;
        app.brief = { ...app.brief, text: p.text ?? null, fingerprint: p.fingerprint, generated_at: new Date().toISOString(), pending: false };
        markSeen();
      } else if (fx.startsWith("flash:")) flash(fx.slice(6));
    }
  }
  if (refresh) scheduleBoard(250);
  paint();
}

let reconnectNotice;
const stream = createStream({
  thread: app.model.threadId,
  onEvents: handleEvents,
  onResync: async () => {
    streamStarted = false;
    scheduleBoard(0);
    await loadThread();
  },
  onStatus: (s) => {
    clearTimeout(reconnectNotice);
    const was = app.status;
    if (s === "reconnecting" && was !== "reconnecting") {
      reconnectNotice = setTimeout(() => { app.status = s; paint(); }, 1200);
      return;
    }
    app.status = s;
    if (s === "live" && was !== "connecting") {
      scheduleBoard(0);
    }
    paint();
  },
});

// ---- answers ----------------------------------------------------------------

function fitInput() {
  el.input.style.height = "auto";
  el.input.style.height = el.input.scrollHeight + "px";
  el.send.disabled = sending || !el.input.value.trim();
}
const draftKey = "fuse.assistant.draft." + app.model.threadId;
function saveDraft() {
  try {
    if (el.input.value) sessionStorage.setItem(draftKey, el.input.value);
    else sessionStorage.removeItem(draftKey);
  } catch (_) {}
}
try { el.input.value = sessionStorage.getItem(draftKey) || ""; } catch (_) {}
el.input.addEventListener("input", () => { fitInput(); saveDraft(); });
el.input.addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || e.shiftKey || e.altKey || e.isComposing || e.keyCode === 229) return;
  e.preventDefault();
  if (!e.repeat) el.form.requestSubmit();
});
el.form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = el.input.value;
  if (!text.trim()) return;
  el.input.focus({ preventScroll: true });
  const hit = source;
  const ref = hit ? "\n\n[Selected source: " + JSON.stringify({ chat: hit.chat, message_id: hit.message_id, role: hit.role }) + "]" : "";
  if (await send(text.trim() + ref) && el.input.value === text) {
    if (source === hit && hit) selectSource(null);
    el.input.value = "";
    saveDraft();
    fitInput();
  }
});

let sending = false;
function send(text, btn) {
  if (sending) return;
  if (!turnModel && !running()) {
    toast("Pick a model for " + app.model.profile.name + " in Settings");
    if (el.drawer.open) el.drawer.close();
    openSheet("model");
    return;
  }
  sending = true;
  const scope = btn && (btn.closest(".as-card") || btn);
  if (btn) btn.disabled = true;
  if (scope) scope.classList.add("is-busy");
  buzz(8);
  return deliver({ cid: commandId(), text }).finally(() => {
    sending = false;
    paint();
    if (btn) btn.disabled = false;
    if (scope) scope.classList.remove("is-busy");
  });
}

async function deliver(entry) {
  paint();
  try {
    if (!app.model.thread) await loadThread();
    const t = app.model.thread;
    if (!t) throw new Error("The conversation did not load.");
    const id = encodeURIComponent(app.model.threadId);
    const res = running()
      ? await api("/chat/threads/" + id + "/steer", { method: "POST", body: { text: entry.text, command_id: entry.cid } })
      : await api("/chat/threads/" + id + "/turns", { method: "POST", body: { text: entry.text, expected_revision: t.revision, command_id: entry.cid, model: turnModel } });
    pinned = true;
    acceptThread(res.thread);
    if (el.drawer.open) el.drawer.close();
    return true;
  } catch (error) {
    if (error.status === 409 && !entry.retried) {
      entry.retried = true;
      await loadThread();
      return deliver(entry);
    }
    toast(error.status === 0 ? "Not sent: you are offline." : "Not sent: " + (error.message || "error"));
  }
}

// ---- actions --------------------------------------------------------------

function rowsFor(key) {
  return [...root.querySelectorAll('.as-row[data-key="' + CSS.escape(key) + '"]')];
}

const collapseTimers = new Map();
const inFlight = new Set();

function cancelCollapse(key) {
  const timer = collapseTimers.get(key);
  if (timer) {
    clearTimeout(timer);
    collapseTimers.delete(key);
  }
  for (const row of rowsFor(key)) {
    row.classList.remove("is-gone");
    row.style.height = "";
  }
}

function collapse(key) {
  cancelCollapse(key);
  const rows = rowsFor(key);
  for (const row of rows) {
    row.style.height = row.offsetHeight + "px";
    void row.offsetHeight;
    row.classList.add("is-gone");
  }
  const timer = setTimeout(() => {
    collapseTimers.delete(key);
    app.removed.set(key, Date.now());
    paint();
  }, rows.length ? 300 : 0);
  collapseTimers.set(key, timer);
}

async function act(action, key, btn) {
  const entry = key && app.items.get(key);
  if (action === "later" && entry && entry.item && entry.item.ack) {
    const flightKey = "later:" + key;
    if (inFlight.has(flightKey)) return;
    inFlight.add(flightKey);
    const ack = entry.item.ack;
    const scope = btn && (btn.closest(".as-card, .as-mv, .as-dr") || btn);
    if (btn) btn.disabled = true;
    if (scope) scope.classList.add("is-busy");
    try {
      await api("/assistant/acks", { method: "POST", body: { ack, later: true } });
    } catch (error) {
      return toast(error.message);
    } finally {
      inFlight.delete(flightKey);
      if (btn) btn.disabled = false;
      if (scope) scope.classList.remove("is-busy");
    }
    buzz(8);
    collapse(key);
    toast("Back in 2 hours", { label: "Undo", run: () => {
      cancelCollapse(key);
      app.removed.delete(key);
      api("/assistant/acks", { method: "POST", body: { ack, undo: true } }).then(() => scheduleBoard(300), (error) => toast(error.message));
      paint();
    } });
    return;
  }
  if (action === "review" && entry) {
    if (!el.drawer.open) openActivity();
    return reveal(el.panels.querySelector('.as-card[data-key="' + CSS.escape(key) + '"]'));
  }
  if (action === "answer") return send(btn.dataset.say, btn);
  if (action === "fill" && entry && entry.item.public_id) return fill(entry.item, btn.dataset.say, btn);
  if (action === "confirm" || action === "dismiss-proposal") {
    const p = entry && (entry.proposal || (entry.item && entry.item.proposal));
    if (p) return resolveProposal(p, action === "confirm");
    return;
  }
  const item = entry && entry.item;
  const req = item && S.actionRequest(item, action);
  if (!req || inFlight.has(key)) return;
  inFlight.add(key);
  const scope = btn && (btn.closest(".as-card, .as-mv, .as-dr") || btn);
  scope.classList.add("is-busy");
  try {
    const data = await api(req.url, { method: req.method || "POST", body: req.body });
    buzz(14);
    if (item.delegation) {
      const result = action === "check" ? data.error || (data.hit ? "Condition met" : "Condition not met")
        : action === "pause" ? "Paused" : S.ACTION_DONE[action];
      toast(result + ": " + S.clip(S.itemTitle(item), 32));
      scheduleBoard(0);
      return;
    }
    if (action === "dismiss") {
      clearBrief();
      paint();
      if (item.own) {
        app.settled = { ...app.settled, [item.ack]: { state: "dismissed" } };
        return;
      }
    }
    toast(S.ACTION_DONE[action] + ": " + S.clip(S.itemTitle(item), 32));
    if (action === "resume") flash("working", 1600);
    collapse(key);
    if (action === "stop" || action === "resume") scheduleBoard(1500);
    else scheduleBoard(2500);
  } catch (error) {
    toast(error.message);
  } finally {
    inFlight.delete(key);
    scope.classList.remove("is-busy");
  }
}

// A chat question's answer goes into that chat's composer (a synced draft,
// app/chat_drafts.py), never sent from here: the user reads it there and sends.
async function fill(item, text, btn) {
  const flightKey = "fill:" + item.public_id;
  if (inFlight.has(flightKey)) return;
  inFlight.add(flightKey);
  const scope = btn && (btn.closest(".as-card") || btn);
  if (btn) btn.disabled = true;
  if (scope) scope.classList.add("is-busy");
  buzz(8);
  try {
    await api("/chat/drafts", { method: "PUT", body: { key: item.public_id, text, origin: "assistant", if_empty: true } });
    location.assign(chatUrl(item.public_id));
  } catch (error) {
    if (error.status === 409) {
      toast("Your saved draft was kept.", { label: "Open chat", run: () => location.assign(chatUrl(item.public_id)) });
    } else toast(error.message);
  } finally {
    inFlight.delete(flightKey);
    if (btn) btn.disabled = false;
    if (scope) scope.classList.remove("is-busy");
  }
}

let receiptsEpoch = 0;
async function loadReceipts() {
  const epoch = ++receiptsEpoch;
  try {
    const { receipts, delegations } = await api("/assistant/receipts");
    if (epoch !== receiptsEpoch) return;
    const items = S.delegationItems(delegations);
    const updates = new Set();
    for (const [id, item] of items) {
      const before = app.delegations.get(id)?.delegation;
      const { status, result, delivery } = item.delegation;
      if (!app.settled || delivery === "detached" || item.delegation.summarize || (!result && ["running", "queued", "paused", "watching"].includes(status))) continue;
      if (app.updates.has(id) || before?.status !== status || before?.result !== result || before?.last_fire_at !== item.delegation.last_fire_at) updates.add(id);
    }
    app.updates = updates;
    app.delegations = items;
    app.settled = { ...app.settled, ...receipts };
    paint();
  } catch (error) {
    if (epoch !== receiptsEpoch) return;
    toast("Could not load action results: " + error.message, { label: "Retry", run: loadReceipts });
  }
}

async function resolveProposal(p, confirm) {
  if (app.settled[p.id]?.processing || ["processing", "busy", "done", "dismissed"].includes(app.settled[p.id]?.state)) return;
  function settle(state, text) {
    app.settled = { ...app.settled, [p.id]: { state, text, confirm } };
    paint();
  }
  settle("busy");
  try {
    const body = { proposal: p };
    if (confirm && summarizes(p)) body.summarize = true;
    const res = await api(confirm ? "/assistant/actions" : "/assistant/receipts", { method: "POST", body });
    if (res?.ok === false && res.error !== "already done") throw new Error(res.error || "That did not work.");
    if (res?.error === "already done") {
      settle("failed", "Already handled. Refreshing the result…");
      return loadReceipts();
    }
    const done = confirm;
    if (!done || p.action === "dismiss_item") clearBrief();
    settle(done ? "done" : "dismissed", res?.result_text || (done ? "Done" : "Dismissed"));
    buzz(14);
    if (done && !summarizes(p)) flash("done");
    if (done && summarizes(p) && el.drawer.open) el.drawer.close();
    scheduleBoard();
  } catch (error) {
    settle("failed", error.message);
  }
  loadReceipts();
}

// Keep the toast (including Later's undo) inside the active modal.
const notice = $("[data-toast]");
el.drawer.addEventListener("close", () => root.append(notice));

root.addEventListener("click", (e) => {
  const t = e.target.closest("[data-act]");
  if (e.target === el.drawer) return el.drawer.close();
  if (!t || t.hasAttribute("data-hold")) return;
  const a = t.dataset.act;
  if (a === "open") return;
  if (a === "search") return openSearch();
  if (a === "history") return openHistory();
  if (a === "detach") return selectSource(null);
  if (a === "collapse-rail") { collapsed = true; paint(); return; }
  if (a === "activity") {
    if (collapsed) { collapsed = false; paint(); }
    return openActivity();
  }
  if (a === "inspect") {
    openActivity();
    return reveal(el.panels.querySelector('[tabindex][data-key="' + CSS.escape(t.dataset.key) + '"]'));
  }
  if (a === "update") {
    const id = t.dataset.id;
    app.updates.delete(id);
    updateLink();
    const sel = '[data-delegation="' + CSS.escape(id) + '"]';
    const card = t.matches(".as-handoff") ? null : el.log.querySelector(sel);
    if (!card) openActivity();
    else pinned = false;
    return reveal(card || el.panels.querySelector(sel));
  }
  if (a === "close") return el.drawer.close();
  if (a === "brief") return loadBrief();
  if (a === "older") return loadOlder();
  if (a === "latest") {
    pinned = true;
    follow();
    el.input.focus({ preventScroll: true });
    return;
  }
  if (a === "menu") return openSheet();
  if (a === "model") return openSheet("model");
  if (a === "jump") return reveal(el.panels.querySelector('[data-panel="' + CSS.escape(t.dataset.to) + '"]'));
  act(a, t.dataset.key, t);
});

document.addEventListener("keydown", (e) => {
  if (e.defaultPrevented || document.querySelector("dialog[open]") || document.querySelector(".as-setup")) return;
  const typing = e.target.closest && e.target.closest("input, textarea, select, [contenteditable]");
  if (isAssistantKey(e)) {
    e.preventDefault();
    location.assign(back || "/chat");
    return;
  }
  if (!typing && e.key === "/" && !(e.ctrlKey || e.metaKey || e.altKey)) {
    e.preventDefault();
    el.input.focus({ preventScroll: true });
  }
  if (e.key === "Escape" && e.target === el.input) el.input.blur();
  if (e.key === "Escape" && !typing && back) location.assign(back);
});

// ---- settings and setup ---------------------------------------------------

const ctx = {
  api, toast,
  profile: () => app.model.profile,
  models: config.models || [],
  projects: config.projects || [],
  model: () => turnModel,
  debug: () => app.debug,
  setDebug(enabled) {
    app.debug = enabled;
    paint();
  },
  setModel(id) {
    boardEpoch += 1;
    turnModel = id || "";
    paint();
  },
  setProfile(profile) {
    if (!profile) return;
    boardEpoch += 1;
    app.model = { ...app.model, profile };
    paint();
  },
  runSetup: () => runSetup(),
};

function openSheet(start) {
  buzz(6);
  import("./sheet.js").then((m) => m.openSheet(ctx, start));
}

function runSetup() {
  return import("./setup.js").then((m) => m.runSetup(ctx));
}

// A debugging aid: --eval in the QA browser feeds made-up events through it.
window.fuseAssistant = { app, receive: handleEvents, paint };

// The view transition to a chat (static/assistant/page-transition.css): only
// chat pages opt in besides this one, and the page that is left decides, as
// the chat page does for the way here (static/chat/assistant.js).
window.addEventListener("pageswap", (e) => {
  let to = "";
  try { to = new URL(e.activation?.entry?.url).pathname; } catch (_) {}
  if (e.viewTransition && !backTarget(to)) e.viewTransition.skipTransition();
});

fitViewport(root);
if (el.input.value) fitInput();
mountAssistantVoice({
  input: el.input, form: el.form, config: config.speech,
  renderAvatar: () => avatarSvg(app.model.profile.avatar, "idle", { uid: "as-voice" }),
});
paintNow();
loadThread();
loadReceipts();
if (!app.model.profile.setup_done) runSetup();
setInterval(paint, 60000);
function onReturn() {
  if (session.enter(Date.now()) && app.model.thread) {
    applyWindow(app.model.thread, true);
    paintNow();
  }
  loadThread();
  scheduleBoard(0);
  markSeen();
}
window.addEventListener("pagehide", () => session.leave(Date.now()));
window.addEventListener("pageshow", (e) => { if (e.persisted) onReturn(); });
document.addEventListener("visibilitychange", () => {
  if (document.hidden) session.leave(Date.now());
  else onReturn();
});
window.addEventListener("online", () => {
  if (!streamStarted && app.status !== "session") {
    threadRetryAttempt = 0;
    loadThread();
  }
});
