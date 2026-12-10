// The assistant's entry points on /chat without the DOM (docs/assistant.md ›
// Entry points): what the pinned row and the header avatar say, the
// shortcut, and the way back from /assistant to the chat a tab left.
import { avatarState, tagCounts } from '../assistant/app/state.js';
import { ASSISTANT_LABEL } from '../assistant/label.js';

export const ASSISTANT_PATH = "/assistant";
// sessionStorage: the chat this tab left for the assistant.
export const FROM_KEY = "fuse.assistant.from";

// {name, status, state, needs, badge}: "2 need you, 1 failed, 3 running",
// else what is ready, else "All clear"; the avatar's state as the page draws
// it; badge is the count on the header toggle's avatar ({n, tone, word}: what
// waits, else what failed, else questions, else what runs), or null.
export function entryView(profile, board, now = new Date()) {
  const c = tagCounts(board?.needs || [], board?.moving || []);
  const parts = [];
  if (c.waiting) parts.push(c.waiting + (c.waiting === 1 ? " needs you" : " need you"));
  if (c.failed) parts.push(c.failed + " failed");
  if (c.asked) parts.push(c.asked + (c.asked === 1 ? " question" : " questions"));
  if (c.running) parts.push(c.running + " running");
  if (!parts.length && c.ready) parts.push(c.ready + " ready");
  return {
    name: String(profile?.name || ASSISTANT_LABEL),
    status: parts.join(", ") || "All clear",
    state: avatarState({ waiting: c.waiting, failed: c.failed, moving: c.running, quiet: profile?.settings?.quiet, now }),
    needs: c.waiting > 0,
    badge: c.waiting ? { n: c.waiting, tone: "wait", word: "waiting" } : c.failed ? { n: c.failed, tone: "fail", word: "failed" } : c.asked ? { n: c.asked, tone: "ask", word: "questions" } : c.running ? { n: c.running, tone: "run", word: "running" } : null,
  };
}

// Ctrl+J (Cmd+J on a Mac) opens the assistant from a chat and goes back from it.
export function isAssistantKey(event) {
  return Boolean((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && String(event.key || "").toLowerCase() === "j");
}

// A stored way back, only when it is one of this site's chat pages.
export function backTarget(value) {
  return typeof value === "string" && /^\/chat(?:[/?#]|$)/.test(value) && !value.includes("\\") ? value : "";
}
