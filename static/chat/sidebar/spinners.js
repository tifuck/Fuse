// Run spinners and age chips in the history list.
import { S } from '../state.js';

function stampSpinHtml(html, stamp) {
  const tag = String(stamp || "run").replace(/[^A-Za-z0-9_-]/g, "") || "run";
  return html.replace(/id="cas-/g, `id="${tag}-cas-`).replace(/url\(#cas-/g, `url(#${tag}-cas-`);
}

function threadIsRunning(item) {
  return Boolean(item && item.running);
}

function ageStamp(iso) {
  const ts = Date.parse(iso || "");
  if (!Number.isFinite(ts)) return "";
  const secs = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (secs < 60) return "now";
  const mins = Math.floor(secs / 60);
  if (mins < 60) return mins + "m";
  const hours = Math.floor(mins / 60);
  if (hours < 24) return hours + "h";
  const days = Math.floor(hours / 24);
  if (days < 7) return days + "d";
  const weeks = Math.floor(days / 7);
  if (weeks < 5) return weeks + "w";
  const months = Math.floor(days / 30.44);
  if (months < 12) return months + "mo";
  return Math.floor(days / 365.25) + "y";
}

// Each row's tooltip date, by its timestamp: toLocaleString is slow, and
// every list paint asks for every row's.
const ageTitles = new Map();

function ageTitle(iso) {
  let title = ageTitles.get(iso);
  if (title === undefined) {
    if (ageTitles.size >= 5000) ageTitles.clear();
    const when = new Date(iso);
    title = Number.isFinite(when.getTime()) ? when.toLocaleString() : "";
    ageTitles.set(iso, title);
  }
  return title;
}

// What a row's age slot shows (the theme draws it; refreshAgeChips keeps
// [data-age-stamp] text current). Unread rows show a dot, the time in the tooltip.
function ageInfo(item, unread = false) {
  if (!item || !item.updated_at) return null;
  const text = ageStamp(item.updated_at);
  if (!text) return null;
  return { at: String(item.updated_at), text, unread, title: ageTitle(String(item.updated_at)) };
}

export function createSpinners(ctx) {
  const { agents, render, threads, ui } = ctx;
  const history = S.root?.querySelector("[data-history]") || S.root;
  let runSpinNodes = [];
    function pickRandomSpin() {
    const pool = S.ACTIVITY_SPINNERS.filter((s) => !S.recentSpinIds.includes(s.id));
    const source = pool.length ? pool : S.ACTIVITY_SPINNERS;
    return source[Math.floor(Math.random() * source.length)];
  }

    function spinAge(origin) {
    const elapsed = Math.max(0, Date.now() - (origin || Date.now()));
    return `${((elapsed % S.SPINNER_HOLD_MS) / 1000).toFixed(3)}s`;
  }

    function currentRunSpin() {
    if (S.reduceMotion.matches) return { key: "still", html: S.SPINNER_STILL };
    const win = Math.floor(Date.now() / S.SPINNER_HOLD_MS);
    if (S.currentSpin === null || win !== S.spinWindow) {
      S.spinWindow = win;
      S.currentSpin = pickRandomSpin();
      S.recentSpinIds.push(S.currentSpin.id);
      if (S.recentSpinIds.length > S.SPINNER_MEMORY) S.recentSpinIds.shift();
    }
    return { key: S.currentSpin.id, html: S.currentSpin.html };
  }

    function applySpinEl(el, spin, stamp, swap, origin) {
    if (!el || !spin) return;
    const current = el.querySelector(":scope > .cas-face:not(.cas-swap-out)");
    if (el.dataset.spinSet === spin.key && current) return;
    const swapping = swap !== false && Boolean(el.dataset.spinSet) && Boolean(current) && !S.reduceMotion.matches;
    el.dataset.spinSet = spin.key;
    const face = document.createElement("span");
    face.className = "cas-face";
    if (origin) face.style.setProperty("--cas-age", spinAge(origin));
    face.innerHTML = stampSpinHtml(spin.html, stamp);
    if (!swapping) {
      el.replaceChildren(face);
      return;
    }
    face.classList.add("cas-swap-in");
    el.querySelectorAll(":scope > .cas-face").forEach((prev) => {
      prev.classList.remove("cas-swap-in");
      prev.classList.add("cas-swap-out");
      const done = () => prev.remove();
      prev.addEventListener("animationend", done, { once: true });
      window.setTimeout(done, 480);
    });
    el.appendChild(face);
  }

    function fillSpinEl(el, stamp, swap) {

    {
      ui.setConsoleSpin(el);
      return;
    }

  }

    function setSpinVisible(el, on) {
    if (!el || el.hidden === !on) return;
    el.hidden = !on;
    if (!on) {
      el.replaceChildren();
      delete el.dataset.spinSet;
    }
  }

    function noteServerRunning(list) {
    (list || []).forEach((item) => { if (item && item.id) S.serverRunning.set(item.id, Boolean(item.running)); });
  }

    function currentThreadBusy() {
    if (S.streaming || S.agentsRows.some((row) => agents.agentLive(row.status))) return true;
    // A live background command, the main agent's or a subagent's, is work too.
    if (S.jobsThreadId === S.currentId && S.jobsRows.length) return true;
    if (S.agentsLoadedFor === S.currentId) return false;
    return S.serverRunning.get(S.currentId) === true;
  }

    function syncCurrentThreadBusy() {
    const current = threads.threadById(S.currentId);
    const busy = currentThreadBusy();
    if (current && current.running !== busy) {
      current.running = busy;
      render.renderHistory();
    }
  }

    // A row follows its chat's own view only while that chat is open. Left, it
    // takes the server's word again: clearing the view stopped its spinner.
    function releaseRow(id) {
    const row = threads.threadById(id);
    if (row && S.serverRunning.has(id)) row.running = S.serverRunning.get(id);
  }

    function anyRunningOfKind(kind) {
    const match = (item) => threadIsRunning(item) && (kind === "project" ? item.kind === "project" : item.kind !== "project");
    if (S.threads.some(match) || S.archivedThreads.some(match)) return true;
    return Boolean(S.historyQuery.trim()) && (S.searchThreads.some(match) || S.searchArchived.some(match));
  }

    function stopRunSpinClock() {
    if (S.runSpinTimer) {
      window.clearInterval(S.runSpinTimer);
      S.runSpinTimer = 0;
    }
  }

    function startRunSpinClock() {
    if (S.runSpinTimer || S.reduceMotion.matches || document.hidden) return;
    S.runSpinTimer = window.setInterval(() => {
      const nodes = runSpinNodes.filter((el) => el.isConnected && !el.hidden);
      if (!nodes.length) {
        stopRunSpinClock();
        return;
      }
      nodes.forEach((el) => fillSpinEl(el, el.getAttribute("data-run-spin") || "run"));
    }, 250);
  }

    // A hidden page draws nothing: the clock stops, and starts again on return
  // if anything still runs.
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stopRunSpinClock();
    else if (S.runSpinOrigin) startRunSpinClock();
  });

    function syncRunSpinners() {
    const chatBusy = anyRunningOfKind("chat");
    const projectBusy = anyRunningOfKind("project");
    const headingBusy = S.historyTab === "projects" ? projectBusy : chatBusy;
    setSpinVisible(history.querySelector("[data-run-spin='heading']"), headingBusy);
    // The open tab's rows already spin; only the other tab carries a mark.
    setSpinVisible(history.querySelector("[data-run-spin='chats']"), chatBusy && S.historyTab !== "chats");
    setSpinVisible(history.querySelector("[data-run-spin='projects']"), projectBusy && S.historyTab !== "projects");
    history.querySelectorAll("[data-history-tab]").forEach((btn) => {
      const tab = btn.getAttribute("data-history-tab");
      const busy = tab === "projects" ? projectBusy : chatBusy;
      btn.classList.toggle("is-busy", busy);
      // A same-value write still wakes app.js's tablist observer on every list paint.
      if (btn.getAttribute("aria-busy") !== String(busy)) btn.setAttribute("aria-busy", String(busy));
    });
    // Every list paint ends here, so the clock's targets stay current.
    runSpinNodes = [...history.querySelectorAll("[data-run-spin]")];
    runSpinNodes.forEach((el) => {
      if (!el.hidden) fillSpinEl(el, el.getAttribute("data-run-spin") || "run", false);
    });
    const any = chatBusy || projectBusy;
    if (any) {
      if (!S.runSpinOrigin) S.runSpinOrigin = Date.now();
      startRunSpinClock();
    } else {
      S.runSpinOrigin = 0;
      stopRunSpinClock();
    }
  }

    function refreshAgeChips() {
    if (!S.historyList) return;
    S.historyList.querySelectorAll("[data-age-stamp]").forEach((el) => {
      const next = ageStamp(el.getAttribute("data-age-stamp"));
      if (next && el.textContent !== next) el.textContent = next;
    });
  }

    function startAgeClock() {
    if (S.ageTimer) return;
    S.ageTimer = window.setInterval(refreshAgeChips, S.AGE_TICK_MS);
  }

  return {
    applySpinEl,
    currentRunSpin,
    currentThreadBusy,
    noteServerRunning,
    pickRandomSpin,
    releaseRow,
    startAgeClock,
    syncCurrentThreadBusy,
    syncRunSpinners,
    ageInfo,
    threadIsRunning,
  };
}

export { ageInfo, threadIsRunning };
