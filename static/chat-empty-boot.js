// An empty chat's first paint. The theme templates load this right after the
// chat's markup, so before first paint the prompt library's tiles are drawn
// (prompt-tiles.js), the new chat's saved draft is in the box at its size, and
// the measures chat.js publishes from the layout are in place. chat.js then
// takes over and finds nothing to move: composer/library.js keeps the tiles,
// composer/input.js and composer/blocks.js the text, and /chat/sync brings the
// server's copy of the draft, which wins over this browser's.
(function (script) {
  const uid = (script && script.dataset.uid) || "";
  if (script) script.remove();
  const root = document.querySelector("[data-chat]");
  if (!root || new URLSearchParams(location.search).get("t")) return;
  const library = root.querySelector("[data-chat-library]");
  if (library && window.FusePromptTiles) {
    library.innerHTML = window.FusePromptTiles.tilesHtml();
    library.hidden = false;
  }
  const form = root.querySelector("[data-chat-form]");
  const input = form && form.querySelector("[data-chat-input]");
  if (!input) return;

  // composer/drafts.js keeps it: { uid, text, box }.
  const MIRROR = "fuse.chat.newDraft.v1";
  function savedDraft() {
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem(MIRROR) || "null"); } catch (_) {}
    if (!saved || !uid) return null;
    // Another account's, left in this browser: not shown, and dropped.
    if (String(saved.uid) !== uid) {
      try { localStorage.removeItem(MIRROR); } catch (_) {}
      return null;
    }
    return typeof saved.text === "string" && saved.text ? saved : null;
  }

  // As composer/input.js syncEmptyComposer and resizeInput: the box fits its
  // text, and a second line (or a wrapped one) expands the composer.
  function fill(draft) {
    input.value = draft.text;
    if (root.classList.contains("is-empty")) root.classList.add("is-composing");
    // syncComposer: text shows the stash button (on Desktop it sets the box's min-height).
    const stash = form.querySelector("[data-chat-stash]");
    if (stash) stash.hidden = false;
    const style = window.getComputedStyle(input);
    const min = parseFloat(style.minHeight) || 0;
    const max = parseFloat(style.maxHeight) || 192;
    const line = parseFloat(style.lineHeight) || 24;
    const pad = (parseFloat(style.paddingTop) || 0) + (parseFloat(style.paddingBottom) || 0);
    const placeholder = input.placeholder;
    input.placeholder = "";
    input.style.height = "auto";
    root.classList.toggle("is-composer-expanded", draft.text.includes("\n") || input.scrollHeight - pad > line * 1.5);
    let height = Math.min(Math.max(input.scrollHeight, min), Math.max(min, max));
    // Code boxes (composer/blocks.js) stand taller than their text: the
    // composer's height drafts.js measured with them, for this layout at
    // this width (to the pixel: showing them can round it either way).
    const compose = input.closest("[data-chat-compose]");
    const box = draft.box;
    if (box && compose && box.view === root.dataset.view && Math.abs(box.width - compose.clientWidth) <= 1) {
      input.style.height = height + "px";
      height += box.height - compose.getBoundingClientRect().height;
    }
    input.style.height = height + "px";
    input.placeholder = placeholder;
  }

  const draft = savedDraft();
  if (draft) fill(draft);
  // What chat.js publishes from the layout when it starts (composer/input.js
  // fitChatBar, syncDockSpace), measured now so it moves nothing then.
  const bar = root.querySelector("[data-chat-bar]");
  if (bar && window.matchMedia("(max-width: 800px)").matches) {
    root.style.setProperty("--chat-bar-h", Math.ceil(bar.getBoundingClientRect().height) + "px");
  }
  root.style.setProperty("--dock-h", Math.max(0, Math.round(form.getBoundingClientRect().height)) + "px");
  const thread = root.querySelector("[data-chat-thread]");
  if (thread) root.style.setProperty("--chat-scroll-gutter", Math.max(0, Math.round(thread.offsetWidth - thread.clientWidth)) + "px");
})(document.currentScript);
