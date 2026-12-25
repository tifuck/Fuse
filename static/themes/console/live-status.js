// live-status presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
function formatActivityClock(secondsF) {
    const total = Math.max(1, Math.round(secondsF));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h) return `${h}h ${m}m ${s}s`;
    if (m) return `${m}m ${s}s`;
    return `${s}s`;
  }

function formatActivityElapsed(secondsF, live) {
    if (secondsF == null || (live && secondsF < 1)) return "";
    return ` for ${formatActivityClock(secondsF)}`;
  }

// The status line says one plain word for what the turn is doing, its clock,
// and the speed only while tokens arrive. Its token total is on the finished
// line (activity-groups.js ccTurnLineHtml).
const CODE_TOOLS = new Set(["run_code", "run_terminal_command", "get_command_output"]);
const AGENT_TOOLS = new Set(["spawn_subagent", "get_subagent_output"]);

function statusWord(msg, status) {
    if (status.phase === "stopping") return "Stopping";
    if (status.phase === "compacting") return "Compacting";
    if (status.phase === "asking") return "Needs you";
    if (status.current) {
      // A call made by a script is that script still running.
      const parent = status.current.parent && (Array.isArray(msg?.tools) ? msg.tools : []).find((t) => String(t?.id ?? "") === String(status.current.parent));
      const name = (parent || status.current).name;
      if (CODE_TOOLS.has(name)) return "Running code";
      if (name === "search_replace") return status.phase === "queued" ? "Queued" : "Editing";
      if (AGENT_TOOLS.has(name)) return "Waiting";
      return name === "fetch_url" || deps.isSearchTool(name) ? "Searching" : "Working";
    }
    if (status.phase === "queued") return "Queued";
    if (status.phase === "thinking") return "Thinking";
    if (status.phase === "calling" && status.tool === "search_replace") return "Preparing edit";
    if (status.phase === "writing" || status.phase === "calling") return "Writing";
    if (status.phase === "working") return "Working";
    return "Waiting";
  }

// The word changes at a pace one can read: it stays HOLD_MS, a step shorter
// than LAG_MS never shows, and the gap between two steps is no news until it
// lasts. What the user did or has to do shows, and goes, at once.
const HOLD_MS = 2000;
const LAG_MS = 400;
const WAIT_LAG_MS = 2000;
const AT_ONCE = new Set(["Needs you", "Compacting", "Queued", "Stopping"]);

function steadyWord(msg, want) {
    const now = Date.now();
    const shown = msg._consoleWord;
    if (shown && shown.word === want) {
      shown.off = 0;
      return want;
    }
    if (shown && !AT_ONCE.has(want) && !AT_ONCE.has(shown.word)) {
      shown.off ||= now;
      if (now - shown.since < HOLD_MS || now - shown.off < (want === "Waiting" ? WAIT_LAG_MS : LAG_MS)) return shown.word;
    }
    msg._consoleWord = { word: want, since: now, off: 0 };
    return want;
  }

// The streaming call's own speed, redrawn once a second, and none at all once
// no token came for STREAM_GAP_MS. The server repeats its last count while a
// tool runs, so only a count that moved says tokens arrive.
const STREAM_GAP_MS = 1000;
const STREAM_WORDS = new Set(["Thinking", "Writing", "Preparing edit"]);

function streamSpeed(msg, streaming) {
    const now = Date.now();
    const out = Math.max(0, Number(msg.streamGen) || 0);
    const ms = Math.max(0, Number(msg.streamMs) || 0);
    const seen = msg._consoleStream;
    const stream = (msg._consoleStream ||= { out, ms, movedAt: 0, drawnAt: 0, text: "" });
    if (seen && (seen.out !== out || seen.ms !== ms)) Object.assign(stream, { out, ms, movedAt: out ? now : 0 });
    if (!streaming || now - stream.movedAt >= STREAM_GAP_MS) return (stream.text = "");
    if (!stream.text || now - stream.drawnAt >= 1000) {
      stream.text = deps.ccGenSpeed(out, ms, !(Number(msg.usage?.gen_chars) > 0))?.text || "";
      stream.drawnAt = now;
    }
    return stream.text;
  }

// Seconds keep two digits and go past an hour, so the clock holds its width.
function statusClock(total) {
    const two = (n) => String(n).padStart(2, "0");
    if (total < 60) return `${total}s`;
    if (total < 3600) return `${Math.floor(total / 60)}m ${two(total % 60)}s`;
    if (total < 86400) return `${Math.floor(total / 3600)}h ${two(Math.floor(total / 60) % 60)}m`;
    return `${Math.floor(total / 86400)}d ${two(Math.floor(total / 3600) % 24)}h`;
  }

// The server's own time replaces the page's guess with each checkpoint, often
// a second lower: the clock waits for it instead of stepping back. Further
// off, the guess was wrong (the machine's clock is) and the server's stands.
function steadySeconds(msg, seconds) {
    const total = Math.max(0, Math.floor(seconds || 0));
    const back = (msg._consoleSeconds || 0) - total;
    return back > 0 && back <= 2 ? msg._consoleSeconds : (msg._consoleSeconds = total);
  }

function formatConsoleLiveStatus(msg, groups, opts) {
    const status = deps.currentActivity(msg, groups, true);
    const want = statusWord(msg, status);
    const word = steadyWord(msg, want);
    // A word held past its step (a call that just started) is not streaming.
    const speed = streamSpeed(msg, STREAM_WORDS.has(want) && STREAM_WORDS.has(word));
    return { verb: word, meta: { clock: statusClock(steadySeconds(msg, opts?.seconds ?? deps.liveElapsedSeconds(msg, true))), speed } };
  }

function syncActivityElapsed(article, msg, live) {
    const elapsedEls = article.querySelectorAll("[data-activity-elapsed]");
    if (!elapsedEls.length) return;
    const text = formatActivityElapsed(deps.liveElapsedSeconds(msg, live), live);
    elapsedEls.forEach((el) => {
      if (el.closest("[data-live-status]")) {
        FuseChatDOM.setText(el, text);
        return;
      }
      const next = el.closest("[data-activity]")?.classList.contains("is-waiting") ? "" : text;
      FuseChatDOM.setText(el, next);
    });
  }

function activitySpinSet() {
    return deps.currentRunSpin();
  }

function syncActivitySpin(article, msg, live) {
    const els = article.querySelectorAll("[data-activity-spin]");
    if (!els.length) return;
    if (!live) {
      els.forEach((el) => {
        el.replaceChildren();
        delete el.dataset.spinSet;
      });
      return;
    }
    const el = article.querySelector("[data-live-status] [data-activity-spin]") || [...els].find((node) => node.closest(".chat-activity.is-live, .chat-activity.is-waiting"));
    if (!el) return;
    deps.applySpinEl(el, activitySpinSet(msg), "live", true, msg._spinOrigin);
  }

  return { formatActivityClock, formatActivityElapsed, formatConsoleLiveStatus, syncActivityElapsed, activitySpinSet, syncActivitySpin };
}
