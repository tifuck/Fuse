// call-semantics presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
function consoleFreezeThoughtTimes(msg, live) {
    if (!msg._thoughtMs) msg._thoughtMs = {};
    if (!msg._thoughtClock) msg._thoughtClock = { liveKey: "", liveStart: 0 };
    const segs = Array.isArray(msg.segments) ? msg.segments : [];
    const groups = [];
    for (let i = 0; i < segs.length; i += 1) {
      if (!segs[i] || segs[i].type !== "reasoning") continue;
      let j = i;
      while (j + 1 < segs.length && segs[j + 1] && segs[j + 1].type === "reasoning") j += 1;
      groups.push({ key: "think-" + j, index: j, start: i });
      i = j;
    }
    const elapsed = (deps.liveElapsedSeconds(msg, live) || 0) * 1000;
    const last = groups[groups.length - 1];
    const liveKey = live && last && !segs.some((seg, index) => index > last.index) && !deps.SETTLED_PHASES.has(deps.runPhase(msg)) ? last.key : "";
    // The server times each thought as it streams (ms on the segment); the
    // estimates below only cover messages saved before it did.
    groups.forEach((group) => {
      if (group.key === liveKey) return;
      let sum = 0;
      for (let k = group.start; k <= group.index; k += 1) {
        if (typeof segs[k].ms !== "number") return;
        sum += segs[k].ms;
      }
      msg._thoughtMs[group.key] = Math.max(1000, sum);
    });
    const clock = msg._thoughtClock;
    if (clock.liveKey && clock.liveKey !== liveKey) {
      if (msg._thoughtMs[clock.liveKey] == null) {
        msg._thoughtMs[clock.liveKey] = Math.max(1000, elapsed - (clock.liveStart || 0));
      }
    }
    if (liveKey && clock.liveKey !== liveKey) {
      // Back-date by the thought's streamed ms, so a reload or chat switch
      // keeps its clock instead of restarting it at this paint.
      let streamed = 0;
      for (let k = last.start; k <= last.index; k += 1) streamed += Number(segs[k].ms) || 0;
      clock.liveKey = liveKey;
      clock.liveStart = Math.max(0, elapsed - streamed);
    } else if (!liveKey) {
      clock.liveKey = "";
    }
    if (!live) {
      let toolMs = 0;
      (msg.tools || []).forEach((trace) => {
        const n = Number(trace.call_duration_ms ?? trace.execution_duration_ms ?? trace.elapsed_ms ?? trace.latency_ms);
        if (Number.isFinite(n) && n > 0) toolMs += n;
      });
      const total = Number(msg.elapsedMs);
      const budget = Math.max(groups.length * 1000, (Number.isFinite(total) ? total : elapsed) - toolMs);
      const weights = groups.map((group) => {
        const seg = segs[group.index];
        return Math.max(1, String(seg && seg.text || "").length);
      });
      const sum = weights.reduce((a, b) => a + b, 0) || 1;
      let assigned = 0;
      const missing = groups.filter((group) => msg._thoughtMs[group.key] == null);
      missing.forEach((group, i) => {
        const share = i === missing.length - 1
          ? Math.max(1000, budget - assigned)
          : Math.max(1000, Math.round(budget * (weights[groups.indexOf(group)] / sum)));
        msg._thoughtMs[group.key] = share;
        assigned += share;
      });
      clock.liveKey = "";
    }
    return msg._thoughtMs;
  }

function ccVowels(word) {
    return (word.match(/[aeiou]/gi) || []).length;
  }

function ccIng(word) {
    const lower = word.toLowerCase();
    if (Object.hasOwn(deps.CC_ING, lower)) return deps.CC_ING[lower];
    if (/ie$/i.test(word)) return word.slice(0, -2) + "ying";
    if (/[^eoy]e$/i.test(word)) return word.slice(0, -1) + "ing";
    if (deps.CC_CVC.test(word) && ccVowels(word) === 1) return word + word.slice(-1) + "ing";
    if (/c$/i.test(word)) return word + "king";
    return word + "ing";
  }

function ccPast(word) {
    const lower = word.toLowerCase();
    if (Object.hasOwn(deps.CC_PAST, lower)) return deps.CC_PAST[lower];
    if (/e$/i.test(word)) return word + "d";
    if (/[^aeiou]y$/i.test(word)) return word.slice(0, -1) + "ied";
    if (deps.CC_CVC.test(word) && ccVowels(word) === 1) return word + word.slice(-1) + "ed";
    if (/c$/i.test(word)) return word + "ked";
    if (Object.hasOwn(deps.CC_ING, lower)) return deps.CC_ING[lower].slice(0, -3) + "ed";
    return word + "ed";
  }

function ccCase(source, word) {
    return /^[A-Z]/.test(source) ? word.charAt(0).toUpperCase() + word.slice(1) : word;
  }

function ccVerbLike(word) {
    if (word.length < 2 || word.length > 16 || !/^[A-Za-z]+$/.test(word) || word === word.toUpperCase()) return false;
    const lower = word.toLowerCase();
    if (deps.CC_PAST_FORMS.has(lower)) return false;
    if (Object.hasOwn(deps.CC_PAST, lower)) return true;
    if (/ing$/i.test(word) && word.length > 4) return false;
    if (/ed$/i.test(word) && !/eed$/i.test(word) && word.length > 3) return false;
    if (/s$/i.test(word) && !/(ss|us)$/i.test(word) && word.length > 3) return false;
    return /[aeiou]/i.test(word) || /y/i.test(word);
  }

function ccChain(rest, form) {
    return rest.replace(deps.CC_CHAIN.re, (...args) => {
      const match = args[0];
      const [pre, lead, comma, verb] = deps.CC_CHAIN.lookbehind ? ["", args[1], args[2], args[3]] : [args[1] || "", args[2], args[3], args[4]];
      const offset = args[deps.CC_CHAIN.lookbehind ? 4 : 5];
      return deps.CC_VERBS.has(verb) && !deps.CC_CHAIN_STOP.test(rest.slice(offset + match.length)) ? pre + (lead ?? comma ?? "") + form(verb) : match;
    });
  }

function ccInflect(text) {
    const trimmed = text.trimStart();
    const lead = text.slice(0, text.length - trimmed.length);
    const parts = /^(\S+)([\s\S]*)$/.exec(trimmed);
    if (!parts) return undefined;
    const word = parts[1];
    const rest = parts[2] || "";
    const prefixed = deps.CC_PREFIXED.exec(word);
    if (prefixed && ccVerbLike(prefixed[2])) {
      const [, prefix, stem] = prefixed;
      const whole = (prefix + stem).toLowerCase();
      if (deps.CC_PAST_FORMS.has(whole) || deps.CC_PAST_FORMS.has(stem.toLowerCase())) return undefined;
      const form = (table, fn) => prefix + "-" + ccCase(stem, Object.hasOwn(table, whole) ? table[whole].slice(prefix.length) : fn(stem));
      return { running: lead + form(deps.CC_ING, ccIng) + ccChain(rest, ccIng), done: lead + form(deps.CC_PAST, ccPast) + ccChain(rest, ccPast) };
    }
    if (!ccVerbLike(word)) return undefined;
    return { running: lead + ccCase(word, ccIng(word)) + ccChain(rest, ccIng), done: lead + ccCase(word, ccPast(word)) + ccChain(rest, ccPast) };
  }

function ccRunningForm(text) {
    const first = /^\s*(\S+)/.exec(text)?.[1];
    if (first === undefined) return undefined;
    const base = (deps.CC_PREFIXED.exec(first)?.[2] ?? first).toLowerCase();
    return deps.CC_VERBS.has(base) || Object.hasOwn(deps.CC_PAST, base) || Object.hasOwn(deps.CC_ING, base) ? ccInflect(text)?.running : undefined;
  }

function ccTimeoutText(ms) {
    return ccDuration(ms).replace(/(?: 0[smh])+$/, "");
  }

function ccDuration(ms) {
    if (ms < 60000) return ms <= 0 ? "0s" : `${Math.floor(ms / 1000)}s`;
    let d = Math.floor(ms / 86400000);
    let h = Math.floor((ms % 86400000) / 3600000);
    let m = Math.floor((ms % 3600000) / 60000);
    let s = Math.round((ms % 60000) / 1000);
    if (s === 60) { s = 0; m += 1; }
    if (m === 60) { m = 0; h += 1; }
    if (h === 24) { h = 0; d += 1; }
    if (d > 0) return `${d}d ${h}h ${m}m`;
    if (h > 0) return `${h}h ${m}m ${s}s`;
    return `${m}m ${s}s`;
  }

function ccFlat(text) {
    return String(text || "").replace(/\s+/g, " ").trim();
  }

function ccClip(text, max) {
    const chars = Array.from(String(text || ""));
    return chars.length <= max ? chars.join("") : chars.slice(0, max - 1).join("") + "…";
  }

function ccTokens(n) {
    const value = Math.max(0, Math.round(Number(n) || 0));
    return value >= 1000 ? CC_COMPACT.format(value).toLowerCase() : String(value);
  }

// tok/s: tokens generated over the time spent generating them, measured per
// model call on the server (tool runs and waits for a first token are not in
// it). Too little to measure is no number at all: the floor matches the
// server's per-call minimum (consume.GEN_MIN_S).
function ccGenSpeed(out, ms, est) {
    out = Number(out);
    ms = Number(ms);
    if (!(out >= 20 && ms >= 250)) return null;
    const rate = (out * 1000) / ms;
    const text = `${est ? "~" : ""}${rate < 10 ? rate.toFixed(1).replace(/\.0$/, "") : Math.round(rate)} tok/s`;
    const took = ms < 60000 ? `${(ms / 1000).toFixed(1).replace(/\.0$/, "")}s` : ccDuration(ms);
    const title = `${Math.round(out).toLocaleString("en-US")} tokens generated in ${took} of generation; tool runs and waiting are not counted`
      + (est ? ". Approximate: some calls hid their reasoning, so their time includes the wait for the first token" : "");
    return { text, title };
  }

function ccBytes(n) {
    const bytes = Math.max(0, Math.round(Number(n) || 0));
    const fixed = (value) => value.toFixed(1).replace(/\.0$/, "");
    const fits = (value) => Number(value.toFixed(1)) < 1024;
    if (bytes < 1024) return `${bytes} ${bytes === 1 ? "byte" : "bytes"}`;
    if (fits(bytes / 1024)) return `${fixed(bytes / 1024)} KB`;
    if (fits(bytes / 1024 / 1024)) return `${fixed(bytes / 1024 / 1024)} MB`;
    return `${fixed(bytes / 1024 ** 3)} GB`;
  }

// tail: the lines under the error are command output, so the fold keeps the
// newest output (where a traceback or test summary ends) with the error line
// under it, as a terminal prints the exit status last.
function ccErrorFold(lines, tail = false) {
    const all = lines.map((line) => String(line ?? ""));
    if (!all.length) all.push("failed");
    // A provider failure (a subagent's model call) reads like the chat's error card.
    all[0] = deps.providerErrorLine(all[0]);
    if (!/^(Error|Cancelled|Not run): /.test(all[0])) all[0] = `Error: ${all[0]}`;
    // Folded, one line: the error, and for a command its newest output line.
    const rest = all.slice(1);
    // An error line that ends in a colon introduces the lines under it: the
    // last of them is what went wrong ("regex parse error:" … "unclosed group").
    const lead = /:\s*$/.test(all[0]);
    const last = tail || lead ? ccFlat((rest.findLast((line) => line.trim()) || "").replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "")) : "";
    const html = (rows) => `<div class="chat-console-lines is-error">${rows.map((line) => `<div class="chat-console-stdout">${deps.renderAnsi(line) || " "}</div>`).join("")}</div>`;
    const said = last ? (lead ? `${all[0].replace(/\s+$/, "")} ${last}` : `${all[0]} — ${last}`) : all[0];
    // Folded, the error is its first sentence, cut short; the open prints it whole.
    const status = ccClip(ccFlat(said).replace(/^(.{12,}?[.!?])\s+\S.*$/, "$1"), 80);
    const cut = status !== ccFlat(said);
    return {
      status,
      // Opened, a command's output comes first and the error under it; an
      // error line that introduced the lines under it reads as it was.
      ...(tail || (lead && last) ? { openStatus: all[0] } : cut ? { openStatus: ccFlat(all[0]) } : {}),
      preview: "",
      full: rest.some((line) => line.trim()) ? html(rest) : cut ? html([]) : "",
      keep: true,
    };
  }

// A call the step gate held back. Its trace text is written for the model
// ("[Fuse] Not run: run_terminal_command scripts/test.sh exited 1 earlier in
// this step. … Send this call again …"); the row says only what happened and
// why: "Not run: scripts/test.sh exited 1 earlier in this step". Text of
// another shape is kept whole. "" for any other call.
function ccNotRun(trace) {
    if (trace?.kind !== "not_run") return "";
    const text = String(trace.error || "").trim();
    const said = text.match(/^\[Fuse\] Not run: (.+?) earlier in this step\./);
    if (!said) return text || "Not run";
    // The tool's own name goes when a path or command names the call.
    const cause = said[1].replace(/^[a-z]+(?:_[a-z]+)+ (?=\S.* (?:failed|was interrupted|exited -?\d+|moved to the background)\b)/, "");
    return `Not run: ${cause} earlier in this step`;
  }

const CC_COMPACT = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 });

  return { consoleFreezeThoughtTimes, ccVowels, ccIng, ccPast, ccCase, ccVerbLike, ccChain, ccInflect, ccRunningForm, ccTimeoutText, ccDuration, ccFlat, ccClip, ccTokens, ccGenSpeed, ccBytes, ccErrorFold, ccNotRun, CC_COMPACT };
}
