// The three history tools and direct reads of a retained run_code result.
export const lookupVerbs = { find_chat: "Find Chat", search_chats: "Search Chats", read_chat: "Read Chat", read_result: "Result" };

export function lookupSubject(trace) {
  const listing = trace.name === "find_chat" && !String(trace.query || "").trim();
  const target = listing ? "chat and project list" : trace.query ? JSON.stringify(trace.query) : trace.identifier;
  const fallback = trace.name === "read_result" ? String(trace.preview || "").split(" ")[0] || "kept result" : trace.name === "read_chat" ? "chat" : "chats";
  return [target || fallback, trace.summary].filter(Boolean).join(", ");
}

export function historyHtml(trace, output, escape) {
  let data;
  try { data = JSON.parse(output); } catch (_) { /* Older rows saved only a count. */ }
  const text = (value) => `<pre class="chat-console-out is-stdout">${escape(value)}</pre>`;
  const notes = [];
  if (data?.limited) notes.push("Some messages could not be read.");
  if (data?.next_cursor) notes.push("More history available on the next page.");
  if (trace.name === "find_chat" && Array.isArray(data?.chats) && Array.isArray(data.projects)) {
    const lines = data.projects.map(p => `Project · ${p?.name} (${p?.project})`);
    for (const chat of data.chats) lines.push(`${chat?.title} (${chat?.chat})${chat?.archived ? " · archived" : ""}`);
    if (!lines.length) lines.push("No matching chats or projects.");
    return text([...lines, ...notes].join("\n"));
  }
  if (!Array.isArray(data?.refs)) {
    if (/^\d+ (match(?:es)?|messages?|chats?, \d+ projects?)$/.test(output)) return text(`${output} · Details were not saved for this call.`);
    return null;
  }
  if (!data.refs.length) return text([trace.name === "search_chats" ? "No matches on this page." : "No messages.", ...notes].join("\n"));
  const body = JSON.stringify({ ...data, query: trace.query || "" });
  return `<pre class="chat-console-out is-stdout"><fuse-history-result data-request="${escape(body)}">Loading messages…</fuse-history-result>${notes.length ? "\n" + notes.join("\n") : ""}</pre>`;
}

// A folded script can contain hundreds of rows. Resolve references only when
// their details are visible, never by rerunning a search against a changed index.
export function installHistoryResults(api) {
  const visible = new IntersectionObserver(entries => {
    for (const { target, isIntersecting } of entries) {
      if (!isIntersecting || !target.isConnected) continue;
      visible.unobserve(target);
      target.load();
    }
  });
  customElements.define("fuse-history-result", class extends HTMLElement {
    connectedCallback() { if (!this.loaded) visible.observe(this); }
    disconnectedCallback() { visible.unobserve(this); }
    async load() {
      if (this.loaded) return;
      this.loaded = true;
      try {
        const { lines } = await api("/chat/history/details", { method: "POST", body: this.dataset.request });
        this.textContent = lines.join("\n\n");
      } catch (_) {
        this.textContent = "Could not load messages. ";
        const retry = document.createElement("button");
        retry.type = "button";
        retry.textContent = "Retry";
        retry.onclick = () => { this.loaded = false; this.textContent = "Loading messages…"; this.load(); };
        this.append(retry);
      }
    }
  });
}
