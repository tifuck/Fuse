// The assistant's entry points on /chat: a pinned row above the sidebar's
// lists and an avatar in the header, just before its ⋯. The runtime places
// them by the views' hooks ([data-history-top], [data-head-more-wrap]); the theme draws
// them (assistantRowHtml, assistantHeadHtml) and keeps data-assistant-entry.
// GET /assistant/entry fills them without opening an assistant chat. The
// socket's assistant.board invalidates the badges; assistant.updated sets
// the profile (sync/stream.js). Ctrl/Cmd+J opens the
// assistant. A failed turn's error and a chat's closing question carry a
// Dismiss ([data-attn-dismiss]) shown while the board lists that item for
// the open chat; it clears the item for good, on every device.
import { ASSISTANT_PATH, FROM_KEY, entryView, isAssistantKey } from './assistant-core.js';

export function createAssistantEntry({ net, ui, state }) {
  let profile = null;
  let board = null;
  let draw = null, setPose = null;
  let lastIdentity;
  let dirty = true;
  let loading = false;
  const SLOTS = [
    { kind: "row", anchor: "[data-history-top]", where: "beforebegin", html: ui.assistantRowHtml },
    { kind: "head", anchor: "[data-head-more-wrap]", where: "beforebegin", html: ui.assistantHeadHtml },
  ];
  const drawn = {};

  function paint() {
    if (!profile || !board || !draw) return;
    const view = entryView(profile, board);
    const identity = JSON.stringify([profile.avatar, view.name]);
    const sig = JSON.stringify([identity, view]);
    for (const slot of SLOTS) {
      const old = document.querySelector(`[data-assistant-entry="${slot.kind}"]`);
      if (!slot.html || (old && drawn[slot.kind] === sig)) continue;
      const anchor = old || document.querySelector(slot.anchor);
      if (!anchor) continue;
      // Reparenting even the same SVG restarts its CSS animations. On a
      // board update, patch only the theme's labels and count around it.
      const sprite = old && lastIdentity === identity && old.querySelector('.av');
      const avatar = sprite ? '' : draw(profile.avatar, view.state, { uid: 'chat-assistant-' + slot.kind, live: true });
      const html = slot.html({ ...view, href: ASSISTANT_PATH, avatar });
      if (sprite) {
        const template = document.createElement('template');
        template.innerHTML = html;
        const next = template.content.firstElementChild;
        for (const attr of next.attributes) old.setAttribute(attr.name, attr.value);
        const status = old.querySelector('[data-assistant-status]');
        if (status) status.textContent = view.status;
        old.querySelector('[data-assistant-badge]')?.remove();
        const badge = next.querySelector('[data-assistant-badge]');
        if (badge) sprite.after(badge);
        setPose(sprite, view.state);
      } else if (old) old.outerHTML = html;
      else anchor.insertAdjacentHTML(slot.where, html);
      drawn[slot.kind] = sig;
    }
    lastIdentity = identity;
  }

  function openItem(kind) {
    const id = state?.currentId;
    return (id && (board?.needs || []).find((i) => i.kind === kind && i.public_id === String(id))) || null;
  }

  function syncDismiss() {
    document.querySelectorAll("[data-attn-dismiss]").forEach((btn) => {
      const hide = !openItem(btn.dataset.attnDismiss);
      if (btn.hidden !== hide) btn.hidden = hide;
    });
  }

  const sameNeed = (a, b) => a.kind === b.kind && a.public_id === b.public_id && a.ack === b.ack;

  async function dismiss(btn) {
    const item = openItem(btn.dataset.attnDismiss);
    if (!item) return;
    btn.hidden = true;
    try {
      await net.api("/assistant/acks", { method: "POST", body: JSON.stringify({ ack: item.ack }) });
      if (board && Array.isArray(board.needs)) {
        board = { ...board, needs: board.needs.filter((i) => !sameNeed(i, item)) };
      }
      paint();
      syncDismiss();
    } catch (_) {
      syncDismiss();
    }
  }

  function leave() {
    try { sessionStorage.setItem(FROM_KEY, location.pathname + location.search); } catch (_) {}
  }

  function setProfile(value) {
    profile = value;
    document.dispatchEvent(new CustomEvent("fuse:assistant-profile", { detail: profile }));
  }

  // Replay bursts and hidden tabs need only the latest counts. An event
  // during a read schedules one more read rather than losing the change.
  async function refresh() {
    if (!dirty || loading || document.hidden) return;
    loading = true;
    dirty = false;
    try {
      const data = await net.api("/assistant/entry");
      if (!profile) setProfile(data.profile);
      if (!dirty) board = data.board;
      paint();
      syncDismiss();
    } catch (_) {
      dirty = true;
      return;
    } finally {
      loading = false;
    }
    if (dirty) refresh();
  }

  function receive(type, payload) {
    if (type === "assistant.board") {
      dirty = true;
      refresh();
    } else if (type === "assistant.updated" && payload.profile) {
      setProfile(payload.profile);
      paint();
    }
  }

  async function start() {
    // The cross-document view transition (static/assistant/page-transition.css)
    // is only for the way to the assistant; any other navigation goes plainly.
    window.addEventListener("pageswap", (event) => {
      const to = event.activation?.entry?.url;
      if (event.viewTransition && !(to && new URL(to).pathname === ASSISTANT_PATH)) event.viewTransition.skipTransition();
    });
    document.addEventListener("click", (event) => {
      if (event.target.closest?.("[data-assistant-entry]")) leave();
      const btn = event.target.closest?.("[data-attn-dismiss]");
      if (btn) {
        event.preventDefault();
        dismiss(btn);
      }
    });
    // The views redraw a reply's error and question as they please: show
    // each new Dismiss as the board says.
    let queued = 0;
    new MutationObserver(() => {
      if (!queued) queued = requestAnimationFrame(() => { queued = 0; syncDismiss(); });
    }).observe(document.body, { childList: true, subtree: true });
    document.addEventListener("keydown", (event) => {
      if (event.defaultPrevented || event.repeat || !isAssistantKey(event)) return;
      event.preventDefault();
      leave();
      location.assign(ASSISTANT_PATH);
    });
    document.addEventListener("visibilitychange", refresh);
    try {
      const [avatar, pose] = await Promise.all([import('../assistant/avatar/render.js'), import('../assistant/avatar/pose.js'), refresh()]);
      draw = avatar.render;
      setPose = pose.setPose;
      paint();
      // Quiet hours start and end on the clock.
      setInterval(paint, 60000);
    } catch (_) {}
  }

  return { receive, start };
}
