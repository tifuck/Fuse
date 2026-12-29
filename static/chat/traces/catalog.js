// A nested search_tools describes helpers; only the direct tool can load a pack.
export function catalogSummary(trace) {
  const label = String(trace.query || trace.preview || "").toLowerCase();
  if (["hosts", "host", "machines"].includes(label)) return "Listed connected hosts";
  if (["skills", "skill"].includes(label)) return "Listed installed skills";
  if (trace.preview === "index") return trace.parent ? "Listed available helpers" : "Listed available tools";
  if (trace.parent) return trace.preview === "No matching helpers" ? trace.preview : "Checked available helpers";
  const loaded = String(trace.preview || "").split(",").filter((v) => v.trim()).length;
  return loaded ? `${loaded} tool${loaded === 1 ? "" : "s"} loaded` : "Checked available tools";
}

export function catalogHtml(data, kvListHtml) {
  if (!data) return null;
  const skills = Array.isArray(data.skills);
  const entries = skills ? data.skills : data.index || data.tools;
  if (Array.isArray(entries)) {
    const rows = entries.map((entry) => ({ title: entry?.name || entry?.slug, detail: entry?.description }));
    return kvListHtml(rows, rows.length) || `<p class="chat-tool-note">${skills ? "No enabled skills." : "No matching helpers."}</p>`;
  }
  const loaded = [...(data.loaded || []), ...(data.already_loaded || [])];
  return kvListHtml(loaded.map((title) => ({ title }))) || `<p class="chat-tool-note">No tools loaded.</p>`;
}

export function skillMarkdown(text) {
  // A later skill's first heading must not hide earlier bodies or failed entries.
  if (/^Loaded \d+ of \d+ skills\./.test(text)) return text;
  const start = text.search(/^#\s/m);
  return start < 0 ? "" : text.slice(start);
}

// Nested recall returns structured JSON so JS can inspect entries without parsing markdown.
export function memoryHtml(data, kvListHtml, renderMarkdown) {
  if (!data || !Array.isArray(data.memories)) return null;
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
  return kvListHtml(rows, rows.length) || `<p class="chat-tool-note">No saved memories.</p>`;
}
