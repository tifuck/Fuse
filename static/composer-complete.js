/* Trigger parser + ranking for composer @ / path / history palettes. No DOM. */
(() => {
  const root = typeof window !== "undefined" ? window : globalThis;
  const SLASH_BUILTINS = /^(undo|retry|redo|rewind|title|init|compact|help|artifacts)$/;

  function joinPath(base, name) {
    const b = String(base || "").replace(/\/+$/, "");
    const n = String(name || "").replace(/^\/+/, "");
    if (!b) return n;
    if (!n) return b;
    return b + "/" + n;
  }

  function unique(list, keyFn) {
    const seen = new Set();
    const out = [];
    for (const item of list) {
      const key = keyFn(item);
      if (!key || seen.has(key)) continue;
      seen.add(key);
      out.push(item);
    }
    return out;
  }

  function insideFenceOrUrl(text, caret) {
    const before = text.slice(0, caret);
    const nl = before.lastIndexOf("\n");
    const line = before.slice(nl + 1);
    const above = nl < 0 ? "" : before.slice(0, nl);
    // An open fence above the caret: a bare line of the same character, at least as long, closes it.
    // Only text with a fence in it is read line by line.
    if (above.includes("```") || above.includes("~~~")) {
      let fence = "";
      for (const l of above.split("\n")) {
        const m = l.match(/^\s*(`{3,}|~{3,})(.*)$/);
        if (!m) continue;
        if (!fence) fence = m[1];
        else if (m[1][0] === fence[0] && m[1].length >= fence.length && !m[2].trim()) fence = "";
      }
      if (fence) return true;
    }
    let ticks = 0;
    for (const ch of line) if (ch === "`") ticks += 1;
    if (ticks % 2 === 1) return true;
    if (/https?:\/\/\S*$/i.test(line) || /mailto:\S*$/i.test(line)) return true;
    return false;
  }

  // A known path as a token is matched against it: in lower case, and with
  // every separator a "/" (a token may start at any of its segments).
  function pathEntry(text) {
    const low = text.toLowerCase();
    return { text, low, norm: low.replace(/\\/g, "/") };
  }

  // Entries of a listing or a traces list, made once per list rather than on
  // every keystroke: a long transcript holds thousands of paths.
  const indexed = new WeakMap();
  function entriesOf(list, strings) {
    if (!list || typeof list !== "object") return [];
    let entries = indexed.get(list);
    if (!entries) {
      entries = strings(list).filter(Boolean).map(pathEntry);
      indexed.set(list, entries);
    }
    return entries;
  }

  function listingStrings(listing) {
    const out = [];
    for (const entry of listing.entries || []) {
      const full = joinPath(listing.path, entry.name);
      out.push(full);
      out.push(String(entry.name || ""));
      if (entry.kind === "dir" || entry.kind === "directory") {
        out.push(full + "/");
        out.push(String(entry.name || "") + "/");
      }
    }
    return out;
  }

  function traceStrings(traces) {
    const out = [];
    for (const t of traces) {
      for (const key of ["path", "cwd", "pattern"]) {
        if (t && t[key]) out.push(String(t[key]));
      }
    }
    return out;
  }

  function knownPaths(ctx) {
    const out = [];
    for (const a of (ctx && ctx.attachments) || []) {
      const name = a && (a.name || a.filename || a.path);
      if (name) out.push(String(name));
    }
    if (ctx && ctx.project && ctx.project.remote_path) out.push(String(ctx.project.remote_path));
    return entriesOf(ctx && ctx.listing, listingStrings)
      .concat(entriesOf(ctx && ctx.traces, traceStrings), out.map(pathEntry));
  }

  function entryMatches(entry, t, bare) {
    if (entry.low.startsWith(t) || entry.low === bare) return true;
    // A suffix from a segment start: an occurrence at the start or after a "/".
    for (let at = entry.norm.indexOf(t); at >= 0; at = entry.norm.indexOf(t, at + 1)) {
      if (at === 0 || entry.norm[at - 1] === "/") return true;
    }
    return false;
  }

  function tokenMatchesKnown(token, known) {
    const t = token.toLowerCase();
    if (!t) return false;
    const bare = t.replace(/\/$/, "");
    return known.some((entry) => entry.low && entryMatches(entry, t, bare));
  }

  // A suffix regex retries at every position in a long word before a space.
  function wordAt(text, caret) {
    let start = caret;
    while (start > 0 && !/\s/.test(text[start - 1])) start--;
    return text.slice(start, caret);
  }

  function trigger(text, caret, ctx, token) {
    text = String(text || "");
    if (caret == null) caret = text.length;
    caret = Math.max(0, Math.min(caret, text.length));
    if (!text.includes("\n") && text.startsWith("/")) {
      const m = text.match(/^\/([a-z0-9]*(?:-[a-z0-9]*)*)/i);
      return {
        kind: "slash",
        query: m ? (m[1] || "").toLowerCase() : "",
        start: 0,
        end: m ? m[0].length : 1,
      };
    }
    token ??= wordAt(text, caret);
    if (!/[@/]/.test(token) || insideFenceOrUrl(text, caret)) return null;
    const at = token.match(/@([A-Za-z0-9_./:+-]*)$/);
    if (at) {
      return { kind: "at", query: at[1], start: caret - at[0].length, end: caret };
    }
    const start = caret - token.length;
    if (start === 0 && token.startsWith("/")) return null;
    const isRel = /^(?:\.\.?|~)(?:\/[A-Za-z0-9._/-]*)?$/.test(token) && token.includes("/");
    const isAbsMid = start > 0 && /^\/[A-Za-z0-9._/-]*$/.test(token);
    const knownHit = token.includes("/") && tokenMatchesKnown(token, knownPaths(ctx));
    if (isRel || isAbsMid || knownHit) {
      return { kind: "path", query: token, start, end: caret };
    }
    return null;
  }

  function scoreItem(item, q) {
    const text = String(item.text || "").toLowerCase();
    const query = String(q || "").toLowerCase();
    let score = 0;
    if (query && text.startsWith(query)) score += 3;
    else if (query && text.includes(query)) score += 1;
    if (item.recent) score += 2;
    return score;
  }

  // The `n` best rows in sort order (score, then text; ties keep their
  // order), as a stable sort and slice would give, without sorting every row:
  // a long transcript offers thousands. Collator.compare is localeCompare.
  const collator = new Intl.Collator();
  function best(rows, q, n = 12) {
    const order = (a, b) => b.score - a.score || collator.compare(a.row.text, b.row.text);
    const top = [];
    for (const row of rows) {
      const item = { row, score: scoreItem(row, q) };
      if (top.length === n && order(item, top[n - 1]) >= 0) continue;
      let i = top.length;
      while (i > 0 && order(item, top[i - 1]) < 0) i -= 1;
      top.splice(i, 0, item);
      if (top.length > n) top.pop();
    }
    return top.map((item) => item.row);
  }

  function items(trig, ctx) {
    if (!trig) return [];
    ctx = ctx || {};
    if (trig.kind === "at") return atItems(trig.query, ctx);
    if (trig.kind === "path") return pathItems(trig.query, ctx);
    return [];
  }

  const mentionKey = (row) => row.kind + ":" + row.insert.toLowerCase();

  // What a traces list offers the @ palette, made once per list: its rows
  // without repeats, their keys, and their text in lower case for the filter.
  const mentions = new WeakMap();
  function traceMentions(traces) {
    let made = mentions.get(traces);
    if (!made) {
      const rows = [];
      traces.forEach((t, idx) => {
        for (const key of ["path", "cwd", "pattern"]) {
          if (!t[key]) continue;
          rows.push({
            kind: "file",
            text: String(t[key]),
            insert: String(t[key]),
            hint: key === "cwd" ? "cwd" : "file",
            recent: idx < 8,
          });
        }
      });
      const items = unique(rows, mentionKey).map((row) => ({ row, text: row.text.toLowerCase(), insert: row.insert.toLowerCase() }));
      made = { items, keys: new Set(items.map((item) => mentionKey(item.row))) };
      mentions.set(traces, made);
    }
    return made;
  }

  function atItems(query, ctx) {
    const q = String(query || "").toLowerCase();
    const traced = traceMentions(ctx.traces || []);
    const rows = [];
    const listing = ctx.listing;
    (ctx.attachments || []).forEach((a) => {
      const name = a.name || a.filename || a.path;
      if (!name) return;
      rows.push({ kind: "file", text: String(name), insert: String(name), hint: "attachment", recent: true });
    });
    ((listing && listing.entries) || []).forEach((entry) => {
      const full = joinPath(listing.path, entry.name);
      rows.push({
        kind: "file",
        text: entry.name,
        insert: full,
        hint: entry.kind === "dir" || entry.kind === "directory" ? "folder" : "file",
      });
    });
    (ctx.projects || []).forEach((p) => {
      const name = p.project_name || p.name || "";
      if (!name) return;
      rows.push({
        kind: "project",
        text: name,
        insert: p.remote_path || name,
        hint: p.host_alias || "project",
      });
    });
    const hosts = new Set();
    (ctx.projects || []).forEach((p) => { if (p.host_alias) hosts.add(p.host_alias); });
    (ctx.threads || []).forEach((t) => { if (t.host_alias) hosts.add(t.host_alias); });
    hosts.forEach((alias) => {
      rows.push({ kind: "host", text: alias, insert: alias, hint: "host" });
    });
    (ctx.threads || []).forEach((t) => {
      const title = (t.title || "").trim();
      if (!title || title.toLowerCase() === "new chat" || t.archived) return;
      const insert = /\s/.test(title) ? `"${title}"` : title;
      rows.push({ kind: "chat", text: title, insert, hint: "chat" });
    });
    (ctx.skills || []).forEach((s) => {
      const slug = s.slug || s.name;
      if (!slug) return;
      rows.push({ kind: "skill", text: slug, insert: slug, hint: s.description || "skill" });
    });
    // The traces' rows come first, so another row with the same key gives way.
    const filtered = traced.items.filter((item) => !q || item.text.includes(q) || item.insert.includes(q)).map((item) => item.row)
      .concat(unique(rows, mentionKey).filter((row) => !traced.keys.has(mentionKey(row))
        && (!q || row.text.toLowerCase().includes(q) || row.insert.toLowerCase().includes(q))));
    return best(filtered, q);
  }

  function pathItems(query, ctx) {
    const q = String(query || "");
    const ql = q.toLowerCase();
    const rows = [];
    knownPaths(ctx).forEach((entry) => {
      if (!tokenMatchesKnown(q, [entry]) && !entry.low.includes(ql)) return;
      rows.push({ kind: "file", text: entry.text, insert: entry.text, hint: "path" });
    });
    const listing = ctx.listing;
    ((listing && listing.entries) || []).forEach((entry) => {
      const full = joinPath(listing.path, entry.name);
      if (!tokenMatchesKnown(q, [pathEntry(full), pathEntry(String(entry.name || ""))])) return;
      rows.push({
        kind: "file",
        text: full,
        insert: full,
        hint: entry.kind === "dir" || entry.kind === "directory" ? "folder" : "file",
      });
    });
    const filtered = unique(rows, (row) => row.insert.toLowerCase());
    return best(filtered, q);
  }

  function history(ctx) {
    const prompts = (ctx && ctx.prompts) || [];
    const out = [];
    const seen = new Set();
    for (let i = prompts.length - 1; i >= 0; i -= 1) {
      const text = String(prompts[i] || "").trim();
      if (!text) continue;
      const slash = text.match(/^\/([a-z0-9]+)\b/i);
      if (slash && SLASH_BUILTINS.test(slash[1].toLowerCase())) continue;
      const key = text.toLowerCase();
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(text);
      if (out.length >= 20) break;
    }
    return out;
  }

  root.FuseComposerComplete = {
    wordAt,
    trigger,
    items,
    history,
    joinPath,
  };
})();
