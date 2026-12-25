// What the Images window shows, by the agent that viewed it. Pure, so
// tests/js/images.test.cjs can run it; chat/images.js feeds it the
// transcript on screen and the subagent rows (their `images`, listed by
// app/chat_run_state.py from each subagent's latest message).

// Between snapshots run.progress can change tools on the live reply and
// on frozen replies from the same run (tools_live, via payload.updates).
// Keep those messages, not their tools: a patch can replace the list or
// settle a call in place. A full sync always reads the entire transcript.
export function createMediaCheck(signature) {
  let source, size, active, live, previous;
  return function unchanged(messages, id, streamed) {
    const reset = !streamed || source !== messages || size !== messages.length || active !== id;
    if (reset) {
      source = messages;
      size = messages.length;
      active = id;
      const reply = id ?? messages.at(-1)?.id;
      live = messages.filter((msg) => msg.tools_live || msg.id === reply);
    }
    const next = signature(live);
    if (!reset && next === previous) return true;
    previous = next;
    return false;
  };
}

// Each read_file that came back as a picture, in call order; a run_code's
// nested calls sit in the same list.
export function viewedIn(messages) {
  const out = [];
  for (const msg of messages || []) {
    for (const trace of (msg && msg.tools) || []) {
      if (trace && trace.name === "read_file" && trace.image && typeof trace.image === "object" && !["error", "running"].includes(trace.status)) out.push(trace);
    }
  }
  return out;
}

// One group per agent with pictures. A subagent's view holds only its own;
// the main view holds main's, then each subagent's, oldest first (the rows
// come newest first).
export function imageGroups({ messages, rows, agent }) {
  if (agent) {
    const list = viewedIn(agent.messages);
    return list.length ? [{ key: String(agent.id || "agent"), label: agent.label || "Subagent", list }] : [];
  }
  const groups = [];
  const main = viewedIn(messages);
  if (main.length) groups.push({ key: "main", label: "Main agent", list: main });
  for (const row of [...(rows || [])].reverse()) {
    // A row lists read_file calls only, without the name the themes read.
    const list = (Array.isArray(row && row.images) ? row.images : []).filter((trace) => trace && trace.image && typeof trace.image === "object")
      .map((trace) => ({ ...trace, name: "read_file" }));
    if (list.length) groups.push({ key: String(row.id), label: String(row.description || "").trim() || "Subagent", list });
  }
  return groups;
}
