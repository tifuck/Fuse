// Todo section state machine and rendering triggers.
import { S } from '../state.js';

const TODO_STATUSES = { pending: "Pending", in_progress: "In progress", completed: "Done", cancelled: "Cancelled" };

function normalizeTodos(raw) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  raw.slice(0, 40).forEach((item, index) => {
    if (!item || typeof item !== "object") return;
    const status = TODO_STATUSES[item.status] ? item.status : "pending";
    const content = String(item.content || "").replace(/\s+/g, " ").trim().slice(0, 200);
    if (!content) return;
    out.push({ id: String(item.id || index + 1).slice(0, 64), content, status });
  });
  return out;
}

// —— The todo list ——
// todo_write prints a plain call row; the list itself lives in the section
// above the composer. The model re-sends the whole list on every call, so a
// list is the newest successful call in ONE message:
// the main chat's section reads the thread's own messages, a subagent's reads
// that child's message. Nothing is looked up by tool id across messages (ids
// restart in every run: a parent and a child can both own "ts_0_0"), so one
// agent's list can never show up in, or be updated by, another's.
const todoClosed = (item) => item.status === "completed" || item.status === "cancelled";

const todoSettled = (items) => items.length > 0 && items.every(todoClosed);

const todoLanded = (trace) => Boolean(trace && trace.name === "todo_write" && trace.status !== "error" && !trace.error && Array.isArray(trace.todos));

const todoCompacted = (msg) => Boolean(msg && Array.isArray(msg.segments) && msg.segments.some((part) => part && part.type === "marker" && part.kind === "compaction"));

function latestTodoState(msg) {
  const traces = Array.isArray(msg && msg.tools) ? msg.tools : [];
  for (let i = traces.length - 1; i >= 0; i -= 1) {
    const trace = traces[i];
    if (!todoLanded(trace)) continue;
    const state = { key: `${msg.id || ""}:${trace.id || i}`, items: normalizeTodos(trace.todos) };
    // A compaction prunes the traces the agent already acted on; its
    // list is still the one the model is working from.
    msg._todoLast = state;
    return state;
  }
  return msg && (msg.noActions || todoCompacted(msg)) && msg._todoLast || null;
}

const TODO_LINGER_MS = 1500;

const STORE_TODO_DISMISSED = "fuse.chat.todos.dismissed.v1";

let todoSyncQueued = false;

export function createTodos(ctx) {
  const { agents, follow, traces, ui } = ctx;
    function todoDismissed(key) {
    if (!S.todoDismissedKeys) {
      try { S.todoDismissedKeys = new Set(JSON.parse(localStorage.getItem(STORE_TODO_DISMISSED) || "[]")); } catch { S.todoDismissedKeys = new Set(); }
    }
    return S.todoDismissedKeys.has(key);
  }

    function dismissTodos(key) {
    todoDismissed(key);
    S.todoDismissedKeys.add(key);
    try { localStorage.setItem(STORE_TODO_DISMISSED, JSON.stringify([...S.todoDismissedKeys].slice(-60))); } catch {}
  }

    // An unfinished list stays until it is dismissed. A finished one shows only
  // while something is still running on the message that owns it, then holds
  // for a beat so the last check lands before the section goes.
  function todoShown(sec, candidate, active) {
    const state = candidate && candidate.state;
    if (!state || !state.items.length || todoDismissed(state.key)) {
      sec.shownKey = "";
      sec.lingerUntil = 0;
      return false;
    }
    if (!todoSettled(state.items) || (active && candidate.latest)) {
      sec.shownKey = state.key;
      sec.lingerUntil = 0;
      return true;
    }
    if (sec.shownKey === state.key) {
      const now = Date.now();
      if (!sec.lingerUntil) sec.lingerUntil = now + TODO_LINGER_MS;
      if (now < sec.lingerUntil) {
        clearTimeout(sec.timer);
        sec.timer = setTimeout(scheduleTodoSync, sec.lingerUntil - now + 20);
        return true;
      }
    }
    sec.shownKey = "";
    sec.lingerUntil = 0;
    return false;
  }

    // The list shows five rows from the item in progress (else the next open
  // one); finished items above it stay a scroll away. Rows wrap, so the window
  // is as tall as those five rows actually are.
  function fitTodoList(sec, scroll, smooth) {
    const list = sec.el.querySelector("[data-todo-list]");
    if (!list) return;
    const rows = [...list.children];
    const current = rows.findIndex((row) => row.classList.contains("is-in-progress"));
    const at = current >= 0 ? current : Math.max(0, rows.findIndex((row) => row.classList.contains("is-pending")));
    const start = Math.max(0, Math.min(at, rows.length - 5));
    const shown = rows.slice(start, start + 5);
    list.style.maxHeight = shown.length ? `${shown.reduce((sum, row) => sum + row.offsetHeight, 0)}px` : "";
    if (scroll) list.scrollTo({ top: rows[at] ? rows[at].offsetTop : 0, behavior: smooth && !S.reduceMotion.matches ? "smooth" : "auto" });
  }

    function pulseTodoBar(bar) {
    bar.classList.remove("is-updated");
    void bar.offsetWidth;
    bar.classList.add("is-updated");
  }

    // Open, the drawer page pushes its transcript (the main one, or the
  // subagent's on screen) up by its own height.
  function syncTodoPush(sec, el, expanded) {
    const page = el.querySelector(".chat-todo-page");
    const name = sec === S.todoSections.main ? "--todo-push" : "--agent-todo-push";
    S.root.style.setProperty(name, expanded && page ? `${page.offsetHeight}px` : "0px");
  }

    function paintTodoSection(sec, candidate, active, afterResize) {
    const el = sec.el;
    if (!el) return;
    const state = candidate && candidate.state;
    if (!todoShown(sec, candidate, active)) {
      if (!el.hidden) {
        el.hidden = true;
        el.replaceChildren();
        el.classList.remove("is-open");
        sec.sig = "";
        sec.key = "";
        sec.items = "";
        sec.left = 0;
        syncTodoPush(sec, el, false);
        afterResize();
      }
      return;
    }
    const items = JSON.stringify(state.items);
    const sig = `${state.key}|${active}|${sec.expanded}|${items}`;
    sec.key = state.key;
    if (sig === sec.sig && !el.hidden) return;
    const changed = Boolean(sec.items) && sec.items !== items;
    sec.sig = sig;
    sec.items = items;
    sec.left = state.items.filter((item) => !todoClosed(item)).length;
    const listId = `chat-todo-list-${el === S.todoSections.main.el ? "main" : "agent"}`;
    if (!el.querySelector("[data-todo-bar]")) el.innerHTML = ui.todoTrayHtml(listId);
    const bar = el.querySelector("[data-todo-bar]");
    bar.innerHTML = ui.todoBarHtml(state, { active });
    bar.style.setProperty("--todo-done", `${Math.round((state.items.filter(todoClosed).length / state.items.length) * 100)}%`);
    el.querySelector("[data-todo-list]").innerHTML = ui.todoRowsHtml(state.items);
    el.classList.toggle("is-open", sec.expanded);
    el.hidden = false;
    if (changed) pulseTodoBar(bar);
    fitTodoList(sec, sec.expanded, changed);
    syncTodoPush(sec, el, sec.expanded);
    afterResize();
  }

    // The newest list in the thread, and whether its message is the thread's last
  // reply (an old finished list never reappears under a later turn).
  function newestTodo(end, start, latest, fallback) {
    for (let i = end - 1; i >= start; i -= 1) {
      const msg = S.messages[i];
      if (!msg || msg.role !== "assistant") continue;
      const state = latestTodoState(msg);
      if (state) return { state, latest };
      // The lists before a compaction are older than the one it dropped.
      if (todoCompacted(msg)) return null;
      latest = false;
    }
    return fallback;
  }

  // Text deltas cannot change a settled turn's list. A steer can still
  // update earlier tools in this run; a snapshot replaces the array.
  let prefix;
  function mainTodoCandidate() {
    const id = S.streaming && S.activeRun?.message_id;
    const { messages } = S;
    if (!id) {
      prefix = null;
      return newestTodo(messages.length, 0, true, null);
    }
    if (prefix?.messages !== messages || prefix.length !== messages.length || prefix.id !== id) {
      const first = messages.findIndex(msg => msg?.tools_live || msg?.id === id);
      if (first < 0) return newestTodo(messages.length, 0, true, null);
      prefix = { messages, length: messages.length, id, first, candidate: newestTodo(first, 0, false, null) };
    }
    return newestTodo(messages.length, prefix.first, true, prefix.candidate);
  }

    function mainTodoActive() {
    if (S.streaming || traces.runIsActive(S.activeRun)) return true;
    for (const row of S.agentLifecycle.values()) if (agents.agentLive(row.status)) return true;
    return S.agentsRows.some((row) => agents.agentLive(row.status));
  }

    function syncTodoSections() {
    paintTodoSection(S.todoSections.main, mainTodoCandidate(), mainTodoActive(), () => {
      ui.followLiveDockSlide();
      if (S.stickToBottom) follow.scrollThread();
      follow.syncLatest();
    });
    const child = S.agentViewId && S.agentRun && S.agentMsgState ? latestTodoState(S.agentMsgState) : null;
    paintTodoSection(S.todoSections.agent, child && { state: child, latest: true }, Boolean(S.agentRun && agents.agentLive(S.agentRun.status)), () => {
      if (S.agentStick && S.agentLogEl) agents.restoreAgentScroll(true, 0);
    });
    paintTodoButton();
  }

  const onScreenTodos = () => S.todoSections[S.root.classList.contains("is-agent-view") ? "agent" : "main"];

  // The header button stands for the list of the transcript on screen: it
  // shows while that list does, counts its open items, and opens the drawer.
  function paintTodoButton() {
    const btn = S.todoButton;
    if (!btn) return;
    const sec = onScreenTodos();
    const shown = Boolean(sec.el && !sec.el.hidden);
    // Every live-dock sync ends here: write only what changed.
    const expanded = shown && sec.expanded ? "true" : "false";
    const title = sec.expanded ? "Hide todos" : "Show todos";
    if (btn.hidden !== !shown) btn.hidden = !shown;
    if (btn.getAttribute("aria-expanded") !== expanded) btn.setAttribute("aria-expanded", expanded);
    if (btn.title !== title) btn.title = title;
    FuseChatDOM.setText(btn.querySelector("[data-todo-badge]"), shown && sec.left ? String(sec.left) : "");
  }

  function onTodoButton() {
    const sec = onScreenTodos();
    sec.expanded = !sec.expanded;
    syncTodoSections();
  }

    function scheduleTodoSync() {
    if (todoSyncQueued) return;
    todoSyncQueued = true;
    requestAnimationFrame(() => {
      todoSyncQueued = false;
      syncTodoSections();
    });
  }

    function onTodoClick(event) {
    const kind = Object.keys(S.todoSections).find((name) => S.todoSections[name].el && S.todoSections[name].el.contains(event.target));
    if (!kind) return;
    const sec = S.todoSections[kind];
    if (event.target.closest("[data-todo-dismiss]")) {
      dismissTodos(sec.key);
      sec.sig = "";
      scheduleTodoSync();
    }
  }

  return {
    onTodoButton,
    onTodoClick,
    scheduleTodoSync,
    syncTodoSections,
    latestTodoState,
    normalizeTodos,
    todoClosed,
  };
}

export { latestTodoState, normalizeTodos, todoClosed };
