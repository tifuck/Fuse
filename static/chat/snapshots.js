// Thread snapshots this page downloaded, kept as the NDJSON lines they came
// in, so a chat opened again is painted from here when the server answers
// "unchanged" for the thread cursor they carry (net.fetchThreadSnapshot).
// Text, not objects: each open parses its own copy, which nothing else holds.
// Least recently used goes first past `entries` threads or `chars` of text;
// a copy older than `ttl` is dropped, since a few things it shows (a plan
// meter's numbers) move without a thread event. Memory only: a sign-out,
// which leaves the page, drops it.
export function createSnapshotCache({ entries = 8, chars = 12_000_000, ttl = 300_000, now = Date.now } = {}) {
  const kept = new Map();
  let total = 0;

  function drop(id) {
    const entry = kept.get(id);
    if (!entry) return;
    total -= entry.size;
    kept.delete(id);
  }

  function get(id) {
    const entry = kept.get(id);
    if (!entry) return null;
    if (now() - entry.at > ttl) {
      drop(id);
      return null;
    }
    kept.delete(id);
    kept.set(id, entry);
    return entry;
  }

  function put(id, lines, cursor, preview) {
    drop(id);
    const size = lines.reduce((sum, line) => sum + line.length, 0);
    if (size > chars) return;
    kept.set(id, { lines, cursor, preview, at: now(), size });
    total += size;
    for (const key of kept.keys()) {
      if (kept.size <= entries && total <= chars) break;
      drop(key);
    }
  }

  function clear() {
    kept.clear();
    total = 0;
  }

  return { clear, drop, get, put, get count() { return kept.size; }, get chars() { return total; } };
}
