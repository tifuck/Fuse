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

function consoleFlow(status, msg) {
    if (!status) return "down";
    if (status.phase === "thinking" || status.phase === "writing") return "down";
    if (status.phase === "stopping" || status.phase === "error" || status.phase === "compacting") return "";
    if (status.phase === "searching" || status.phase === "reading" || status.phase === "working"
        || status.phase === "building" || status.phase === "spawning") return "up";
    if (status.current && deps.toolPresentation(status.current, true).running) return "up";
    const traces = Array.isArray(msg && msg.tools) ? msg.tools : [];
    if ((status.phase === "queued" || status.phase === "waiting") && traces.length) return "up";
    return "down";
  }

function consoleRoundKey(msg, status) {
    const traces = Array.isArray(msg && msg.tools) ? msg.tools : [];
    return `${consoleFlow(status, msg)}|${traces.length}`;
  }

function ensureConsoleRound(msg, status, meter = deps.liveMeter) {
    const key = consoleRoundKey(msg, status);
    if (msg._consoleRound && msg._consoleRound.key === key) return msg._consoleRound;
    const split = deps.usageInOut(msg && msg.usage);
    const prev = msg._consoleRound;
    const flow = consoleFlow(status, msg);
    // After a tool round the first new tokens are already on the message
    // when we notice the switch. Keep the origin snapshotted when tools began.
    const keepOrigin = prev && flow === "down" && String(prev.key).startsWith("up|");
    // The server sends its count of the streaming call only once it is not
    // zero: after a call (a new trace) the one on the message is the last
    // call's until the next call's first tokens replace it.
    const sameCall = prev && String(prev.key).split("|")[1] === key.split("|")[1];
    const meterUsed = meter && typeof meter.used === "number" ? Math.max(0, Math.round(Number(meter.used) || 0)) : 0;
    msg._consoleRound = {
      key,
      content: keepOrigin ? prev.content : (prev ? String((msg && msg.content) || "").length : 0),
      reasoning: keepOrigin ? prev.reasoning : (prev ? String((msg && msg.reasoning) || "").length : 0),
      usageOut: keepOrigin ? prev.usageOut : (prev && split ? split.out : 0),
      meterUsed: keepOrigin ? prev.meterUsed : meterUsed,
      staleOut: !prev ? null : sameCall ? prev.staleOut : msg.streamOut,
    };
    return msg._consoleRound;
  }

function formatConsoleCount(n) {
    const tokens = Math.max(0, Math.round(Number(n) || 0));
    if (tokens >= 1_000_000 || Math.round(tokens / 1000) >= 1000) return (tokens / 1_000_000).toFixed(tokens >= 10_000_000 ? 0 : 1).replace(/\.0$/, "") + "M";
    if (tokens >= 10_000) return Math.round(tokens / 1000) + "k";
    if (tokens >= 1000) return (tokens / 1000).toFixed(1).replace(/\.0$/, "") + "k";
    return String(tokens);
  }

function consoleDownTokens(msg, round) {
    const grown = deps.estimateChars(
      String((msg && msg.content) || "").slice(round.content)
      + String((msg && msg.reasoning) || "").slice(round.reasoning)
    );
    const fromServer = msg && msg.streamOut !== round.staleOut ? Math.max(0, Math.round(Number(msg.streamOut) || 0)) : 0;
    let down = Math.max(grown, fromServer);
    const split = deps.usageInOut(msg && msg.usage);
    if (split && split.out > round.usageOut) down = Math.max(down, split.out - round.usageOut);
    return down;
  }

function consoleUpTokens(msg, round, meter) {
    const fromMeter = meter && typeof meter.used === "number" ? Math.max(0, Math.round(Number(meter.used) || 0)) : 0;
    if (fromMeter && round && fromMeter > (round.meterUsed || 0)) return fromMeter - (round.meterUsed || 0);
    const traces = Array.isArray(msg && msg.tools) ? msg.tools : [];
    const last = traces[traces.length - 1];
    return last ? deps.estimateTrace(last) : 0;
  }

function ccSpinnerVerb(msg) {
    const key = String((msg && msg.id) || "");
    let hash = 0;
    for (let i = 0; i < key.length; i += 1) hash = (Math.imul(hash, 31) + key.charCodeAt(i)) | 0;
    return CC_SPINNER_VERBS[(hash >>> 0) % CC_SPINNER_VERBS.length];
  }

function ccThinkingState(msg, phase) {
    const now = Date.now();
    const clock = (msg._spinThink ||= { since: 0, flash: null, end: -1 });
    // The newest thought: its run of reasoning segments and the server's own
    // clock for it (ms on each segment), the number its transcript line shows.
    // It is live only while nothing (a call, text) has come after it.
    const segs = Array.isArray(msg.segments) ? msg.segments : [];
    let end = segs.length - 1;
    while (end >= 0 && segs[end]?.type !== "reasoning") end -= 1;
    let thoughtMs = 0;
    for (let k = end; k >= 0 && segs[k]?.type === "reasoning"; k -= 1) thoughtMs += Number(segs[k].ms) || 0;
    const live = end >= 0 && !segs.slice(end + 1).some((seg) => seg && (seg.type === "tool" || String(seg.text || "").trim()));
    if (phase === "thinking") {
      // Anchored on the live thought, never an older one before a call
      // (that started the clock at the old thought's length).
      const key = live ? end : -1;
      if (!clock.since || clock.end !== key) {
        clock.since = now - (live ? thoughtMs : 0);
        clock.end = key;
      }
      clock.flash = null;
      const ms = now - clock.since;
      return ms >= 45000 ? "deep in thought" : ms >= 30000 ? "thinking some more" : ms >= 20000 ? "thinking more"
        : ms >= 10000 ? "still thinking" : "thinking";
    }
    // Only an answer starting straight after the thought flashes its length;
    // anything else (a call, a wait) is newer activity and drops it for good.
    if (clock.since) {
      clock.flash = phase === "writing" ? { ms: clock.end === end && thoughtMs > 0 ? thoughtMs : now - clock.since, until: now + 2000 } : null;
      clock.since = 0;
    }
    if (phase !== "writing") clock.flash = null;
    if (clock.flash && now < clock.flash.until) return `thought for ${Math.max(1, Math.round(clock.flash.ms / 1000))}s`;
    clock.flash = null;
    return "";
  }

function ccSpinnerState(status) {
    let state = "";
    if (status.phase === "queued") state = "queued";
    else if (status.phase === "stopping") state = "stopping";
    else if (status.phase === "compacting") state = "compacting";
    else if (status.current) state = deps.executionState(status.current) === "cancelling" ? "cancelling"
      : deps.isSearchTool(status.current.name) ? "searching the web" : CC_SPINNER_STATES[status.current.name] || "running tool";
    else if (status.phase === "calling") state = !status.tool ? "calling tool"
      : deps.isSearchTool(status.tool) ? "searching the web" : CC_SPINNER_STATES[status.tool] || `calling ${status.tool}`;
    else if (status.phase === "waiting" || status.phase === "starting") state = "waiting";
    else if (status.phase === "working") state = "working";
    return state;
  }

// What the running call is for, in its running form ("Checking every
// connector build"): its own description, else that of the run_code whose
// code made it. Empty when the line has its own word (queued, stopping,
// cancelling, a thought).
function liveDescription(msg, status) {
    const trace = status.current;
    if (!trace || ["queued", "stopping", "thinking"].includes(status.phase) || deps.executionState(trace) === "cancelling") return "";
    let text = deps.ccFlat(trace.description || "");
    let name = trace.name;
    if (!text && trace.parent) {
      const parent = (Array.isArray(msg?.tools) ? msg.tools : []).find((t) => String(t?.id ?? "") === String(trace.parent));
      if (parent?.name === "run_code") [text, name] = [deps.ccFlat(parent.description || ""), parent.name];
    }
    if (!text) return "";
    return deps.ccRunningForm(text) ?? (name === "monitor" ? `watching ${text}` : text);
  }

function formatConsoleLiveStatus(msg, groups, opts) {
    const status = deps.currentActivity(msg, groups, true);
    const meter = opts ? opts.meter : deps.liveMeter;
    const elapsed = opts && opts.seconds != null ? opts.seconds : deps.liveElapsedSeconds(msg, true);
    const seconds = Math.max(0, Math.floor(elapsed || 0));
    const round = ensureConsoleRound(msg, status, meter);
    const flow = consoleFlow(status, msg);
    // Once shown, the clock, the token count and the speed keep their place
    // for the rest of the turn: a new round starts its count at 0 instead of
    // dropping it, so the line does not grow and shrink between rounds.
    const kept = (msg._consoleKept ||= {});
    let tokenText = "";
    if (flow) {
      const n = flow === "down" ? consoleDownTokens(msg, round) : consoleUpTokens(msg, round, meter);
      if (n || kept.tokens) tokenText = `${flow === "down" ? "↓" : "↑"} ${formatConsoleCount(n)} tokens`;
    }
    // The turn's average, kept moving: its measured calls plus the call still
    // streaming, which the server counts at the turn's own tokens per
    // character (chars/4, marked ~, until a call has calibrated it).
    const usage = (msg && msg.usage) || {};
    const liveMs = Math.max(0, Number(msg && msg.streamMs) || 0);
    const live = liveMs ? Math.max(0, Number(msg.streamGen) || 0) : 0;
    const speed = deps.ccGenSpeed((Number(usage.gen_out) || 0) + live, (Number(usage.gen_ms) || 0) + liveMs,
      usage.gen_est > 0 || (liveMs > 0 && !(Number(usage.gen_chars) > 0))) || kept.speed;
    // "thought for Ns" shows only as the answer starts (ccThinkingState).
    const state = ccThinkingState(msg, status.phase) || liveDescription(msg, status) || ccSpinnerState(status);
    // Claude Code shows the clock once there is something else to show, or
    // after 16s.
    const clock = kept.clock || tokenText || speed || seconds > 16 ? deps.ccDuration(seconds * 1000) : "";
    Object.assign(kept, { clock: Boolean(clock), tokens: kept.tokens || Boolean(tokenText), speed });
    const parts = [clock, tokenText, speed && speed.text].filter(Boolean);
    // One row: the status is the line's word (the turn's spinner verb while
    // the model only writes), so it costs no width; the counts follow it.
    const word = state ? state.charAt(0).toUpperCase() + state.slice(1) : ccSpinnerVerb(msg);
    const verb = /(…|\.\.\.)$/.test(word) || /^Thought for /.test(word) ? word : `${word}…`;
    return { verb, meta: parts.length ? `(${parts.join(", ")})` : "" };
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

const CC_SPINNER_VERBS = [
    "Accomplishing", "Actioning", "Actualizing", "Architecting", "Baking", "Beaming", "Beboppin'", "Befuddling",
    "Billowing", "Blanching", "Bloviating", "Boogieing", "Boondoggling", "Booping", "Bootstrapping", "Brewing", "Bunning",
    "Burrowing", "Calculating", "Canoodling", "Caramelizing", "Cascading", "Catapulting", "Cerebrating", "Channeling",
    "Choreographing", "Churning", "Clauding", "Coalescing", "Cogitating", "Combobulating", "Composing", "Computing",
    "Concocting", "Considering", "Contemplating", "Cooking", "Crafting", "Creating", "Crunching", "Crystallizing",
    "Cultivating", "Deciphering", "Deliberating", "Determining", "Dilly-dallying", "Discombobulating", "Doing", "Doodling",
    "Drizzling", "Ebbing", "Effecting", "Elucidating", "Embellishing", "Enchanting", "Envisioning", "Fermenting",
    "Fiddle-faddling", "Finagling", "Flambéing", "Flibbertigibbeting", "Flowing", "Flummoxing", "Fluttering", "Forging",
    "Forming", "Frolicking", "Frosting", "Gallivanting", "Galloping", "Garnishing", "Generating", "Gesticulating",
    "Germinating", "Gitifying", "Grooving", "Gusting", "Harmonizing", "Hashing", "Hatching", "Herding", "Honking",
    "Hullaballooing", "Hyperspacing", "Ideating", "Imagining", "Improvising", "Incubating", "Inferring", "Infusing",
    "Ionizing", "Jitterbugging", "Julienning", "Kerfuffling", "Kneading", "Leavening", "Levitating", "Lollygagging",
    "Manifesting", "Marinating", "Meandering", "Metamorphosing", "Misting", "Moonwalking", "Moseying", "Mulling",
    "Mustering", "Musing", "Nebulizing", "Nesting", "Newspapering", "Noodling", "Nucleating", "Onioning", "Orbiting",
    "Orchestrating", "Osmosing", "Perambulating", "Percolating", "Perusing", "Philosophizing", "Photosynthesizing",
    "Polishing", "Pollinating", "Pondering", "Pontificating", "Pouncing", "Precipitating", "Prestidigitating",
    "Processing", "Proofing", "Propagating", "Puttering", "Puzzling", "Quantumizing", "Razzle-dazzling", "Razzmatazzing",
    "Recombobulating", "Reticulating", "Roosting", "Ruminating", "Sautéing", "Scampering", "Schlepping", "Scurrying",
    "Seasoning", "Shenaniganing", "Shimmying", "Simmering", "Skedaddling", "Sketching", "Slithering", "Smooshing",
    "Sock-hopping", "Spelunking", "Spinning", "Sprouting", "Stewing", "Sublimating", "Swirling", "Swooping", "Symbioting",
    "Synthesizing", "Tempering", "Thinking", "Thundering", "Tinkering", "Tomfoolering", "Topsy-turvying", "Transfiguring",
    "Transmogrifying", "Transmuting", "Twisting", "Undulating", "Unfurling", "Unraveling", "Vibing", "Waddling",
    "Wandering", "Warping", "Whatchamacalliting", "Whirlpooling", "Whirring", "Whisking", "Wibbling", "Working",
    "Wrangling", "Zesting", "Zigzagging",
  ];

const CC_SPINNER_STATES = {
    run_terminal_command: "running command", get_command_output: "waiting for command", kill_command: "stopping command",
    read_file: "reading", grep: "searching", glob: "searching", list_dir: "listing", search_replace: "editing",
    write_file: "writing file", copy_file: "copying", fetch_url: "fetching", spawn_subagent: "running agent", get_subagent_output: "waiting for agent",
    kill_subagent: "stopping agent", list_subagents: "listing agents", monitor: "watching",
    create_artifact: "building artifact", update_artifact: "building artifact", edit_artifact: "editing artifact",
    read_artifact: "reading artifact", search_models: "finding models", run_code: "running code",
  };

  return { formatActivityClock, formatActivityElapsed, consoleFlow, consoleRoundKey, ensureConsoleRound, formatConsoleCount, consoleDownTokens, consoleUpTokens, ccSpinnerVerb, ccThinkingState, ccSpinnerState, formatConsoleLiveStatus, syncActivityElapsed, activitySpinSet, syncActivitySpin, CC_SPINNER_VERBS, CC_SPINNER_STATES };
}
