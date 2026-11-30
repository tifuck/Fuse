// The assistant page (docs/assistant.md › Page): the overview (the brief,
// the at-a-glance counts and the panels of waiting and moving work), the
// assistant thread beside it on wide screens (a phone folds the overview into
// it), and the live socket that keeps them current. Setup and the settings
// sheet load on demand (setup.js, sheet.js).
import { render as avatarSvg } from "../avatar/render.js";
import * as S from "./state.js";
import { api, commandId, setCsrf } from "./net.js";
import { createStream } from "./stream.js";
import { esc, renderMarkdown } from "./md.js";
import { ICONS, waitingCard, workRow } from "./cards.js";
import { createThread } from "./thread.js";
import { createComposer } from "./composer.js";
import { buzz, createToast, fitViewport, holdable, morph, pullable, reducedMotion } from "./controls.js";
import { FROM_KEY, backTarget, isAssistantKey } from "../../chat/assistant-core.js";

const SNOOZE = "fuse.assistant.snoozed.v1";
const SETTLED = "fuse.assistant.settled.v1";
const VIEW = "fuse.assistant.view.v1";
const LATER_MS = 2 * 3600 * 1000;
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
  mode: sessionStorage.getItem(VIEW) === "thread" ? "thread" : "brief",
  snoozed: prune(store.get(SNOOZE, {})),
  settled: store.get(SETTLED, {}),
  flash: null,
  briefMarks: [],
  pending: [],
  status: "connecting",
  removed: new Map(),
  items: new Map(),
  said: new Set(),
};

function prune(map) {
  const now = Date.now();
  return Object.fromEntries(Object.entries(map || {}).filter(([, until]) => until > now));
}

// ---- shell ----------------------------------------------------------------

const mount = document.querySelector("[data-assistant]");
mount.innerHTML = '<div class="as" data-mode="brief">' +
  '<header class="as-top">' +
  '<a class="as-crumb" href="' + esc(backHref) + '">Chats</a>' +
  '<span class="as-who"><span class="as-av is-sm" data-av="top"></span>' +
  '<span class="as-who-t"><b data-name></b><span class="as-tags" data-tags></span></span></span>' +
  '<span class="as-spacer"></span>' +
  '<button type="button" class="as-ib as-set" data-act="menu" aria-label="Settings" aria-haspopup="dialog">' + ICONS.settings + "<span>Settings</span></button>" +
  '<a class="as-back" href="' + esc(backHref) + '" title="' + (fromChat ? "Back to the chat" : "Chats") + ' (Ctrl+J)">' + ICONS.chats +
  '<span class="as-back-l">' + (fromChat ? "Back to chat" : "Chats") + '</span><span class="as-back-s">' + (fromChat ? "Chat" : "Chats") + "</span></a>" +
  "</header>" +
  '<nav class="as-tabbar" aria-label="Show">' +
  '<button type="button" data-act="brief" data-tab="brief"><span>Overview</span><span class="as-count" data-tabcount></span></button>' +
  '<button type="button" data-act="thread" data-tab="thread"><span>Conversation</span></button></nav>' +
  '<div class="as-board" data-board role="region" aria-label="Overview"><div class="as-board-in">' +
  '<section class="as-brief" data-brief aria-label="Brief">' +
  '<div class="as-hero"><button type="button" class="as-av is-lg" data-av="hero" data-act="menu" aria-haspopup="dialog"></button>' +
  '<div class="as-hero-t"><h1 class="as-greet" data-greet></h1><p class="as-since" data-since></p></div></div>' +
  '<div class="as-btext as-md" data-btext aria-live="polite"></div></section>' +
  '<nav class="as-stats" data-stats aria-label="At a glance"></nav>' +
  '<div class="as-panels" data-panels></div>' +
  "</div></div>" +
  '<section class="as-talk" aria-label="Conversation">' +
  '<header class="as-talk-head"><h2>Conversation</h2><button type="button" class="as-model" data-act="model" data-model aria-haspopup="dialog"></button></header>' +
  '<div class="as-pull" data-pull aria-hidden="true"><span>' + ICONS.back + "<b>Pull for the overview</b></span></div>" +
  '<div class="as-scroll" data-scroll><div class="as-col"><p class="as-talk-empty" data-talk-empty></p>' +
  '<section class="as-thread" data-thread role="log" aria-label="Messages"></section></div></div>' +
  "</section>" +
  '<div class="as-dock"><div class="as-toast" data-toast role="status" aria-live="polite"></div><div class="as-col">' +
  '<div class="as-sugg" data-sugg></div>' +
  '<form class="as-comp" data-form data-reload-safe autocomplete="off">' +
  '<label class="as-field"><span class="visually-hidden">Message</span><textarea data-input rows="1" enterkeyhint="send"></textarea></label>' +
  '<button type="submit" class="as-go" data-go></button></form>' +
  '<div class="as-status" data-status></div>' +
  "</div></div>" +
  "</div>";

const root = mount.firstElementChild;
const $ = (sel) => root.querySelector(sel);
const el = {
  board: $("[data-board]"), scroll: $("[data-scroll]"), pull: $("[data-pull]"), name: $("[data-name]"), tags: $("[data-tags]"),
  greet: $("[data-greet]"), since: $("[data-since]"), btext: $("[data-btext]"), stats: $("[data-stats]"), panels: $("[data-panels]"),
  tabs: [...root.querySelectorAll("[data-tab]")], tabCount: $("[data-tabcount]"), thread: $("[data-thread]"), talkEmpty: $("[data-talk-empty]"), model: $("[data-model]"),
  sugg: $("[data-sugg]"), form: $("[data-form]"), input: $("[data-input]"), go: $("[data-go]"),
  heroAv: $('[data-av="hero"]'), topAv: $('[data-av="top"]'), field: $(".as-field"), status: $("[data-status]"),
};
const toast = createToast($("[data-toast]"));
const wide = matchMedia("(min-width: 960px)");

const thread = createThread(el.thread, {
  register: (key, value) => app.items.set(key, value),
  chatTitle: (id) => {
    const all = [...app.model.board.needs, ...app.model.board.moving];
    const hit = id && all.find((i) => i.public_id === id);
    return hit ? S.itemTitle(hit) : "";
  },
});

const placeholder = () => {
  const name = app.model.profile.name;
  if (S.pendingQuestion(messages())) return "Reply to " + name + "\u2026";
  return app.mode === "thread" ? "Message " + name : "Ask " + name + " anything\u2026";
};

const composer = createComposer({
  form: el.form, input: el.input, go: el.go, sugg: el.sugg, config, toast, placeholder,
  onSend: (text) => send(text),
  onStop: () => stopReply(),
  isRunning: () => running(),
});

// ---- derived --------------------------------------------------------------

function modelName(id) {
  for (const group of config.models || []) {
    const hit = (group.models || []).find((m) => m.id === id);
    if (hit) return hit.name;
  }
  return id;
}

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
  const now = Date.now();
  const needs = [...S.threadNeeds(messages(), app.settled), ...S.visibleNeeds(app.model.board.needs, app.snoozed, now)]
    .filter((i) => !hidden(S.itemKey(i)));
  const moving = (app.model.board.moving || []).filter((i) => !hidden(S.itemKey(i)));
  return { needs, moving };
}

function avatarState(needs, moving) {
  return S.avatarState({
    flash: app.flash, thinking: running(), waiting: needs.filter((i) => i.kind !== "unread" && i.kind !== "notice").length,
    moving: moving.length, quiet: app.model.profile.settings && app.model.profile.settings.quiet, now: new Date(),
  });
}

function briefMarkdown(needs, moving) {
  const b = app.brief;
  if (b.text) return b.text;
  return S.briefFallback(needs.filter((i) => i.kind !== "question" && i.kind !== "proposal").concat(needs.filter((i) => i.kind === "question" || i.kind === "proposal")), moving);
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
  if (c.running) out += '<span class="as-tag"><i class="as-dot is-run"></i>' + c.running + " running</span>";
  if (c.ready && !c.waiting) out += '<span class="as-tag"><i class="as-dot is-ok"></i>' + c.ready + " ready</span>";
  if (app.status === "offline" || app.status === "reconnecting") out += '<span class="as-tag is-off">' + (app.status === "offline" ? "Offline" : "Reconnecting") + "</span>";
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
  root.dataset.mode = app.mode;
  root.classList.toggle("is-running", running());
  el.name.textContent = app.model.profile.name;
  el.heroAv.setAttribute("aria-label", "Settings for " + app.model.profile.name);
  setHtml(el.tags, tagsHtml(needs, moving));
  // Tail draws the same counts in a status bar under the prompt (its
  // assistant-page.css); the other views hide it.
  setHtml(el.status, '<span class="as-st-name">' + esc(app.model.profile.name) + "</span>" + tagsHtml(needs, moving));
  setHtml(el.model, "<span>" + esc(turnModel ? modelName(turnModel) : "Pick a model") + "</span>" + ICONS.down);
  el.model.setAttribute("aria-label", "Model: " + (turnModel ? modelName(turnModel) : "none chosen"));
  el.talkEmpty.textContent = "Ask " + app.model.profile.name + " what happened, what needs you, or to start something in a chat.";

  el.greet.textContent = S.greeting(now);
  const b = app.brief;
  el.since.textContent = app.status === "offline" ? "Offline. This is what I knew last." : b.text && b.pending ? "Updating\u2026" : b.text && b.generated_at ? "Written " + S.relTime(b.generated_at, now) : briefWaiting() ? "Catching up\u2026" : "Live from your chats";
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
  for (const tab of el.tabs) tab.setAttribute("aria-pressed", String(tab.dataset.tab === app.mode));
  el.tabCount.textContent = String(S.tagCounts(needs, moving).waiting || "");

  paintAvatars(avatarState(needs, moving));
  thread.paint(app);
  composer.chips(S.suggestions(needs, moving).filter((s) => !app.said.has(s)).slice(0, app.mode === "thread" || wide.matches ? 3 : 4));
  composer.setPlaceholder();
  composer.sync();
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
function loadThread() {
  if (threadLoad) {
    threadAgain = true;
    return threadLoad;
  }
  threadLoad = api("/chat/threads/" + encodeURIComponent(app.model.threadId))
    .then(acceptThread)
    .catch((error) => console.warn("assistant thread", error))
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
  app.model = { ...app.model, thread: t };
  if (!streamStarted) {
    streamStarted = true;
    stream.start(t.event_cursor);
  } else if (t.run && ["queued", "running"].includes(t.run.status) && Number(t.event_cursor) < stream.cursor) {
    // The live reply is durable only to its stamped cursor: replay from there.
    stream.start(t.event_cursor);
  }
  paint();
}

let boardTimer = 0;
function scheduleBoard(ms = 1200) {
  clearTimeout(boardTimer);
  boardTimer = setTimeout(async () => {
    try {
      const data = await api("/assistant/state");
      const f = S.boardFlash(app.model.board, data.board);
      app.model = { ...app.model, board: data.board, profile: data.profile };
      if (typeof data.model === "string") turnModel = data.model;
      if (f) flash(f);
      paint();
    } catch (_) {}
  }, ms);
}

async function loadBrief() {
  try {
    const data = await api("/assistant/brief");
    app.brief = { ...data, loaded: true, since: Date.now() };
    if (data.pending && !data.text) setTimeout(paint, BRIEF_WAIT_MS + 50);
  } catch (_) {
    // stub: until the brain serves GET /assistant/brief, the board writes it.
    app.brief = { text: null, pending: false, loaded: true, since: Date.now() };
  }
  paint();
  markSeen();
}

let seenFor = null;
function markSeen() {
  const fp = app.brief.fingerprint;
  if (!fp || seenFor === fp || (app.mode !== "brief" && !wide.matches) || document.visibilityState !== "visible") return;
  seenFor = fp;
  setTimeout(() => api("/assistant/seen", { method: "POST", body: { fingerprint: fp } }).catch(() => {}), 1500);
}

async function handleEvents(events) {
  for (const event of events) {
    const out = S.reduce(app.model, event);
    app.model = out.model;
    for (const fx of out.effects) {
      if (fx === "thread") loadThread();
      else if (fx === "brief") {
        const p = event.payload || {};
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

// ---- brief and thread -----------------------------------------------------

// A phone folds the overview into the thread and back; a wide screen shows
// both side by side, so nothing moves there.
function fold(before, apply) {
  if (wide.matches) {
    apply();
    return Promise.resolve();
  }
  return morph(root, before, apply);
}

const waitPanel = () => el.panels.querySelector('[data-panel="wait"] .as-pb');

// Sending from the overview keeps the brief it answered as a bubble where
// the talk picks up; a plain switch of tabs adds nothing.
function enterThread({ mark = true } = {}) {
  const { needs, moving } = lists();
  const msgs = messages();
  if (mark) app.briefMarks.push({ after: msgs.length ? msgs[msgs.length - 1].id : null, at: new Date(), html: renderMarkdown(briefMarkdown(needs, moving)) });
  app.mode = "thread";
  sessionStorage.setItem(VIEW, "thread");
}

function toThread() {
  if (app.mode === "thread") return Promise.resolve();
  return fold([[el.heroAv, "as-avatar"], [waitPanel(), "as-wait"]], () => {
    enterThread({ mark: false });
    paintNow();
    el.scroll.scrollTop = el.scroll.scrollHeight;
    return [[el.topAv, "as-avatar"], [el.tabs[0], "as-wait"]];
  });
}

function toBrief() {
  if (app.mode === "brief") return;
  buzz(6);
  fold([[el.topAv, "as-avatar"], [el.tabs[0], "as-wait"]], () => {
    app.mode = "brief";
    sessionStorage.setItem(VIEW, "brief");
    paintNow();
    el.board.scrollTop = 0;
    return [[el.heroAv, "as-avatar"], [waitPanel(), "as-wait"]];
  });
  markSeen();
}

async function send(text) {
  if (!turnModel) {
    toast("Pick a model for " + app.model.profile.name + " in Settings");
    openSheet("model");
    return;
  }
  app.said.add(text);
  const entry = { cid: commandId(), text };
  const folding = app.mode === "brief";
  const before = folding ? [[el.heroAv, "as-avatar"], [el.btext, "as-brief"], [waitPanel(), "as-wait"], [el.field, "as-me"]] : [[el.field, "as-me"]];
  buzz(8);
  await fold(before, () => {
    if (folding) enterThread();
    app.pending.push(entry);
    composer.clear();
    paintNow();
    el.scroll.scrollTop = el.scroll.scrollHeight;
    const after = [[thread.lastMe(), "as-me"]];
    if (folding) after.push([el.topAv, "as-avatar"], [thread.lastBrief(), "as-brief"], [el.tabs[0], "as-wait"]);
    return after;
  });
  deliver(entry);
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
    app.pending = app.pending.filter((p) => p !== entry);
    acceptThread(res.thread);
  } catch (error) {
    if (error.status === 409 && !entry.retried) {
      entry.retried = true;
      await loadThread();
      return deliver(entry);
    }
    entry.failed = error.status === 0 ? "Not sent: you are offline." : "Not sent: " + (error.message || "error");
    paint();
  }
}

async function stopReply() {
  const run = app.model.thread && app.model.thread.run;
  if (!run) return;
  buzz(10);
  try {
    await api("/chat/runs/" + encodeURIComponent(run.id) + "/cancel?scope=self", { method: "POST" });
  } catch (error) {
    toast(error.message);
  }
}

// ---- actions --------------------------------------------------------------

function rowsFor(key) {
  return [...root.querySelectorAll('.as-row[data-key="' + CSS.escape(key) + '"]')];
}

function collapse(key) {
  const rows = rowsFor(key);
  for (const row of rows) {
    row.style.height = row.offsetHeight + "px";
    void row.offsetHeight;
    row.classList.add("is-gone");
  }
  setTimeout(() => {
    app.removed.set(key, Date.now());
    paint();
  }, rows.length ? 300 : 0);
}

async function act(action, key, btn) {
  const entry = key && app.items.get(key);
  if (action === "later" && entry) {
    app.snoozed[key] = Date.now() + LATER_MS;
    store.set(SNOOZE, app.snoozed);
    buzz(8);
    collapse(key);
    toast("Back in 2 hours", { label: "Undo", run: () => {
      delete app.snoozed[key];
      app.removed.delete(key);
      store.set(SNOOZE, app.snoozed);
      paint();
    } });
    return;
  }
  if (action === "answer") return send(btn.dataset.say);
  if (action === "reply") return composer.focus();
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
  if (a === "brief") return toBrief();
  if (a === "thread") return toThread();
  if (a === "menu") return openSheet();
  if (a === "model") return openSheet("model");
  if (a === "jump") return jump(t.dataset.to);
  if (a === "expand") return t.setAttribute("aria-expanded", String(t.classList.toggle("is-open")));
  if (a === "earlier") return thread.earlier(app);
  if (a === "retry") {
    const entry = app.pending.find((p) => p.cid === t.dataset.cid);
    return entry && deliver(entry);
  }
  act(a, t.dataset.key, t);
});

pullable(el.scroll, el.pull, { enabled: () => app.mode === "thread" && !wide.matches, onPull: toBrief });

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
  if (e.key === "/" && !typing) {
    e.preventDefault();
    composer.focus();
  } else if (e.key === "Escape" && !el.input.value.trim()) {
    if (app.mode === "thread" && !wide.matches) toBrief();
    else if (back) location.assign(back);
  }
});

// ---- settings and setup ---------------------------------------------------

const ctx = {
  api, toast,
  profile: () => app.model.profile,
  models: config.models || [],
  model: () => turnModel,
  setModel(id) {
    turnModel = id || "";
  },
  setProfile(profile) {
    if (!profile) return;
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
el.scroll.scrollTop = el.scroll.scrollHeight;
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
wide.addEventListener("change", paint);
