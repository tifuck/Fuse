// The Images window: every picture the model viewed in the open chat, oldest
// first, in one modal; the theme draws it (ui.imagesWindowHtml). The header's
// [data-images-toggle] shows while the chat has any.
import { S } from './state.js';

export function createImages(ctx) {
  const { ui } = ctx;
  const toggle = S.root.querySelector("[data-images-toggle]");
  // The open window and the picture on its stage.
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

  const sigOf = (list) => list.map((trace) => trace.id || trace.path || "").join("\n");
  const part = (name) => win.el.querySelector("[data-images-" + name + "]");
  const thumbs = () => [...win.el.querySelectorAll("[data-images-item]")];

  function select(index) {
    const items = thumbs();
    if (!items.length) return;
    win.index = Math.max(0, Math.min(items.length - 1, index));
    const item = items[win.index];
    items.forEach((el) => {
      const on = el === item;
      el.classList.toggle("is-on", on);
      if (on) el.setAttribute("aria-current", "true");
      else el.removeAttribute("aria-current");
    });
    const { src, name, path, meta } = item.dataset;
    const img = part("img");
    img.hidden = !src;
    if (src && img.getAttribute("src") !== src) img.src = src;
    img.alt = name;
    part("gone").hidden = Boolean(src);
    part("name").textContent = name;
    part("path").textContent = path && path !== name ? path : "";
    part("meta").textContent = meta;
    part("pos").textContent = `${win.index + 1} of ${items.length}`;
    win.el.querySelectorAll("[data-images-step]").forEach((el) => {
      el.disabled = win.index + Number(el.dataset.imagesStep) < 0 || win.index + Number(el.dataset.imagesStep) >= items.length;
    });
    item.scrollIntoView({ block: "nearest", inline: "nearest" });
  }

  function onClick(event) {
    if (event.target === win.el) { close(); return; }
    const hit = (name) => event.target.closest("[data-images-" + name + "]");
    if (hit("close")) close();
    else if (hit("step")) select(win.index + Number(hit("step").dataset.imagesStep));
    else if (hit("item")) select(Number(hit("item").dataset.imagesItem));
  }

  function onKey(event) {
    // Esc closes this window only, not the chat's layers behind it.
    if (event.key === "Escape") { event.preventDefault(); close(); return; }
    const move = { ArrowLeft: win.index - 1, ArrowRight: win.index + 1, Home: 0, End: Infinity }[event.key];
    if (move === undefined || event.altKey || event.ctrlKey || event.metaKey) return;
    event.preventDefault();
    select(move);
    win.el.querySelector("[data-images-item].is-on")?.focus({ preventScroll: true });
  }

  function draw(list) {
    const wrap = document.createElement("template");
    wrap.innerHTML = ui.imagesWindowHtml(list);
    return wrap.content.firstElementChild;
  }

  function open() {
    close();
    const list = viewed();
    const el = draw(list);
    win = { el, sig: sigOf(list), index: list.length - 1 };
    el.addEventListener("click", onClick);
    el.addEventListener("keydown", onKey);
    el.addEventListener("cancel", (event) => { event.preventDefault(); close(); });
    S.root.append(el);
    el.showModal();
    toggle?.setAttribute("aria-expanded", "true");
    select(win.index);
    (el.querySelector("[data-images-item].is-on") || part("close")).focus({ preventScroll: true });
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
  // pictures viewed since, moving on to the newest if it was showing the last.
  function sync() {
    const list = viewed();
    const sig = sigOf(list);
    if (toggle && sig !== toggleSig) {
      toggleSig = sig;
      const label = list.length === 1 ? "Images: 1 viewed" : `Images: ${list.length} viewed`;
      toggle.hidden = !list.length;
      toggle.title = label;
      toggle.setAttribute("aria-label", label);
    }
    if (!win || sig === win.sig) return;
    const atEnd = win.index >= thumbs().length - 1;
    const next = draw(list);
    win.sig = sig;
    win.el.replaceChildren(...next.childNodes);
    select(atEnd ? list.length - 1 : win.index);
  }

  return { close, open, sync, toggle: () => (win ? close() : open()) };
}
