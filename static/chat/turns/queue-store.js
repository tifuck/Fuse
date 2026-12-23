// Per-item records isolate tabs' enqueues; tombstones prevent stale resurrection.
const prefix = id => 'fuse.chat.queue.' + id + '.item.';
// A tombstone only has to outlive another tab's stale copy of the item; past
// this it is swept, or every send/cancel would leave a key behind forever.
const TOMBSTONE_MS = 24 * 60 * 60 * 1000;
// One corrupt record must not stop the whole queue: it reads as null.
const parse = (raw, empty) => {
  try { return JSON.parse(raw || empty); } catch (_) { return null; }
};
export function readQueue(id) {
  const base = 'fuse.chat.queue.' + id;
  const legacy = parse(localStorage.getItem(base), '[]');
  if (Array.isArray(legacy)) for (const item of legacy) {
    if (typeof item?.id === 'string' && item.id && localStorage.getItem(prefix(id) + item.id) == null)
      localStorage.setItem(prefix(id) + item.id, JSON.stringify(item));
  }
  localStorage.removeItem(base);
  const keys = [];
  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i);
    if (key?.startsWith(prefix(id))) keys.push(key);
  }
  const items = [];
  const now = Date.now();
  for (const key of keys) {
    if (key.startsWith(prefix(id) + 'deleted.')) {
      // Legacy tombstones hold "true" (no time): treat them as expired.
      const value = localStorage.getItem(key);
      if (value === 'pending') continue;
      const at = Number(value);
      if (!Number.isFinite(at) || now - at > TOMBSTONE_MS) localStorage.removeItem(key);
      continue;
    }
    const item = parse(localStorage.getItem(key), 'null');
    if (item && typeof item.id === 'string' && !item.deleted && typeof item.text === 'string' && !localStorage.getItem(prefix(id) + 'deleted.' + item.id)) items.push(item);
  }
  return items.sort(queueOrder);
}
// Send now first, then as queued: the server's order (app/chat_queue.py next_item).
export function queueOrder(a, b) {
  return (b.priority || 0) - (a.priority || 0) || (a.created || 0) - (b.created || 0) || a.id.localeCompare(b.id);
}
export function queueItemDeleted(id, itemId) {
  return Boolean(localStorage.getItem(prefix(id) + 'deleted.' + itemId));
}
export function writeQueueItem(id, item) {
  const key = prefix(id) + item.id;
  if (localStorage.getItem(prefix(id) + 'deleted.' + item.id)) return;
  localStorage.setItem(key, JSON.stringify({ ...item, sending: false }));
}
// A Cancel is a pending tombstone until the server confirms it. Retry on
// boot even if the chat is never opened again.
export function pendingQueueDeletes() {
  const pending = [];
  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i);
    const match = /^fuse\.chat\.queue\.([A-Za-z0-9_-]+)\.item\.deleted\.([A-Za-z0-9_:-]+)$/.exec(key);
    if (match && localStorage.getItem(key) === 'pending') pending.push([match[1], match[2]]);
  }
  return pending;
}
export function deleteQueueItem(id, itemId, pending = false) {
  localStorage.setItem(prefix(id) + 'deleted.' + itemId, pending ? 'pending' : String(Date.now()));
  localStorage.removeItem(prefix(id) + itemId);
  localStorage.removeItem('fuse.chat.queue.held.' + id + '.' + itemId);
}
