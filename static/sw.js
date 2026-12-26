/* Fuse service worker: Web Push for chats not already in focus. */
const ICON = "/static/icon-maskable-192.png";
const BADGE = "/static/icon-192.png";

function pathOf(url) {
  try {
    return new URL(url, self.location.origin).pathname;
  } catch {
    return "";
  }
}

self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

async function alreadyShown(threadId) {
  if (!threadId) return false;
  const all = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  return all.some((client) => {
    if (client.visibilityState !== "visible" || !client.focused) return false;
    try {
      const url = new URL(client.url);
      return url.pathname === "/chat" && url.searchParams.get("t") === threadId;
    } catch {
      return false;
    }
  });
}

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = {};
  }
  if (!data || typeof data !== "object") data = {};
  const title = typeof data.title === "string" && data.title ? data.title : "Fuse";
  const body = typeof data.body === "string" ? data.body : "";
  // Same-origin only: a leading "/" alone would let "//host" through.
  let url = "/chat";
  if (typeof data.url === "string" && data.url.startsWith("/")) {
    try {
      const parsed = new URL(data.url, self.location.origin);
      if (parsed.origin === self.location.origin) url = parsed.pathname + parsed.search + parsed.hash;
    } catch {}
  }
  const threadId = typeof data.threadId === "string" ? data.threadId : "";
  event.waitUntil(
    (async () => {
      if (await alreadyShown(threadId)) return;
      await self.registration.showNotification(title, {
        body,
        icon: ICON,
        badge: BADGE,
        tag: threadId ? `fuse-chat-${threadId}` : "fuse-chat",
        data: { url },
      });
    })()
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const target = (event.notification.data && event.notification.data.url) || "/chat";
  event.waitUntil(
    (async () => {
      const all = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      const win = all.find((client) => pathOf(client.url) === "/chat");
      if (win) {
        await win.focus();
        const dest = new URL(target, self.location.origin).href;
        if (new URL(win.url).href === dest) return;
        try {
          await win.navigate(dest);
        } catch {}
        return;
      }
      await self.clients.openWindow(target);
    })()
  );
});
