// A live reply's run.progress applied to its message, as the chat page does
// (static/chat/sync/apply.js), for the fields this page draws: content,
// reasoning, segments and tools. Returns false on a checkpoint mismatch: the
// caller then reads the thread again.

const untimed = (seg) => (seg && seg.type === "reasoning" ? { ...seg, ms: undefined } : seg);

function patchText(msg, field, patch) {
  if (!patch) return true;
  const text = msg[field] || "";
  if (!Number.isInteger(patch.from) || patch.from < 0 || patch.from > text.length) return false;
  msg[field] = text.slice(0, patch.from) + String(patch.text || "");
  return true;
}

function patchSegments(msg, change) {
  if (!Array.isArray(msg.segments)) msg.segments = [];
  if (Number.isInteger(change.from)) {
    if (change.from < 0 || change.from > msg.segments.length || !Array.isArray(change.items)) return false;
    msg.segments.splice(change.from, msg.segments.length - change.from, ...change.items);
    return true;
  }
  for (const patch of change.texts || []) {
    const seg = msg.segments[patch.index];
    if (!seg || (seg.type !== "content" && seg.type !== "reasoning") || !Number.isInteger(patch.from) || patch.from < 0 || patch.from > seg.text.length) return false;
    seg.text = seg.text.slice(0, patch.from) + patch.text;
  }
  if (Array.isArray(change.append)) {
    if (!Number.isInteger(change.base) || change.base === msg.segments.length) msg.segments.push(...change.append);
    else if (change.base < 0 || JSON.stringify(msg.segments.slice(change.base, change.base + change.append.length).map(untimed)) !== JSON.stringify(change.append.map(untimed))) return false;
  }
  return true;
}

function mergeTool(msg, event) {
  if (!event.id) return;
  const tools = Array.isArray(msg.tools) ? msg.tools : (msg.tools = []);
  const at = tools.findIndex((t) => t.id === event.id);
  const { event: _kind, ...fields } = event;
  if (at < 0) tools.push(fields);
  else tools[at] = { ...tools[at], ...fields };
}

export function applyProgress(msg, payload) {
  if (!msg || !payload) return true;
  if (Array.isArray(payload.tools)) {
    const prior = new Map((msg.tools || []).map((t) => [t.id, t]));
    msg.tools = payload.tools.map((t) => ({ ...prior.get(t.id), ...t }));
  }
  if (payload.message && typeof payload.message === "object") {
    Object.assign(msg, payload.message);
    return true;
  }
  for (const obj of payload.events || []) {
    const ev = obj && obj.fuse;
    if (!ev) {
      const delta = obj && obj.choices && obj.choices[0] && obj.choices[0].delta;
      if (delta && typeof delta.content === "string") msg.content = (msg.content || "") + delta.content;
      continue;
    }
    if (ev.event === "message.patch") {
      if (!patchText(msg, "content", ev.content) || !patchText(msg, "reasoning", ev.reasoning)) return false;
      if (ev.segments && !patchSegments(msg, ev.segments)) return false;
      msg.error = ev.error || "";
    } else if (ev.event === "tool") mergeTool(msg, ev);
  }
  return true;
}
