/* Fuse chat-completion notifications: bell toggle + Web Push subscription.
   Per-device: each browser/PWA subscribes itself, so a turn finished on the
   server reaches every signed-in device (desktop, Android PWA, iOS PWA).
   Where Web Push is unavailable (Electron desktop wrapper, some embedded
   browsers), the bell falls back to local alerts: in-page notifications
   driven by the live chat event socket while this app is open. */
(() => {
  "use strict";
  const STORE_KEY = "fuse.alerts.mode";
  let signingOut = false;
  let localSub = null;

  function clearLogoutStorage() {
    try {
      localStorage.removeItem(STORE_KEY);
      localStorage.removeItem("fuse.chat.newDraft.v1");
      for (let i = localStorage.length - 1; i >= 0; i--) {
        const key = localStorage.key(i);
        if (key?.startsWith("fuse.chat.queue.")) localStorage.removeItem(key);
      }
    } catch {}
    try {
      sessionStorage.removeItem("fuse.chat.pendingTurn");
      sessionStorage.removeItem("fuse.chat.resume.v1");
      sessionStorage.removeItem("fuse.assistant.from");
      for (let i = sessionStorage.length - 1; i >= 0; i--) {
        const key = sessionStorage.key(i);
        if (key?.startsWith("fuse.chat.undo.")) sessionStorage.removeItem(key);
      }
    } catch {}
  }

  const csrf = () => {
    const el = document.querySelector('meta[name="csrf-token"]');
    return el ? el.content : "";
  };

  async function post(path, body) {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf() },
      body: JSON.stringify(body),
    });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  function addEndpoint(form, sub) {
    const field = document.createElement("input");
    field.type = "hidden";
    field.name = "push_endpoint";
    field.value = sub.endpoint;
    form.appendChild(field);
  }

  async function dropDeviceSubscription(form, known) {
    if (known) addEndpoint(form, known);
    const reg = await navigator.serviceWorker.getRegistration("/").catch(() => null);
    const close = reg?.getNotifications?.().then((notes) => notes.forEach((note) => note.close())).catch(() => {});
    const sub = known || await reg?.pushManager?.getSubscription().catch(() => null);
    if (sub && !known) addEndpoint(form, sub);
    await Promise.all([close, sub?.unsubscribe().catch(() => {})]);
  }

  document.addEventListener("submit", async (ev) => {
    const form = ev.target;
    if (ev.defaultPrevented || !(form instanceof HTMLFormElement) || form.getAttribute("action") !== "/logout") return;
    ev.preventDefault();
    if (signingOut) return;
    // Decide before unsubscribing or arming any cleanup. A native unload
    // prompt can be cancelled without telling the page the user stayed.
    if (window.fuseUnsaved?.() && !(await window.fuseConfirm("Sign out and discard unsaved work on this device?", {
      confirmLabel: "Sign out", danger: true, focusYes: false,
    }))) return;
    signingOut = true;
    if ("serviceWorker" in navigator) {
      let timer;
      const timeout = new Promise((resolve) => { timer = setTimeout(resolve, 2500); });
      await Promise.race([dropDeviceSubscription(form, localSub).catch(() => {}), timeout]);
      clearTimeout(timer);
    }
    // Run after the chat's pagehide handlers save reload state, not on submit.
    window.addEventListener("pagehide", clearLogoutStorage, { once: true });
    window.fuseSigningOut = true;
    try {
      form.submit();
    } catch {
      window.removeEventListener("pagehide", clearLogoutStorage);
      signingOut = window.fuseSigningOut = false;
      window.fuseUI?.toast({ key: "logout", kind: "err", msg: "Could not sign out. Try again." });
    }
  });
  if (!("serviceWorker" in navigator)) return;

  const btn = document.querySelector("[data-notif-toggle]");
  if (!btn) return;
  let busy = false;
  let vapid = "";
  let serverCount = 0;
  let mode = null; // "push" | "local" | null (off)

  // Alerts stay in the OS notification list (and in the dock counter GNOME
  // derives from it) until closed, and a tag does not replace one on Linux:
  // each thread keeps one, closed once the thread is read here or elsewhere.
  const shown = new Map();
  const tagFor = (threadId) => "fuse-chat-" + (threadId || "x");
  const viewedThread = () => new URLSearchParams(location.search).get("t") || "";
  const watching = () => document.visibilityState === "visible" && document.hasFocus();

  // `open` shows the thread in place: a reload would orphan every other alert.
  function show(threadId, title, body, open) {
    if (signingOut || mode !== "local" || Notification.permission !== "granted") return;
    if (shown.has(threadId)) shown.get(threadId).close();
    const note = new Notification(title, { body, icon: "/static/icon-maskable-192.png", tag: tagFor(threadId) });
    shown.set(threadId, note);
    note.onclose = () => {
      if (shown.get(threadId) === note) shown.delete(threadId);
    };
    note.onclick = () => {
      note.close();
      window.focus();
      // window.focus() cannot raise or restore the desktop app's window.
      window.dispatchEvent(new Event("fuse:raise"));
      if (threadId && threadId !== viewedThread()) open();
    };
  }

  async function clear(threadId) {
    if (!threadId) return;
    const note = shown.get(threadId);
    if (note) {
      shown.delete(threadId);
      note.close();
    }
    if (mode !== "push") return;
    const reg = await navigator.serviceWorker.getRegistration("/").catch(() => null);
    const notes = reg && reg.getNotifications ? await reg.getNotifications({ tag: tagFor(threadId) }).catch(() => []) : [];
    notes.forEach((item) => item.close());
  }

  const clearWatched = () => {
    if (watching()) clear(viewedThread());
  };
  window.addEventListener("focus", clearWatched);
  document.addEventListener("visibilitychange", clearWatched);
  // A reloaded page cannot reach these alerts again, so they would never clear.
  window.addEventListener("pagehide", () => shown.forEach((note) => note.close()));

  window.fusePush = {
    get push() {
      return mode === "push";
    },
    get local() {
      return mode === "local";
    },
    show,
    clear,
  };

  function urlB64ToUint8Array(b64) {
    const pad = "=".repeat((4 - (b64.length % 4)) % 4);
    const raw = atob((b64 || "").replace(/-/g, "+").replace(/_/g, "/") + pad);
    return Uint8Array.from(raw, (ch) => ch.charCodeAt(0));
  }

  function save() {
    try {
      if (mode) localStorage.setItem(STORE_KEY, mode);
      else localStorage.removeItem(STORE_KEY);
    } catch {}
  }

  function paint() {
    const on = mode !== null;
    btn.classList.toggle("is-on", on);
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    if (on) {
      btn.title =
        mode === "push"
          ? "Alerts are on for this device — click to turn off"
          : "Alerts are on for this device while a Fuse chat is open — click to turn off";
    } else if (serverCount > 0) {
      btn.title = `Alerts are on for ${serverCount} device${serverCount === 1 ? "" : "s"} — click to add this device`;
    } else {
      btn.title = "Notify me when a chat finishes on any device";
    }
  }

  // The bell is an icon; what a click did is said in a toast.
  function hint(kind, msg) {
    window.fuseUI?.toast({ key: "alerts", kind, title: "Alerts", msg });
  }

  async function tryEnablePush() {
    // Returns "push" on success; throws when the browser has no reachable
    // push service (Electron wrapper, embedded Chromium) or the network fails.
    if (!vapid || !("PushManager" in window)) throw new Error("push unavailable");
    const reg = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
    await navigator.serviceWorker.ready;
    let sub = await reg.pushManager.getSubscription();
    if (!sub) {
      sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlB64ToUint8Array(vapid),
      });
    }
    if (signingOut) {
      await sub.unsubscribe().catch(() => {});
      throw new Error("signing out");
    }
    localSub = sub;
    const json = sub.toJSON();
    try {
      await post("/notifications/subscribe", {
        endpoint: json.endpoint,
        keys: json.keys || {},
        user_agent: String(navigator.userAgent || "").slice(0, 300),
      });
    } catch (error) {
      // Without the server row the bell would claim "on" for a dead subscription.
      localSub = null;
      await sub.unsubscribe().catch(() => {});
      throw error;
    }
    return "push";
  }

  async function enable() {
    if (!("Notification" in window)) {
      hint("err", "This browser can't show notifications.");
      return;
    }
    const perm = await Notification.requestPermission();
    if (perm !== "granted") {
      hint("warn", "Notifications are blocked for this site. Allow them in the browser's site settings.");
      return;
    }
    try {
      mode = await tryEnablePush();
    } catch {
      // No push service (desktop wrapper) or transient failure: local alerts
      // still cover this device through the live event socket while open.
      mode = "local";
    }
    if (signingOut) return;
    if (mode === "push") serverCount += 1;
    save();
    paint();
    hint("ok", mode === "push" ? "On for this device." : "On for this device while a Fuse chat is open.");
    try {
      new Notification("Fuse", {
        body:
          mode === "push"
            ? "Alerts are on — you'll hear when a chat finishes."
            : "Alerts are on for this device while a Fuse chat is open.",
        icon: "/static/icon-maskable-192.png",
        tag: "fuse-alerts-on",
      });
    } catch {}
  }

  async function disable() {
    if (mode === "push" && localSub) {
      const server = await post("/notifications/unsubscribe", { endpoint: localSub.endpoint }).then(() => true, () => false);
      const browser = await localSub.unsubscribe().catch(() => false);
      // Either side gone stops delivery; with both still live, alerts are on.
      if (!server && !browser) {
        hint("err", "Could not turn alerts off. Try again.");
        return;
      }
      if (server) serverCount = Math.max(0, serverCount - 1);
    }
    mode = null;
    localSub = null;
    save();
    paint();
    hint("idle", "Off for this device.");
  }

  // /chat comes with the status in its chat config. A browser holding a
  // subscription still asks, to learn whether it is this account's (mine).
  function pageStatus() {
    try {
      return JSON.parse(document.getElementById("chat-config")?.textContent || "{}").notifications || null;
    } catch {
      return null;
    }
  }

  async function refresh() {
    try {
      const reg =
        "serviceWorker" in navigator
          ? (await navigator.serviceWorker.getRegistration("/").catch(() => null)) || null
          : null;
      localSub =
        reg && "PushManager" in window ? await reg.pushManager.getSubscription().catch(() => null) : null;
      let data = localSub ? null : pageStatus();
      if (!data) {
        const query = localSub ? "?endpoint=" + encodeURIComponent(localSub.endpoint) : "";
        const res = await fetch("/notifications/status" + query, { headers: { Accept: "application/json" } });
        if (!res.ok) return;
        data = await res.json();
      }
      // A server without Web Push still offers local alerts.
      if (!("Notification" in window)) {
        btn.hidden = true;
        return;
      }
      vapid = data.enabled ? data.vapid : "";
      serverCount = Number(data.count) || 0;
      if (localSub && data.mine === false) {
        // Another account's subscription, left behind by a sign-out on this
        // browser: drop it so that account's alerts stop arriving here.
        await localSub.unsubscribe().catch(() => {});
        localSub = null;
        if (mode === "push") mode = null;
      }
      if (localSub) mode = "push";
      else if (mode !== "local") mode = null;
      if (mode === "local" && Notification.permission !== "granted") {
        mode = null;
        save();
      }
      paint();
    } catch {}
  }

  let ready = null;
  btn.addEventListener("click", async () => {
    if (busy || signingOut) return;
    busy = true;
    try {
      await ready;
      if (signingOut) return;
      if (mode) await disable();
      else await enable();
    } catch {
      hint("err", "Could not change alerts. Try again.");
    } finally {
      busy = false;
    }
  });

  let stored = null;
  try {
    stored = localStorage.getItem(STORE_KEY);
  } catch {}
  if (stored === "local") mode = "local";
  ready = refresh();
})();
