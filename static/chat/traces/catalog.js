function hostRows(text) {
  const raw = String(text || "").trim();
  const bound = (raw.match(/^This chat is bound to (\S+)/m) || [])[1] || "";
  const rows = [];
  for (const line of raw.split("\n")) {
    const m = line.match(/^- (\S+)\s+(.+)$/);
    if (!m) continue;
    const [, alias, rest] = m;
    const info = rest.replace(/^connector\s+/, "").replace(/\s{2,}/g, " · ");
    rows.push({ title: alias, detail: alias === bound ? `bound · ${info}` : info });
  }
  return rows;
}

export function catalogHtml(data, kvListHtml, text = "") {
  if (!data) {
    const hosts = hostRows(text);
    if (hosts.length) return kvListHtml(hosts, hosts.length);
    if (/^No .*hosts\b/i.test(String(text || "").trim())) return '<p class="chat-tool-note">No connected hosts.</p>';
    return null;
  }
  const skills = Array.isArray(data.skills);
  const entries = skills ? data.skills : data.index || data.tools;
  if (Array.isArray(entries)) {
    const rows = entries.map((entry) => ({ title: entry?.name || entry?.slug, detail: entry?.description }));
    const omitted = Number(data.omitted) || 0;
    return kvListHtml(rows, rows.length, omitted) || `<p class="chat-tool-note">${skills ? "No enabled skills." : "No matching helpers."}</p>`;
  }
  const loaded = [...(data.loaded || []), ...(data.already_loaded || [])];
  return kvListHtml(loaded.map((title) => ({ title }))) || '<p class="chat-tool-note">No tools loaded.</p>';
}

export function skillMarkdown(text) {
  // A later skill's first heading must not hide earlier bodies or failed entries.
  if (/^Loaded \d+ of \d+ skills\./.test(text)) return text;
  const start = text.search(/^#\s/m);
  return start < 0 ? "" : text.slice(start);
}

// Nested recall returns structured JSON so JS can inspect entries without parsing markdown.
export function memoryHtml(data, kvListHtml, renderMarkdown, text = "") {
  if (!data) {
    const rows = [];
    let scope = "";
    for (const line of String(text || "").split("\n")) {
      if (/^Global memories:/i.test(line)) { scope = "global"; continue; }
      if (/^This project's memories:/i.test(line)) { scope = "project"; continue; }
      const m = line.match(/^- (\S+) \[([^\]]+)\]\s+[—-]\s+(.+)$/);
      if (m) rows.push({ title: m[1], detail: [m[2], scope, m[3]].filter(Boolean).join(" · ") });
    }
    return rows.length ? kvListHtml(rows, rows.length) : null;
  }
  if (!Array.isArray(data.memories)) return null;
  const missing = Array.isArray(data.missing) ? data.missing.filter((name) => typeof name === "string" && name) : [];
  const hasBodies = data.memories.some((item) => typeof item?.body === "string");
  if (hasBodies || missing.length) {
    const blocks = data.memories.map((item) => {
      const meta = [item?.type, item?.scope, item?.updated_at ? `updated ${String(item.updated_at).slice(0, 10)}` : ""].filter(Boolean).join(", ");
      const head = `## ${item?.name || "memory"}${meta ? ` [${meta}]` : ""}`;
      const body = [item?.description, item?.body].filter(Boolean).join("\n\n");
      return body ? `${head}\n${body}` : head;
    });
    if (missing.length) blocks.push(`Not found: ${missing.join(", ")}`);
    if (typeof data.note === "string" && data.note) blocks.push(data.note);
    return `<div class="chat-tool-md chat-md">${renderMarkdown(blocks.join("\n\n"), false, [])}</div>`;
  }
  const rows = data.memories.map((item) => ({
    title: item?.name,
    detail: [item?.type, item?.scope, item?.description].filter(Boolean).join(" · "),
  }));
  return kvListHtml(rows, rows.length) || '<p class="chat-tool-note">No saved memories.</p>';
}
