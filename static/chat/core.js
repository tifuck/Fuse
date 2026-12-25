// Shared helpers: formatting plus run predicates over S. No factories.
import { S } from './state.js';
import { runIsActive } from './traces/semantics.js';

// Packed snapshots (?pack=1) carry each text/reasoning segment's length in
// place of a second copy of its text; slice it back out of the message.
// This page is in front of its user: visible, and its window focused (a
// visible window behind another app is not being read).
function pageActive() {
  return globalThis.document?.visibilityState === "visible" && document.hasFocus();
}

function untimed(segment) {
  if (!segment || typeof segment !== "object" || !("ms" in segment)) return segment;
  const { ms, ...rest } = segment;
  return rest;
}

// What stands between two facts on one line: Console prints a slash (or what
// the line needs there instead), the other views a middle dot.
function sep(slash = " / ") {
  return globalThis.document?.documentElement?.dataset?.chatView === "console" ? slash : " · ";
}

function escapeHtml(value) {
  return String(value || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function safeUrl(raw) {
  const url = String(raw || "").trim();
  if (/^https?:\/\//i.test(url) || /^mailto:/i.test(url)) return url;
  if (/^\/a\/[A-Za-z0-9_-]+(?:\/(?:content|download))?$/.test(url)) return url;
  if (url === "/artifacts") return url;
  return "";
}

// Shows `text` in a content block: paced while its message is streaming
// (`writing`), whole otherwise.


// Markdown code as the server reads it (in_md_code, app/chat_generation/parsing.py):
// fences close on a line of at least as many of the opening character.
const MD_CODE = /^[ \t]{0,3}(`{3,})(?!`)[^\n]*(?:\n|(?![\s\S]))[\s\S]*?(?:^[ \t]{0,3}\1`*[ \t]*(?=\n|$)|(?![\s\S]))|^[ \t]{0,3}(~{3,})(?!~)[^\n]*(?:\n|(?![\s\S]))[\s\S]*?(?:^[ \t]{0,3}\2~*[ \t]*(?=\n|$)|(?![\s\S]))|(?<!`)(`+)(?!`)[^\n]+?(?<!`)\3(?!`)/gm;

// Whether text[at] sits in markdown code; null while an inline span opened
// before it on its (last) line may still close.
function inMdCode(text, at) {
  const spans = [...text.matchAll(MD_CODE)].map((m) => [m.index, m.index + m[0].length]);
  if (spans.some(([lo, hi]) => lo <= at && at < hi)) return true;
  if (text.includes("\n", at)) return false;
  const line = Math.max(text.lastIndexOf("\n", at - 1) + 1, ...spans.filter(([, hi]) => hi <= at).map(([, hi]) => hi));
  return text.slice(line, at).includes("`") ? null : false;
}

// Think tags as the server splits them (app/chat_output.py): an opener before
// any visible text opens a thought; a closer outside code ends one (or is
// dropped outside one); every other tag stays as written. A closer that code
// may still swallow stays text until the next delta settles it.
function splitThink(text) {
  const re = /<\/?(?:think|thinking|thought|reasoning)>/gi;
  let reasoning = "";
  let content = "";
  let inThink = false;
  let from = 0;
  let i = 0;
  let match;
  while ((match = re.exec(text))) {
    const chunk = text.slice(i, match.index);
    const closing = match[0][1] === "/";
    let toggles;
    if (!closing) toggles = !inThink && !(content + chunk).trim();
    else {
      const head = inThink ? reasoning.slice(from) : content;
      toggles = inMdCode(head + text.slice(i), head.length + match.index - i) === false;
    }
    if (!toggles) continue;
    if (inThink) reasoning += chunk;
    else content += chunk;
    inThink = !closing;
    from = reasoning.length;
    i = match.index + match[0].length;
  }
  const tail = text.slice(i);
  if (inThink) reasoning += tail;
  else content += tail;
  return { reasoning, content, inThink };
}

function deltaParts(obj) {
  if (!obj || typeof obj !== "object") return {};
  if (obj.error) {
    const err = obj.error;
    return { error: typeof err === "string" ? err : err.message || "Upstream error" };
  }
  const choice = (obj.choices || [])[0] || {};
  const delta = choice.delta || {};
  const message = choice.message || {};
  let content = "";
  let reasoning = "";
  const take = (value) => {
    if (typeof value === "string") return value;
    if (Array.isArray(value)) {
      return value
        .map((part) => (typeof part === "string" ? part : part && (part.text || part.content) || ""))
        .join("");
    }
    if (value && typeof value === "object") {
      if (typeof value.content === "string") return value.content;
      if (typeof value.text === "string") return value.text;
      if (typeof value.summary === "string") return value.summary;
    }
    return "";
  };
  content = take(delta.content) || (choice.delta ? "" : take(message.content));
  // Some providers send the same text under two keys: the first one set is the reasoning.
  for (const key of ["reasoning_content", "reasoning", "thinking", "reasoning_text"]) {
    reasoning = take(delta[key]) || take(message[key]) || take(obj[key]);
    if (reasoning) break;
  }
  return {
    content,
    reasoning,
    finish: choice.finish_reason,
    usage: obj.usage && typeof obj.usage === "object" ? obj.usage : null,
  };
}

function formatTurnDuration(ms) {
  const n = Math.max(0, Math.round(Number(ms) || 0));
  if (n < 10_000) {
    const sec = n / 1000;
    const digits = n < 1000 || (n < 10_000 && n % 1000) ? 1 : 0;
    return sec.toFixed(digits).replace(/\.0$/, "") + "s";
  }
  const total = Math.max(1, Math.round(n / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h) {
    if (m && s) return `${h}h ${m}m ${s}s`;
    if (m) return `${h}h ${m}m`;
    if (s) return `${h}h ${s}s`;
    return `${h}h`;
  }
  if (m) return s ? `${m}m ${s}s` : `${m}m`;
  return `${s}s`;
}

function usageInOut(usage) {
  if (!usage || typeof usage !== "object") return null;
  const inRaw = usage.prompt_tokens ?? usage.input_tokens;
  const outRaw = usage.output_tokens ?? usage.completion_tokens;
  if (inRaw == null && outRaw == null) return null;
  const inn = Math.max(0, Math.round(Number(inRaw) || 0));
  const out = Math.max(0, Math.round(Number(outRaw) || 0));
  if (!inn && !out) return null;
  return { inn, out };
}

function formatTokens(value) {
  const n = Math.max(0, Math.round(Number(value) || 0));
  if (n >= 1_000_000 || Math.round(n / 1000) >= 1000) return (n / 1_000_000).toFixed(n >= 10_000_000 ? 0 : 1).replace(/\.0$/, "") + "M";
  if (n >= 10_000) return Math.round(n / 1000) + "k";
  if (n >= 1000) return (n / 1000).toFixed(1).replace(/\.0$/, "") + "k";
  return String(n);
}

// A reply's model by the name the picker lists it under; its id once unlisted.
function modelName(id) {
  return S.modelsById?.get(id)?.name || String(id || "");
}

function formatTurnMeta(msg) {
  const bits = [];
  {
    const split = usageInOut(msg && msg.usage);
    if (split && split.out) {
      const fmt = new Intl.NumberFormat();
      bits.push({
        text: formatTokens(split.out) + " tok",
        title: fmt.format(split.out) + " output tokens this reply",
      });
    }
  }
  if (msg && msg.elapsedMs != null) {
    const text = formatTurnDuration(msg.elapsedMs);
    bits.push({ text, title: text + " elapsed" });
  }
  return bits;
}

function runIsStopping(run) {
  return Boolean(run && (run.cancel_requested || (S.stoppingRunId && run.id === S.stoppingRunId)));
}

function messageRunLive(msg) {
  return Boolean(runIsActive(S.activeRun) && msg?.id === S.activeRun.message_id);
}

function humanMs(ms) {
  const n = Number(ms);
  if (!Number.isFinite(n) || n < 0) return "";
  const rounded = Math.round(n);
  if (rounded < 1000) return `${rounded}ms`;
  const tenths = Math.round(rounded / 100) / 10;
  if (tenths < 10) return `${tenths.toFixed(1)}s`;
  const secs = Math.round(rounded / 1000);
  if (secs < 60) return `${secs}s`;
  return formatTurnDuration(n);
}

// One element built from theme markup (the runtime never writes theme DOM itself).
function fromHtml(html) {
  const tpl = document.createElement("template");
  tpl.innerHTML = String(html).trim();
  return tpl.content.firstElementChild;
}

export { deltaParts, escapeHtml, fromHtml, formatTokens, formatTurnDuration, formatTurnMeta, humanMs, messageRunLive, modelName, pageActive, runIsStopping, safeUrl, sep, splitThink, untimed, usageInOut };
