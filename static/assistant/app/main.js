// The assistant page (docs/assistant.md › Page): a dashboard, with no
// conversation. The brief, the at-a-glance counts and the panels of waiting
// and moving work, kept current by the live socket. The assistant's thread
// stays behind it: its open question and proposals show as waiting cards, and
// answering one sends the answer there. Setup and the settings sheet load on
// demand (setup.js, sheet.js).
import { render as avatarSvg } from "../avatar/render.js";
import * as S from "./state.js";
import { api, commandId, setCsrf } from "./net.js";
import { createStream } from "./stream.js";
import { chatUrl, esc, renderMarkdown } from "./md.js";
import { ICONS, waitingCard, workRow } from "./cards.js";
import { buzz, createToast, fitViewport, holdable, reducedMotion } from "./controls.js";
import { FROM_KEY, backTarget, isAssistantKey } from "../../chat/assistant-core.js";

const SETTLED = "fuse.assistant.settled.v1";
const BRIEF_WAIT_MS = 15000;

const config = JSON.parse(document.getElementById("assistant-config").textContent);
setCsrf(config.csrf);
// The model the assistant's turns use (GET /assistant/state model); "" until there is one.
let turnModel = config.model || "";

// The chat this tab came from (static/chat/assistant.js): Chats, Esc on the
// brief and Ctrl/Cmd+J go back to it.
let back = "";
try { back = backTarget(sessionStorage.getItem(FROM_KEY)); } catch (_) {}
// The top bar's way back sits where the chat's header toggle sits.
const backHref = back || "/chat";
const fromChat = /[?&]t=/.test(back);

const store = {
  get(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch (_) { return fallback; }
  },
  set(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (_) {}
  },
};

const app = {
  model: S.initialModel(config),
  brief: { text: null, pending: true, loaded: false, since: Date.now() },
  settled: store.get(SETTLED, {}),
  flash: null,
  status: "connecting",
  removed: new Map(),
  items: new Map(),
};

// ---- shell ----------------------------------------------------------------

const mount = document.querySelector("[data-assistant]");
mount.innerHTML = '<div class="as">' +
  '<header class="as-top">' +
  '<a class="as-crumb" href="' + esc(backHref) + '">Chats</a>' +
  '<span class="as-who"><span class="as-who-t"><b data-name></b><span class="as-tags" data-tags></span></span></span>' +
  '<span class="as-spacer"></span>' +
  '<button type="button" class="as-ib as-set" data-act="menu" aria-label="Settings" aria-haspopup="dialog">' + ICONS.settings + "<span>Settings</span></button>" +
  '<a class="as-back" href="' + esc(backHref) + '" title="' + (fromChat ? "Back to the chat" : "Chats") + ' (Ctrl+J)">' + ICONS.chats +
  '<span class="as-back-l">' + (fromChat ? "Back to chat" : "Chats") + '</span><span class="as-back-s">' + (fromChat ? "Chat" : "Chats") + "</span></a>" +
  "</header>" +
  '<div class="as-board" data-board role="region" aria-label="Overview"><div class="as-board-in">' +
  '<section class="as-brief" data-brief aria-label="Brief">' +
  '<div class="as-hero"><button type="button" class="as-av is-lg" data-av="hero" data-act="menu" aria-haspopup="dialog"></button>' +
  '<div class="as-hero-t"><h1 class="as-greet" data-greet></h1><p class="as-since" data-since></p></div></div>' +
  '<div class="as-btext as-md" data-btext aria-live="polite"></div></section>' +
  '<nav class="as-stats" data-stats aria-label="At a glance"></nav>' +
  '<div class="as-panels" data-panels></div>' +
  "</div></div>" +
  '<div class="as-toast" data-toast role="status" aria-live="polite"></div>' +
  "</div>";

const root = mount.firstElementChild;
const $ = (sel) => root.querySelector(sel);
const el = {
  board: $("[data-board]"), name: $("[data-name]"), tags: $("[data-tags]"),
  greet: $("[data-greet]"), since: $("[data-since]"), btext: $("[data-btext]"), stats: $("[data-stats]"), panels: $("[data-panels]"),
  heroAv: $('[data-av="hero"]'),
};
const toast = createToast($("[data-toast]"));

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
  const needs = [...S.threadNeeds(messages(), app.settled), ...S.visibleNeeds(app.model.board.needs)]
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

function briefMarkdown(needs, moving) {
  const b = app.brief;
  if (b.text) return b.text;
  return S.briefFallback(needs, moving);
}

function briefWaiting() {
  const b = app.brief;
  return !b.text && (!b.loaded || (b.pending && Date.now() - b.since < BRIEF_WAIT_MS));
}

// ---- paint ----------------------------------------------------------------

function paintAvatars(state) {
  const spec = app.model.profile.avatar;
  const sig = JSON.stringify(spec) + state;
  root.querySelectorAll("[data-av]").forEach((slot) => {
    if (slot.dataset.sig === sig) return;
    slot.dataset.sig = sig;
    slot.innerHTML = avatarSvg(spec, state, { uid: "as-" + slot.dataset.av });
    slot.dataset.state = state;
  });
}

function tagsHtml(needs, moving) {
  const c = S.tagCounts(needs, moving);
  let out = "";
  if (c.waiting) out += '<span class="as-tag"><i class="as-dot is-wait"></i>' + c.waiting + " waiting</span>";
  if (c.failed) out += '<span class="as-tag"><i class="as-dot is-err"></i>' + c.failed + " failed</span>";
  if (c.asked) out += '<span class="as-tag"><i class="as-dot is-info"></i>' + c.asked + (c.asked === 1 ? " question" : " questions") + "</span>";
  if (c.running) out += '<span class="as-tag"><i class="as-dot is-run"></i>' + c.running + " running</span>";
  if (c.ready && !c.waiting) out += '<span class="as-tag"><i class="as-dot is-ok"></i>' + c.ready + " ready</span>";
  if (app.status === "session") out += '<span class="as-tag is-off">Signed out</span>';
  else if (app.status === "offline" || app.status === "reconnecting") out += '<span class="as-tag is-off">' + (app.status === "offline" ? "Offline" : "Reconnecting") + "</span>";
  if (!out) out = '<span class="as-tag is-quiet">All clear</span>';
  return out;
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

function panelHtml(p, now) {
  const body = !p.items.length ? '<p class="as-empty">' + ICONS.check + "<span>" + esc(p.empty || "") + "</span></p>"
    : p.work ? p.items.map((i) => workRow(i, now)).join("")
    : p.items.map((i) => waitingCard(i, { now, settled: app.settled })).join("");
  return '<section class="as-panel is-' + p.id + '" data-panel="' + p.id + '" tabindex="-1" aria-labelledby="as-ph-' + p.id + '">' +
    '<header class="as-ph"><i class="as-dot is-' + p.tone + '"></i><h2 id="as-ph-' + p.id + '">' + esc(p.label) + '</h2><span class="as-count">' + (p.items.length || "") + "</span></header>" +
    '<div class="as-pb">' + body + "</div></section>";
}

function jump(id) {
  const panel = el.panels.querySelector('[data-panel="' + CSS.escape(id) + '"]');
  if (!panel) return;
  panel.scrollIntoView({ block: "start", behavior: reducedMotion() ? "auto" : "smooth" });
  panel.focus({ preventScroll: true });
}

function paintNow() {
  const now = new Date();
  const { needs, moving } = lists();
  app.items = new Map();
  for (const i of [...needs, ...moving]) app.items.set(S.itemKey(i), { item: i });
  el.name.textContent = app.model.profile.name;
  el.heroAv.setAttribute("aria-label", "Settings for " + app.model.profile.name);
  setHtml(el.tags, tagsHtml(needs, moving));

  el.greet.textContent = S.greeting(now);
  const b = app.brief;
  el.since.textContent = app.status === "session" ? "Session ended. Refresh to sign in." : app.status === "offline" ? "Offline. This is what I knew last." : b.text && b.pending ? "Updating\u2026" : b.text && b.generated_at ? "Written " + S.relTime(b.generated_at, now) : briefWaiting() ? "Catching up\u2026" : "Live from your chats";
  const skel = briefWaiting();
  if (setHtml(el.btext, skel
    ? '<p class="as-skel" aria-label="Writing your brief"><span></span><span></span><span></span></p>'
    : renderMarkdown(briefMarkdown(needs, moving))) && !skel && el.btext.dataset.skel) {
    // The written brief replaces the skeleton: let it settle in, not pop.
    el.btext.classList.remove("is-in");
    void el.btext.offsetWidth;
    el.btext.classList.add("is-in");
  }
  el.btext.dataset.skel = skel ? "1" : "";

  const panels = S.boardPanels(needs, moving);
  setHtml(el.stats, panels.filter((p) => p.stat).map(statHtml).join(""));
  if (setHtml(el.panels, panels.filter((p) => p.keep || p.items.length).map((p) => panelHtml(p, now)).join(""))) wire(el.panels);
  paintAvatars(avatarState(needs, moving));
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
  threadLoad = api("/chat/threads/" + encodeURIComponent(app.model.threadId))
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

let streamStarted = false;
function acceptThread(t) {
  if (!t || !Array.isArray(t.messages)) return;
  const prev = app.model.thread;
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
    const epoch = ++boardEpoch;
    try {
      const data = await api("/assistant/state");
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
async function loadBrief(retry = true) {
  const epoch = ++briefEpoch;
  try {
    const data = await api("/assistant/brief");
    if (epoch !== briefEpoch) return;
    app.brief = { ...data, loaded: true, since: app.brief.since };
    if (data.pending && !data.text) setTimeout(paint, BRIEF_WAIT_MS + 50);
    // A failed write sends no event. Recheck once after the server's 30 s timeout.
    if (data.pending) setTimeout(() => {
      if (epoch !== briefEpoch) return;
      if (retry) return loadBrief(false);
      app.brief.pending = false;
      paint();
    }, 35000);
  } catch (_) {
    if (epoch !== briefEpoch) return;
    app.brief = { ...app.brief, pending: false, loaded: true };
  }
  paint();
  markSeen();
}

let seenFor = null;
function markSeen() {
  const fp = app.brief.fingerprint;
  if (!fp || app.brief.pending || seenFor === fp || document.visibilityState !== "visible") return;
  seenFor = fp;
  setTimeout(() => api("/assistant/seen", { method: "POST", body: { fingerprint: fp } }).catch(() => {}), 1500);
}

async function handleEvents(events) {
  for (const event of events) {
    const p = event.payload || {};
    if ((event.type === "assistant.updated" && p.profile) || (event.type === "assistant.board" && p.board)) boardEpoch += 1;
    const out = S.reduce(app.model, event);
    app.model = out.model;
    for (const fx of out.effects) {
      if (fx === "thread") loadThread();
      else if (fx === "brief") {
        briefEpoch += 1;
        app.brief = { ...app.brief, text: p.text ?? null, fingerprint: p.fingerprint, generated_at: new Date().toISOString(), pending: false, loaded: true };
        markSeen();
      } else if (fx.startsWith("flash:")) flash(fx.slice(6));
    }
  }
  paint();
}

const stream = createStream({
  thread: app.model.threadId,
  onEvents: handleEvents,
  onResync: async () => {
    streamStarted = false;
    scheduleBoard(0);
    await loadThread();
  },
  onStatus: (s) => {
    const was = app.status;
    app.status = s;
    if (s === "live" && was !== "live" && was !== "connecting") scheduleBoard(0);
    paint();
  },
});

// ---- answers ----------------------------------------------------------------

// An option on the assistant's question card goes to its thread as the user's turn.
let sending = false;
function send(text, btn) {
  if (sending) return;
  if (!turnModel) {
    toast("Pick a model for " + app.model.profile.name + " in Settings");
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
    if (btn) btn.disabled = false;
    if (scope) scope.classList.remove("is-busy");
  });
}

async function deliver(entry) {
  entry.failed = "";
  paint();
  try {
    if (!app.model.thread) await loadThread();
    const t = app.model.thread;
    if (!t) throw new Error("The conversation did not load.");
    const id = encodeURIComponent(app.model.threadId);
    const res = running()
      ? await api("/chat/threads/" + id + "/steer", { method: "POST", body: { text: entry.text, command_id: entry.cid } })
      : await api("/chat/threads/" + id + "/turns", { method: "POST", body: { text: entry.text, expected_revision: t.revision, command_id: entry.cid, model: turnModel } });
    toast("Sent to " + app.model.profile.name);
    acceptThread(res.thread);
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
  if (action === "answer") return send(btn.dataset.say, btn);
  if (action === "fill" && entry && entry.item.public_id) return fill(entry.item, btn.dataset.say, btn);
  if (action === "confirm" || action === "dismiss-proposal") {
    const p = entry && (entry.proposal || (entry.item && entry.item.proposal));
    if (p) return action === "confirm" ? confirmProposal(p) : settle(p.id, { state: "dismissed" });
    return;
  }
  const item = entry && entry.item;
  const req = item && S.actionRequest(item, action);
  if (!req) return;
  const scope = btn && (btn.closest(".as-card, .as-mv, .as-dr") || btn);
  scope.classList.add("is-busy");
  try {
    await api(req.url, { method: "POST", body: req.body });
    buzz(14);
    toast(S.ACTION_DONE[action] + ": " + S.clip(S.itemTitle(item), 32));
    if (action === "resume") flash("working", 1600);
    collapse(key);
    if (action === "stop" || action === "resume") scheduleBoard(1500);
    else scheduleBoard(2500);
  } catch (error) {
    toast(error.message);
  } finally {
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

function settle(id, value) {
  if (value) app.settled[id] = value;
  else delete app.settled[id];
  const keep = Object.fromEntries(Object.entries(app.settled).filter(([, v]) => v.state === "done" || v.state === "dismissed").slice(-200));
  store.set(SETTLED, keep);
  paint();
}

async function confirmProposal(p) {
  settle(p.id, { state: "busy" });
  try {
    const res = await api("/assistant/actions", { method: "POST", body: { proposal: p } });
    if (res && res.ok) {
      buzz(14);
      flash("done");
      settle(p.id, { state: "done", text: res.result_text || "Done" });
    } else if (res && res.error === "already done") settle(p.id, { state: "done", text: "Already done" });
    else settle(p.id, { state: "failed", text: (res && res.error) || "That did not work." });
  } catch (error) {
    settle(p.id, { state: "failed", text: error.status === 404 ? "Confirming is not available yet." : error.message });
  }
}

root.addEventListener("click", (e) => {
  const t = e.target.closest("[data-act]");
  if (!t || t.hasAttribute("data-hold")) return;
  const a = t.dataset.act;
  if (a === "open") return;
  if (a === "menu") return openSheet();
  if (a === "model") return openSheet("model");
  if (a === "jump") return jump(t.dataset.to);
  if (a === "expand") return t.setAttribute("aria-expanded", String(t.classList.toggle("is-open")));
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
  if ((e.key === "Enter" || e.key === " ") && e.target.matches && e.target.matches('[data-act="expand"]')) {
    e.preventDefault();
    e.target.click();
    return;
  }
  if (e.key === "Escape" && !typing && back) location.assign(back);
});

// ---- settings and setup ---------------------------------------------------

const ctx = {
  api, toast,
  profile: () => app.model.profile,
  models: config.models || [],
  model: () => turnModel,
  setModel(id) {
    boardEpoch += 1;
    turnModel = id || "";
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
paintNow();
loadThread();
loadBrief();
if (!app.model.profile.setup_done) runSetup();
setInterval(paint, 60000);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") {
    paint();
    markSeen();
  }
});
window.addEventListener("online", () => {
  if (!streamStarted && app.status !== "session") {
    threadRetryAttempt = 0;
    loadThread();
  }
});
