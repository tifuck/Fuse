// The per-user event socket (app/chat_events.py), for this page alone: one
// socket that replays from a cursor, answers pings, reconnects with backoff
// and reports presence, so Web Push stays quiet while the page is in front.
// It names the assistant thread, whose run patches then arrive whole.

const HEARTBEAT_MS = 40000;

export function createStream({ thread, onEvents, onResync, onStatus }) {
  let ws = null;
  let cursor = 0;
  let attempt = 0;
  let timer = 0;
  let beat = 0;
  let stopped = true;
  let sentActive = null;

  const active = () => document.visibilityState === "visible" && document.hasFocus();

  function presence() {
    const now = active();
    if (!ws || ws.readyState !== WebSocket.OPEN || now === sentActive) return;
    try {
      ws.send(JSON.stringify({ type: "view", active: now }));
      sentActive = now;
    } catch (_) {}
  }

  function status(s) {
    onStatus && onStatus(s);
  }

  function heartbeat() {
    clearTimeout(beat);
    beat = setTimeout(() => ws && ws.close(), HEARTBEAT_MS);
  }

  function retry() {
    if (stopped) return;
    status(navigator.onLine ? "reconnecting" : "offline");
    clearTimeout(timer);
    timer = setTimeout(open, Math.min(30000, 700 * 2 ** Math.min(attempt++, 6)) * (0.75 + Math.random() * 0.5));
  }

  let chain = Promise.resolve();

  function open() {
    clearTimeout(timer);
    if (ws) {
      ws.onclose = null;
      ws.close();
    }
    const url = new URL("/chat/events", location.href);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    url.searchParams.set("cursor", String(cursor));
    url.searchParams.set("thread", thread);
    const sock = ws = new WebSocket(url);
    sentActive = null;
    sock.onopen = () => {
      heartbeat();
      presence();
    };
    sock.onmessage = (message) => {
      if (sock !== ws) return;
      heartbeat();
      chain = chain.then(async () => {
        if (sock !== ws) return;
        const data = JSON.parse(message.data);
        if (data.type === "ping") sock.send("pong");
        else if (data.type === "resync_required") {
          clearTimeout(beat);
          stopped = true;
          sock.onclose = null;
          sock.close();
          ws = null;
          await onResync();
        } else if (data.type === "events") {
          const fresh = (data.events || []).filter((e) => e.id > cursor);
          if (fresh.length) {
            cursor = fresh[fresh.length - 1].id;
            await onEvents(fresh);
          }
        } else if (data.type === "ready") {
          cursor = Math.max(cursor, data.cursor);
          attempt = 0;
          window.fuseBuild?.(data.build);
          status("live");
        }
      }).catch((error) => {
        console.warn("assistant stream", error);
      });
    };
    sock.onclose = (event) => {
      if (sock !== ws) return;
      clearTimeout(beat);
      if (event.code === 4401) {
        stopped = true;
        clearTimeout(timer);
        ws = null;
        status("session");
        return;
      }
      retry();
    };
    sock.onerror = () => sock.close();
  }

  window.addEventListener("focus", presence);
  window.addEventListener("blur", () => setTimeout(presence, 0));
  document.addEventListener("visibilitychange", presence);
  window.addEventListener("online", () => { if (!stopped && (!ws || ws.readyState > 1)) { attempt = 0; open(); } });

  return {
    // (Re)open from a cursor: a snapshot's event_cursor, so nothing after it is missed.
    start(from) {
      stopped = false;
      cursor = Math.max(0, Number(from) || 0);
      open();
    },
    get cursor() {
      return cursor;
    },
    stop() {
      stopped = true;
      clearTimeout(timer);
      clearTimeout(beat);
      if (ws) {
        ws.onclose = null;
        ws.close();
        ws = null;
      }
    },
  };
}
