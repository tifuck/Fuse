// HTTP/session transport: csrf, api, thread snapshots, stream reads, vault unlock.
import { S } from './state.js';
import { readQueue } from './turns/queue-store.js';
import { createSnapshotCache } from './snapshots.js';

const VAULT_WHAT = "Unlock machines to use SSH. Your account password unwraps those secrets here. Chat still works without it.";

function csrfToken() {
  const el = document.querySelector('meta[name="csrf-token"]');
  return (el && el.getAttribute("content")) || "";
}

// The session is gone, so nothing pending can be saved: the unsaved-changes
// guard must not hold the page (Electron cancels the navigation silently).
function signIn() {
  S.signingIn = true;
  snapshots.clear();
  window.location.assign("/login");
}

function unpackSegments(list) {
  if (!Array.isArray(list)) return;
  for (const msg of list) {
    if (!msg || !Array.isArray(msg.segments)) continue;
    const at = { content: 0, reasoning: 0 };
    msg.segments = msg.segments.map((seg) => {
      if (!seg || !(seg.type in at)) return seg;
      if (typeof seg.text === "string" || typeof seg.n !== "number") {
        at[seg.type] += typeof seg.text === "string" ? seg.text.length : 0;
        return seg;
      }
      const { n, ...rest } = seg;
      rest.text = String(msg[seg.type] || "").slice(at[seg.type], at[seg.type] + n);
      at[seg.type] += n;
      return rest;
    });
  }
}

function unpackThread(data) {
  if (data && data.segments_packed) {
    unpackSegments(data.messages);
    delete data.segments_packed;
  }
  return data;
}

// Threads opened on this page, for the next open (fetchThreadSnapshot).
const snapshots = createSnapshotCache();

// A warm download or a cached snapshot can have every page ready at once.
// Decode within a frame budget. Never join pages from two different reads.
async function joinSnapshot(lines, signal) {
  const last = unpackThread(JSON.parse(lines.at(-1)));
  if (last.partial) throw new Error("Chat snapshot was incomplete.");
  if (!last.rest) return last;
  const head = unpackThread(JSON.parse(lines[0]));
  const older = [];
  let start = performance.now();
  for (let i = 1; i < lines.length; i++) {
    if (performance.now() - start > 8) {
      if (globalThis.scheduler?.yield) await scheduler.yield();
      else await new Promise(resolve => setTimeout(resolve, 0));
      signal?.throwIfAborted();
      start = performance.now();
    }
    const page = i === lines.length - 1 ? last : unpackThread(JSON.parse(lines[i]));
    if (!head.partial || !page.rest || head.id !== page.id || head.revision !== page.revision ||
        head.event_cursor !== page.event_cursor || head.thread_cursor !== page.thread_cursor ||
        (lines.length > 2 && page.offset !== older.length)) throw new Error("Chat snapshot lines do not match.");
    for (const msg of page.messages) older.push(msg);
  }
  if (head.message_count !== older.length + head.messages.length) throw new Error("Chat snapshot was incomplete.");
  const { partial: _partial, message_count: _count, ...full } = head;
  if (last.meter && full.compaction) full.compaction.meter = last.meter;
  full.messages = older.concat(head.messages);
  return full;
}

// A streamed snapshot (?stream=split) is NDJSON: for long threads a partial
// line with only the newest messages, then the older ones from the same
// server build. Resolves with the complete snapshot and its lines.
async function readThreadStream(res, onPartial, signal) {
  const reader = res.body.getReader();
  // The boot download was not started with this signal: end it from here.
  signal?.addEventListener("abort", () => reader.cancel().catch(() => {}), { once: true });
  const decoder = new TextDecoder();
  let parts = [];
  let first;
  const lines = [];
  const take = (line) => {
    if (!line.trim()) return;
    lines.push(line);
    if (lines.length !== 1) return;
    first = unpackThread(JSON.parse(line));
    if (first.partial) onPartial(first);
  };
  for (;;) {
    const { value, done } = await reader.read();
    if (signal?.aborted) throw signal.reason;
    if (done) break;
    // Only the new chunk is scanned for the line break; the multi-megabyte
    // second line is joined once instead of being rescanned per chunk.
    let text = decoder.decode(value, { stream: true });
    let nl;
    while ((nl = text.indexOf("\n")) >= 0) {
      parts.push(text.slice(0, nl));
      take(parts.join(""));
      parts = [];
      text = text.slice(nl + 1);
    }
    if (text) parts.push(text);
  }
  parts.push(decoder.decode());
  take(parts.join(""));
  if (!first || (first.partial && lines.length < 2)) throw new Error("Chat snapshot was incomplete.");
  return { full: first.partial ? await joinSnapshot(lines, signal) : first, lines };
}

// A kept snapshot the server confirmed unchanged at its thread cursor, so
// nothing about the thread happened up to `seen` (the socket's cursor when
// asked): the view is that current, and needs no reconcile for those events.
async function openKept(kept, seen, signal) {
  const full = await joinSnapshot(kept.lines, signal);
  full.event_cursor = Math.max(full.event_cursor, seen);
  return full;
}

// chat-boot.js starts the linked thread's download from <head>. Not taken
// (another thread opened first, a read that must name queued sends, or no
// open at all: dropBootThread), it is ended instead of downloading on
// beside the read that is used.
function takeBootThread(id, use = true) {
  const boot = window.__fuseBootThread;
  window.__fuseBootThread = null;
  if (boot && use && boot.id === id) return boot.response;
  boot?.abort?.();
  return null;
}

function dropBootThread() {
  takeBootThread("", false);
}

// chat-boot.js starts the first /chat/sync from <head>; only the first call
// takes it, every resync after that is a fresh request.
function takeBootSync() {
  const boot = window.__fuseBootSync;
  window.__fuseBootSync = null;
  return boot || null;
}

function isTransportError(error) {
  return !error || !error.status;
}

export function createNet(ctx) {
  const { picker, sync, turns } = ctx;
    function sendSyncView(runId) {
    const next = String(runId || "");
    if (S._syncViewSent === next) return;
    if (S.socket && S.socket.readyState === WebSocket.OPEN) {
      try {
        S.socket.send(JSON.stringify({ type: "view", run_id: next || null }));
        S._syncViewSent = next;
      } catch (_) {}
    }
  }

    function showVaultUnlock(message, opts) {
    const force = opts && opts.force;
    if (!force && !S.config.ssh_hosts) return;
    if (window.fuseUI) {
      window.fuseUI.vaultPrompt({
        message: VAULT_WHAT,
        error: message || "",
        onUnlocked: () => {
          S.config.vault = "unlocked";
        },
      });
    }
  }

    async function api(path, opts) {
    opts = opts || {};
    const headers = { "X-CSRF-Token": csrfToken(), ...(opts.headers || {}) };
    if (opts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
    let res;
    try {
      res = (path === "/chat/sync" && await takeBootSync()) || await fetch(path, { ...opts, headers });
    } catch (error) {
      if (opts.signal?.aborted) throw error;
      if (!isLive()) markDisconnected();
      const netError = new Error("Could not connect to the backend");
      netError.status = 0;
      throw netError;
    }
    // A broken success body is an uncertain result, not an empty ACK. In
    // particular, keep the command id for a retry and the last sync cursor.
    const data = res.status === 204 ? {} : await res.json().catch((error) => {
      if (opts.signal?.aborted) throw error;
      if (res.ok) throw Object.assign(new Error("Incomplete response from the backend"), { status: 0 });
      return {};
    });
    const errType = data.error && data.error.type;
    const nestedType = data.detail && data.detail.error && data.detail.error.type;
    if (res.status === 401 && (errType === "vault_locked" || nestedType === "vault_locked")) {
      showVaultUnlock("Unlock machines to use SSH.", { force: true });
      const vaultError = new Error((data.error && data.error.message) || "Unlock your machines");
      vaultError.status = 401;
      vaultError.vaultLocked = true;
      throw vaultError;
    }
    // A CSRF refusal means the session cookie expired or was replaced; /login
    // signs in again or, still signed in, reloads the app with a fresh token.
    if (res.status === 401 || (res.status === 403 && ((data.error && data.error.type === "auth") || data.detail === "CSRF"))) {
      signIn();
      const authError = new Error("Your session expired. Redirecting to sign in.");
      authError.status = res.status;
      throw authError;
    }
    if (!res.ok) {
      const detail = data.detail;
      const msg = typeof detail === "string" ? detail : typeof data.error === "string" ? data.error : data.error && data.error.message;
      const requestError = new Error(msg || `Request failed (${res.status})`);
      requestError.status = res.status;
      requestError.data = data;
      throw requestError;
    }
    return data;
  }

    // Command ids still waiting in a thread's local send queue. The snapshot
  // reports which of them the server already accepted (accepted_queue_ids).
  function queuedParam(id) {
    try {
      const items = readQueue(id);
      const ids = Array.isArray(items) ? items.map((item) => item && item.id).filter((v) => typeof v === "string" && v).slice(0, 64) : [];
      return ids.length ? "&queued=" + encodeURIComponent(ids.join(",")) : "";
    } catch (_) {
      return "";
    }
  }

    // `signal` ends the download when the navigation it serves is replaced;
  // the caller then gets the abort as the rejection, never a second request.
  async function fetchThreadSnapshot(id, onPartial, signal, onPreview) {
    const queued = queuedParam(id);
    // Queued sends need this read's accepted_queue_ids: neither the boot
    // download (its address names none) nor a kept copy answers that.
    const boot = takeBootThread(id, !queued);
    const kept = !queued && !boot ? snapshots.get(id) : null;
    if (kept?.preview) onPreview?.(kept.preview);
    const seen = S.cursor;
    const res = await (boot || fetch("/chat/threads/" + encodeURIComponent(id) + "?pack=1&stream=split&early=1&pages=1&history=1&meter=lazy" +
      (kept ? "&observed_thread_cursor=" + kept.cursor : "") + queued, {
      headers: { "X-CSRF-Token": csrfToken() },
      signal,
    }).catch(() => null));
    if (signal?.aborted) {
      res?.body?.cancel().catch(() => {});
      throw signal.reason;
    }
    const type = (res && res.ok && res.headers.get("Content-Type")) || "";
    if (res?.body && type.includes("ndjson")) {
      try {
        const { full, lines } = await readThreadStream(res, onPartial, signal);
        keepSnapshot(full, lines, !queued);
        return full;
      } catch (_) {}
    } else if (kept && type.includes("json")) {
      const data = await res.json().catch(() => null);
      if (signal?.aborted) throw signal.reason;
      if (data?.unchanged) {
        try { return { ...await openKept(kept, seen, signal), compacting: Boolean(data.compacting) }; } catch (_) { snapshots.drop(id); }
      }
    }
    if (signal?.aborted) throw signal.reason;
    // Errors, redirects to sign-in and interrupted streams take the ordinary
    // request path so they surface exactly as before.
    return unpackThread(await api("/chat/threads/" + encodeURIComponent(id) + "?pack=1" + queued, { signal, headers: { "X-Fuse-History": "1" } }));
  }

    // Only a thread at rest is kept: a live run's snapshot is durable only
  // up to its stamp, and its permission asks and background work move on.
  function keepSnapshot(data, lines, keep) {
    const live = data.running !== false || ["queued", "running"].includes(data.run?.status);
    if (!keep || live || !Number.isSafeInteger(data.thread_cursor)) return snapshots.drop(data.id);
    // Never hydrate an unvalidated copy into the live view. A plain excerpt
    // has no tools, links, permission controls or effect on the sync cursor.
    const last = data.messages?.at(-1);
    const preview = last?.role === "assistant" && last.content
      ? { revision: data.revision, text: last.content.slice(-1600) } : null;
    snapshots.put(data.id, lines, data.thread_cursor, preview);
  }

    function isLive() {
    return S.syncState === "live" && S.socket && S.socket.readyState === WebSocket.OPEN;
  }

    function requireLive() {
    if (isLive()) return true;
    picker.setHint("Could not connect to the backend", true);
    return false;
  }

    function markDisconnected() {
    if (S.syncState === "session") return;
    S.syncState = navigator.onLine ? "reconnecting" : "offline";
    S.syncLabel = navigator.onLine ? "Reconnecting" : "Disconnected";
    sync.syncStatus();
    // An open socket never closes itself while the server keeps pinging, so
    // nothing would flip syncState back to live. Closing runs the retry path.
    if (S.socket && S.socket.readyState === WebSocket.OPEN) S.socket.close();
  }

  return {
    api,
    fetchThreadSnapshot,
    isLive,
    markDisconnected,
    queuedParam,
    requireLive,
    sendSyncView,
    signIn,
    VAULT_WHAT,
    isTransportError,
    unpackThread,
  };
}

export { VAULT_WHAT, csrfToken, dropBootThread, isTransportError, unpackThread };
