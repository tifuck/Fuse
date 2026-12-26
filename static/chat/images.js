// The Images window: every picture the agents viewed in the open chat in a
// grid, oldest at the top like the chat, and a preview of the one clicked;
// the theme draws it (ui.imagesWindowHtml, ui.imagesTileHtml,
// ui.imagesTabsHtml). It follows the transcript on screen: a subagent's view
// holds that subagent's pictures, the main view main's and every
// subagent's, with a tab per agent once more than one has any. The header's
// [data-images-toggle] shows while there are any, with their count.
import { S } from './state.js';
import { createMediaCheck, imageGroups, viewedIn } from './images-core.js';

// How close to the bottom of the grid still counts as following it.
const FOLLOW_PX = 24;

export function createImages(ctx) {
  const { ui } = ctx;
  const toggle = S.root.querySelector("[data-images-toggle]");
  const countEl = toggle?.querySelector("[data-images-count]");
  // The open window: its grid, the pictures it holds, the one previewed (-1:
  // none) and the agent tab ("all" or a group's key).
  let win = null;
  let toggleSig = "";

  const agentView = () => S.root.classList.contains("is-agent-view");

  // The open subagent's earlier legs, then its live one.
  function groups() {
    const agent = agentView() ? {
      id: S.agentViewId,
      label: S.agentRun?.description,
      messages: S.agentRun ? [...(Array.isArray(S.agentRun.messages) ? S.agentRun.messages : []), S.agentMsgState] : [],
    } : null;
    return imageGroups({ messages: S.historyMedia?.length ? S.historyMedia.concat(S.messages) : S.messages, rows: S.agentsRows, agent });
  }

  // The tab's pictures; "All" names each one's agent once there are several.
  function entries(all) {
    if (win.tab !== "all" && !all.some((group) => group.key === win.tab)) win.tab = "all";
    const named = all.length > 1 && win.tab === "all";
    return all.filter((group) => win.tab === "all" || group.key === win.tab)
      .flatMap((group) => group.list.map((trace) => ({ trace, group, source: named ? group.label : "" })));
  }

  const count = (n) => (n === 1 ? "1 image" : `${n} images`);
  function subText(all, n) {
    if (agentView()) return `${count(n)} viewed by this subagent, newest at the bottom.`;
    const one = win.tab === "all" ? (all.length === 1 ? all[0] : null) : all.find((group) => group.key === win.tab);
    if (!one) return `${count(n)} viewed in this chat by the main agent and its subagents.`;
    if (one.key === "main") return `${count(n)} viewed ${all.length > 1 ? "by the main agent" : "in this chat"}, newest at the bottom.`;
    return `${count(n)} viewed by “${one.label}”, newest at the bottom.`;
  }

  function paintTabs(all) {
    const tabs = part("tabs");
    if (!tabs) return;
    const show = !agentView() && all.length > 1;
    const html = show ? ui.imagesTabsHtml([
      { key: "all", label: "All", count: all.reduce((sum, group) => sum + group.list.length, 0) },
      ...all.map((group) => ({ key: group.key, label: group.label, count: group.list.length })),
    ], win.tab) : "";
    if (tabs._html !== html) tabs.innerHTML = tabs._html = html;
    tabs.hidden = !show;
  }

  const sigOf = (all) => all.map((group) => `${group.key}\t${group.label}\t${group.list.map((trace) => trace.id || trace.path || "").join(",")}`).join("\n");
  const keyOf = (entry) => `${entry.group.key}:${entry.trace.id || entry.trace.path || ""}`;
  const part = (name) => win.el.querySelector("[data-images-" + name + "]");
  const tiles = () => [...win.grid.querySelectorAll("[data-images-item]")];

  // Brings the grid up to the chat's pictures. New ones go at the bottom and
  // the reader stays where they are, unless they were following the bottom.
  function fill(all, arriving) {
    const { grid } = win;
    paintTabs(all);
    const list = entries(all);
    const keys = list.map(keyOf);
    const follow = grid.scrollHeight - grid.scrollTop - grid.clientHeight < FOLLOW_PX;
    const grows = win.keys.length <= keys.length && win.keys.every((key, index) => key === keys[index]);
    // A rewind or another chat's list: start over.
    if (!grows) grid.replaceChildren();
    const from = grows ? win.keys.length : 0;
    if (from < list.length) {
      const wrap = document.createElement("template");
      wrap.innerHTML = list.slice(from).map((entry, index) => ui.imagesTileHtml(entry.trace, from + index, entry.source)).join("");
      if (arriving && grows) wrap.content.querySelectorAll("[data-images-item]").forEach((el) => el.classList.add("is-new"));
      grid.append(wrap.content);
    }
    win.keys = keys;
    part("sub").textContent = subText(all, keys.length);
    grid.hidden = !keys.length;
    part("empty").hidden = Boolean(keys.length);
    if (arriving && follow && from < list.length) grid.scrollTo({ top: grid.scrollHeight, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    if (win.preview >= keys.length) closePreview();
    else if (win.preview >= 0) showPreview(win.preview);
  }

  function showPreview(index) {
    const items = tiles();
    if (!items[index]) return;
    const opening = win.preview < 0;
    win.preview = index;
    const { src, name, path, meta } = items[index].dataset;
    const img = part("img");
    img.hidden = !src;
    if (src && img.getAttribute("src") !== src) img.src = src;
    img.alt = name;
    part("gone").hidden = Boolean(src);
    part("name").textContent = name;
    part("path").textContent = path && path !== name ? path : "";
    part("meta").textContent = meta;
    part("pos").textContent = `${index + 1} of ${items.length}`;
    win.el.querySelectorAll("[data-images-step]").forEach((el) => {
      const next = index + Number(el.dataset.imagesStep);
      el.disabled = next < 0 || next >= items.length;
    });
    const preview = part("preview");
    preview.hidden = false;
    if (opening) preview.focus({ preventScroll: true });
  }

  // Back to the grid, where it was, with the last picture previewed in view.
  function closePreview() {
    const tile = tiles()[win.preview];
    win.preview = -1;
    part("preview").hidden = true;
    if (tile) {
      tile.scrollIntoView({ block: "nearest" });
      tile.focus({ preventScroll: true });
    }
  }

  function onClick(event) {
    if (event.target === win.el) { close(); return; }
    const hit = (name) => event.target.closest("[data-images-" + name + "]");
    if (hit("close")) close();
    else if (hit("back")) closePreview();
    else if (hit("step")) showPreview(win.preview + Number(hit("step").dataset.imagesStep));
    else if (hit("item")) showPreview(Number(hit("item").dataset.imagesItem));
    else if (hit("tab") && hit("tab").dataset.imagesTab !== win.tab) {
      win.tab = hit("tab").dataset.imagesTab;
      fill(groups(), false);
      win.grid.scrollTop = win.grid.scrollHeight;
    }
  }

  function onKey(event) {
    // Esc leaves the preview first, then the window, never the chat's layers behind it.
    if (event.key === "Escape") {
      event.preventDefault();
      if (win.preview >= 0) closePreview();
      else close();
      return;
    }
    if (win.preview < 0 || event.altKey || event.ctrlKey || event.metaKey) return;
    const last = win.keys.length - 1;
    const move = { ArrowLeft: win.preview - 1, ArrowRight: win.preview + 1, Home: 0, End: last }[event.key];
    if (move === undefined) return;
    event.preventDefault();
    showPreview(Math.max(0, Math.min(last, move)));
  }

  function open() {
    close();
    const wrap = document.createElement("template");
    wrap.innerHTML = ui.imagesWindowHtml();
    const el = wrap.content.firstElementChild;
    win = { el, grid: null, keys: [], preview: -1, tab: "all" };
    win.grid = part("grid");
    el.addEventListener("click", onClick);
    el.addEventListener("keydown", onKey);
    el.addEventListener("cancel", (event) => { event.preventDefault(); close(); });
    S.root.append(el);
    el.showModal();
    toggle?.setAttribute("aria-expanded", "true");
    const all = groups();
    win.sig = sigOf(all);
    fill(all, false);
    // Opens at the newest, like the chat. Tiles keep their size before their
    // pictures load, so the bottom is already where it stays.
    win.grid.scrollTop = win.grid.scrollHeight;
    (tiles().pop() || part("close")).focus({ preventScroll: true });
  }

  function close() {
    if (!win) return;
    const { el } = win;
    win = null;
    el.close();
    el.remove();
    toggle?.setAttribute("aria-expanded", "false");
    if (toggle && !toggle.hidden) toggle.focus({ preventScroll: true });
  }

  // Every paint, and whenever the transcript on screen or the subagent rows
  // change: the toggle follows them, and an open window takes in the
  // pictures viewed since.
  const unchanged = createMediaCheck((live) => JSON.stringify(viewedIn(live).map((trace) => trace.id || trace.path || "")));

  function sync(streamed = false) {
    // A main reply's text never changes the open subagent's grid. The
    // agent view and row refreshes call sync themselves, without streamed.
    if (streamed && agentView()) return;
    if (!agentView() && unchanged(S.messages, S.activeRun?.message_id, streamed)) return;
    const all = groups();
    const total = all.reduce((sum, group) => sum + group.list.length, 0);
    const sig = sigOf(all);
    if (toggle && sig !== toggleSig) {
      toggleSig = sig;
      const label = total === 1 ? "Images: 1 viewed" : `Images: ${total} viewed`;
      toggle.hidden = !total;
      toggle.title = label;
      toggle.setAttribute("aria-label", label);
      FuseChatDOM.setText(countEl, total ? String(total) : "");
    }
    if (win && sig !== win.sig) {
      win.sig = sig;
      fill(all, true);
    }
  }

  return { close, open, sync, toggle: () => (win ? close() : open()) };
}
