// The Images window: every picture the model viewed in the open chat in a
// grid, oldest at the top like the chat, and a preview of the one clicked;
// the theme draws it (ui.imagesWindowHtml, ui.imagesTileHtml). The header's
// [data-images-toggle] shows while the chat has any.
import { S } from './state.js';

// How close to the bottom of the grid still counts as following it.
const FOLLOW_PX = 24;

export function createImages(ctx) {
  const { ui } = ctx;
  const toggle = S.root.querySelector("[data-images-toggle]");
  // The open window: its grid, the pictures it holds and the one previewed (-1: none).
  let win = null;
  let toggleSig = "";

  // Each read_file that came back as a picture, in call order; a run_code's
  // nested calls sit in the same list.
  function viewed() {
    const out = [];
    for (const msg of S.messages || []) {
      for (const trace of msg.tools || []) {
        if (trace.name === "read_file" && trace.image && typeof trace.image === "object" && !["error", "running"].includes(trace.status)) out.push(trace);
      }
    }
    return out;
  }

  const keyOf = (trace) => trace.id || trace.path || "";
  const part = (name) => win.el.querySelector("[data-images-" + name + "]");
  const tiles = () => [...win.grid.querySelectorAll("[data-images-item]")];

  // Brings the grid up to the chat's pictures. New ones go at the bottom and
  // the reader stays where they are, unless they were following the bottom.
  function fill(list, arriving) {
    const { grid } = win;
    const keys = list.map(keyOf);
    const follow = grid.scrollHeight - grid.scrollTop - grid.clientHeight < FOLLOW_PX;
    const grows = win.keys.length <= keys.length && win.keys.every((key, index) => key === keys[index]);
    // A rewind or another chat's list: start over.
    if (!grows) grid.replaceChildren();
    const from = grows ? win.keys.length : 0;
    if (from < list.length) {
      const wrap = document.createElement("template");
      wrap.innerHTML = list.slice(from).map((trace, index) => ui.imagesTileHtml(trace, from + index)).join("");
      if (arriving && grows) wrap.content.querySelectorAll("[data-images-item]").forEach((el) => el.classList.add("is-new"));
      grid.append(wrap.content);
    }
    win.keys = keys;
    part("sub").textContent = `${keys.length === 1 ? "1 image" : `${keys.length} images`} viewed in this chat, newest at the bottom.`;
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
    win = { el, grid: null, keys: [], preview: -1 };
    win.grid = part("grid");
    el.addEventListener("click", onClick);
    el.addEventListener("keydown", onKey);
    el.addEventListener("cancel", (event) => { event.preventDefault(); close(); });
    S.root.append(el);
    el.showModal();
    toggle?.setAttribute("aria-expanded", "true");
    fill(viewed(), false);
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

  // Every paint: the toggle follows the chat, and an open window takes in
  // the pictures viewed since.
  function sync() {
    const list = viewed();
    const sig = list.map(keyOf).join("\n");
    if (toggle && sig !== toggleSig) {
      toggleSig = sig;
      const label = list.length === 1 ? "Images: 1 viewed" : `Images: ${list.length} viewed`;
      toggle.hidden = !list.length;
      toggle.title = label;
      toggle.setAttribute("aria-label", label);
    }
    if (win && sig !== win.keys.join("\n")) fill(list, true);
  }

  return { close, open, sync, toggle: () => (win ? close() : open()) };
}
