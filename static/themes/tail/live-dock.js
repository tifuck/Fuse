// live-dock presentation. Dependencies are live getters supplied by index.js.

// The dock's clock and token count tick several times a second, so it is not
// a live region. Screen readers hear the phase when it changes and the end.
const SPOKEN_PHASE = { thinking: "Thinking", writing: "Writing", stopping: "Stopping", queued: "Queued", searching: "Searching", compacting: "Compacting" };
let spokenPhase = "";
let spokenMsg = null;
function speakPhase(phase, msg) {
  const text = SPOKEN_PHASE[phase] || "Working";
  spokenMsg = msg;
  if (text === spokenPhase) return;
  spokenPhase = text;
  globalThis.fuseAnnounce?.(text);
}
function speakEnd() {
  if (!spokenPhase) return;
  const text = spokenMsg?.error ? "Response failed" : spokenPhase === "Stopping" || spokenMsg?.stopped ? "Stopped" : spokenMsg ? "Response finished" : "Compaction finished";
  spokenPhase = "";
  spokenMsg = null;
  globalThis.fuseAnnounce?.(text);
}

export function create(deps) {
function setLiveLabelText(el, text, meta) {
    if (!el) return;
    let verb = el.querySelector(":scope > .chat-status-verb");
    let tail = el.querySelector(":scope > .chat-status-meta");
    if (!verb || !tail) {
      verb = document.createElement("span");
      verb.className = "chat-status-verb";
      tail = document.createElement("span");
      tail.className = "chat-status-meta";
      el.replaceChildren(verb, tail);
    }
    const nextMeta = meta || "";
    if (tail.textContent !== nextMeta) {
      // " tokens" in its own span: a narrow dock drops the word, never a number.
      const parts = nextMeta.split(/( tokens)/).filter(Boolean);
      const nodes = tail.childNodes;
      // The same shape ticks in place: replacing a node restyles the transcript.
      if (parts.length === nodes.length && parts.every((part, i) => (part === " tokens") === (nodes[i].nodeType === 1))) {
        parts.forEach((part, i) => { if (nodes[i].nodeType === 3 && nodes[i].data !== part) nodes[i].data = part; });
      } else tail.replaceChildren(...parts.map((part) => {
        if (part !== " tokens") return document.createTextNode(part);
        const unit = document.createElement("span");
        unit.className = "chat-status-unit";
        unit.textContent = part;
        return unit;
      }));
    }
    const hideTail = !nextMeta;
    // Toggling hidden on every tick reflows the in-flow dock and can flip the
    // transcript extent by a rounding pixel; only touch it on a real change.
    if (tail.hidden !== hideTail) tail.hidden = hideTail;
    if (verb.textContent === text) return;
    const first = !verb.textContent;
    FuseChatDOM.setText(verb, text);
    verb.classList.remove("is-swap");
    if (first || deps.reduceMotion.matches) return;
    void verb.offsetWidth;
    verb.classList.add("is-swap");
  }

function setLivePhase(dock, phase) {
    if (dock && dock.dataset.phase !== phase) dock.dataset.phase = phase;
  }

function currentActivity(msg, groups, live) {
    const traces = Array.isArray(msg && msg.tools) ? msg.tools : [];
    const grouped = groups || deps.groupTraces(traces);
    const owner = msg?.id === deps.activeRun?.message_id ? deps.activeRun
      : typeof deps.agentRun !== "undefined" && msg?.id === deps.agentRun?.message_id ? deps.agentRun : null;
    const stopping = Boolean(live && owner && deps.runIsStopping(owner));
    let current = live && !stopping ? deps.lastCurrentTrace(grouped) : null;
    const activity = msg?.id === deps.activeRun?.message_id ? deps.activeRun?.activity : msg?._activity;
    if (activity?.phase === "model" || activity?.phase === "calling") current = null;
    else if (live && !stopping && activity?.phase === "tools" && activity.tool_id) {
      current = traces.find(trace => trace.id === activity.tool_id && trace.name !== "todo_write" && deps.toolIsCurrent(trace)) || current;
    }
    const segments = deps.assistantSegments(msg);
    const last = [...segments].reverse().find(part => part && (part.type === "tool" || String(part.text || "").trim()));
    // Ordered text after a tool is newer activity, even if that tool's child
    // is still alive or its terminal checkpoint has not arrived yet.
    if (current && !activity?.phase && Array.isArray(msg?.segments) && ["reasoning", "content"].includes(last?.type)) {
      const toolIndex = segments.findLastIndex(part => part.type === "tool" && part.id === current.id);
      if (toolIndex >= 0 && segments.lastIndexOf(last) > toolIndex) current = null;
    }
    let phase = "idle";
    let label = "";
    if (stopping) {
      phase = "stopping";
      label = "Stopping";
    } else if (live && owner && (owner === deps.activeRun ? deps.compacting : owner.compaction?.meter?.compacting)) {
      // An auto-compaction mid-turn: the history is summarized before the next request.
      phase = "compacting";
      label = "compacting";
      current = null;
    } else if (live && owner?.status === "queued") {
      phase = "queued";
      label = "Queued";
    } else if (current?.status === "queued") {
      phase = "queued";
      label = (deps.isShellExecTool(current.name) ? "queued bash" : current.name === "spawn_subagent" ? "queued task" : "queued");
    } else if (current) {
      if (deps.isSearchTool(current.name)) {
        phase = "searching";
        label = ("searching");
      } else if (current.name === "fetch_url") {
        phase = "reading";
        label = ("fetching");
      } else if (["create_artifact", "update_artifact", "edit_artifact", "read_artifact"].includes(current.name)) {
        phase = "building";
        label = ("artifact");
      } else if (current.name === "list_subagents") {
        phase = "working";
        label = ("agents");
      } else if (current.name === "search_models") {
        phase = "searching";
        label = ("models");
      } else if (current.name === "get_command_output") {
        phase = "working";
        label = ("awaiting bash");
      } else if (current.name === "kill_command") {
        phase = "working";
        label = ("killing");
      } else if (current.name === "kill_subagent") {
        phase = "working";
        label = ("killing task");
      } else if (current.name === "spawn_subagent") {
        phase = "spawning";
        label = ("task");
      } else if (current.name === "get_subagent_output") {
        phase = "waiting";
        label = ("awaiting task");
      } else if (current.name === "run_terminal_command") {
        phase = "working";
        label = ("bash");
      } else if (current.name === "monitor") {
        phase = "working";
        label = ("watch");
      } else {
        phase = "working";
        label = (deps.consoleVerb(current.name, current).toLowerCase());
      }
    } else if (live && (activity?.phase === "tools" || activity?.tool === "todo_write")) {
      phase = "working";
      label = ("working");
    } else if (live && activity?.phase === "calling") {
      // The model is writing a tool call; the stream names it before its
      // arguments finish, long before the call starts running.
      phase = "calling";
      label = activity.tool ? deps.consoleVerb(activity.tool, { name: activity.tool }).toLowerCase() : "calling";
    } else if (live) {
      if (last && last.type === "reasoning") {
        phase = "thinking";
        label = ("thinking");
      } else if (last && last.type === "content") {
        phase = "writing";
        label = ("writing");
      } else if (activity?.phase === "model" && activity.thinking) {
        // The provider marked a think that may stream no text.
        phase = "thinking";
        label = ("thinking");
      } else if (last && (last.type === "tool" || last.type === "delivery")) {
        // Delivered results, like a finished call, hand the turn back to the model.
        phase = activity?.phase === "model" ? "waiting" : "starting";
        label = activity?.phase === "model" ? (("waiting")) : (("working"));
      } else if (msg && msg.reasoning && !msg.content) {
        phase = "thinking";
        label = ("thinking");
      } else if (msg && msg.content) {
        phase = "writing";
        label = ("writing");
      } else {
        phase = "waiting";
        label = ("waiting");
      }
    } else if (msg && msg.stopped) {
      phase = "stopped";
      label = "Stopped";
    } else if (msg && msg.error) {
      phase = "error";
      label = "Failed";
    } else {
      const items = grouped.flatMap((g) => g.items);
      const total = items.length;
      const counts = deps.toolCounts(items, live || Boolean(msg?.tools_live));
      phase = "done";
      if (!total) label = msg && msg.reasoning ? "Thought" : "Worked";
      else if (counts.done === total) label = `Completed ${total} ${total === 1 ? "action" : "actions"}`;
      else label = `${total} ${total === 1 ? "action" : "actions"}, ${deps.countsLabel(counts)}`;
    }
    const tool = phase === "calling" ? String(activity.tool || "") : "";
    return { phase, label, current, tool, live: Boolean(live && !stopping), busy: Boolean(live) };
  }

function activityKind(msg, groups, live) {
    if (!live) return "";
    const status = currentActivity(msg, groups, live);
    if (status.phase === "searching") return "searching";
    if (status.phase === "reading") return "reading";
    if (status.phase === "building") return "building";
    if (status.phase === "writing") return "writing";
    if (status.phase === "thinking") return "thinking";
    if (status.phase === "calling" && status.tool === "search_replace") return "preparing-edit";
    if (status.phase === "calling") return deps.isSearchTool(status.tool) ? "searching" : "working";
    if (status.phase === "starting" || status.phase === "stopping") return "waiting";
    if (status.current) return "working";
    return "waiting";
  }

function liveDockMotionMs() {
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 260;
  }

function followLiveDockSlide() {
    if (!deps.thread || !deps.stickToBottom) return;
    if (deps.liveDockFollowFrame) cancelAnimationFrame(deps.liveDockFollowFrame);
    const until = performance.now() + liveDockMotionMs();
    const step = (now) => {
      if (deps.stickToBottom && deps.thread) deps.scrollThread();
      if (now < until) deps.liveDockFollowFrame = requestAnimationFrame(step);
      else deps.liveDockFollowFrame = 0;
    };
    deps.liveDockFollowFrame = requestAnimationFrame(step);
  }

function hideLiveDock() {
    if (!deps.liveDock) return;
    deps.liveDock.hidden = true;
    deps.liveDock.setAttribute("aria-hidden", "true");
    if (deps.liveDockSpin) {
      deps.liveDockSpin.replaceChildren();
      delete deps.liveDockSpin.dataset.spinSet;
    }
    deps.syncLatest();
    if (deps.stickToBottom) deps.snapThread?.();
  }

// Sidebar marks sit beside the "+" new-chat button, so they skip the
// plus-shaped frame.
function consoleSpinGlyph(sidebar) {
    const glyph = deps.reduceMotion.matches ? CONSOLE_SPIN_STILL : CONSOLE_SPIN_FRAMES[deps.consoleSpinFrame];
    return sidebar && glyph === "✢" ? "✳" : glyph;
  }

// The glyphs that tick: the status lines' and the "Jump to latest" pill's
// while shown, and every shown run spinner's, each kept as setConsoleSpin
// fills its slot.
function spinTicks(mark) {
    const slot = mark.parentElement;
    if (!mark.isConnected || !slot || slot.hidden) return false;
    if (WIDE.matches && slot.matches(UNSHOWN_SPIN)) return false;
    const dock = [[deps.liveDock, deps.liveDockSpin], [deps.agentLiveDock, deps.agentLiveSpin], [deps.latestPill, deps.latestSpin]]
      .find(([, spin]) => spin === slot)?.[0];
    return dock ? !dock.hidden : "runSpin" in slot.dataset;
  }

function consoleSpinMarks() {
    const marks = [];
    for (const mark of spinMarks) {
      if (!mark.isConnected) spinMarks.delete(mark);
      else if (spinTicks(mark)) marks.push(mark);
    }
    return marks;
  }

function stopConsoleSpin() {
    if (deps.consoleSpinTimer) {
      window.clearInterval(deps.consoleSpinTimer);
      deps.consoleSpinTimer = 0;
    }
  }

function setConsoleSpin(el) {
    if (!el) return;
    let mark = el.querySelector(":scope > .chat-console-spin");
    if (el.dataset.spinSet !== "console-glyph" || !mark) {
      el.dataset.spinSet = "console-glyph";
      mark = document.createElement("span");
      mark.className = "chat-console-spin";
      mark.setAttribute("aria-hidden", "true");
      mark.textContent = consoleSpinGlyph("runSpin" in el.dataset);
      el.replaceChildren(mark);
    }
    if (!spinMarks.has(mark)) {
      spinMarks.forEach((old) => { if (!old.isConnected) spinMarks.delete(old); });
      spinMarks.add(mark);
    }
    if (deps.consoleSpinTimer || deps.reduceMotion.matches || !spinTicks(mark)) return;
    deps.consoleSpinTimer = window.setInterval(() => {
      const marks = consoleSpinMarks();
      if (!marks.length) {
        stopConsoleSpin();
        return;
      }
      if (document.hidden) return;
      deps.consoleSpinFrame = (deps.consoleSpinFrame + 1) % CONSOLE_SPIN_FRAMES.length;
      marks.forEach((spin) => {
        FuseChatDOM.setText(spin, consoleSpinGlyph("runSpin" in spin.parentElement.dataset));
      });
    }, 110);
  }

// The turn's highest machine load, for its done line (activity-groups.js).
// shortcut: kept on the message in this page only, so a reload loses it;
// store it with the turn if it should outlive the page.
function keepHostPeak(msg) {
    const card = document.querySelector("[data-chat] [data-host-stats]:not([hidden])");
    if (!card || !card.dataset.cpu) return;
    const peak = (msg._hostPeak ||= { cpu: 0, ram: 0, cpuTone: "", ramTone: "" });
    for (const key of ["cpu", "ram"]) {
      const value = Number(card.dataset[key]) || 0;
      if (value < peak[key]) continue;
      peak[key] = value;
      peak[key + "Tone"] = card.querySelector(`[data-hs-${key}]`)?.style.color || "";
    }
  }

function syncLiveDock() {
    deps.scheduleTodoSync();
    if (!deps.liveDock) return;
    // A hidden log is a transcript being replaced (a thread switch): the line
    // takes the opened thread's state at once. The slide in and the delayed
    // hide are for a run starting or ending in view; on a switch they left the
    // last thread's line under the new transcript for a beat, then dropped it.
    const instant = deps.log.hidden;
    const live = Boolean(deps.streaming || (deps.runIsActive(deps.activeRun) && deps.runIsStopping(deps.activeRun)));
    const msg = live ? deps.activeAssistant() : null;
    // Keep the compaction and its Cancel action visible even as the run stops.
    const compacting = deps.compacting;
    const on = Boolean(!compacting && live && msg && msg.role === "assistant");
    // A send says so on this same line, so its acceptance changes only the word.
    const sending = Boolean(!on && !compacting && deps.pendingSend);
    if (on || compacting || sending) {
      if (deps.liveDockHideTimer) {
        clearTimeout(deps.liveDockHideTimer);
        deps.liveDockHideTimer = 0;
      }
      const wasShown = !deps.liveDock.hidden && deps.liveDock.getAttribute("aria-hidden") === "false";
      deps.liveDock.hidden = false;
      // A line just shown starts with its word; only a change rolls over.
      if (!wasShown) deps.liveDockLabel?.replaceChildren();
      if (deps.liveDock.getAttribute("aria-hidden") !== "false") deps.liveDock.setAttribute("aria-hidden", "false");
      if (on) {
        const groups = deps.groupTraces(Array.isArray(msg.tools) ? msg.tools : []);
        const status = currentActivity(msg, groups, true);
        setLivePhase(deps.liveDock, status.phase);
        speakPhase(status.phase, msg);
        const line = deps.formatConsoleLiveStatus(msg, groups);
        setLiveLabelText(deps.liveDockLabel, line.verb, line.meta);
        keepHostPeak(msg);
      } else if (sending) {
        setLivePhase(deps.liveDock, "waiting");
        setLiveLabelText(deps.liveDockLabel, "Sending…", "");
      } else {
        setLivePhase(deps.liveDock, "compacting");
        speakPhase("compacting", null);
        setLiveLabelText(deps.liveDockLabel, "Compacting…", "");
      }
      if ((deps.liveDockSpin)) setConsoleSpin(deps.liveDockSpin);
      else if (deps.liveDockSpin) deps.applySpinEl(deps.liveDockSpin, deps.activitySpinSet(msg), "dock", true, msg._spinOrigin);
      if (instant) {
        if (deps.liveDockShowFrame) cancelAnimationFrame(deps.liveDockShowFrame);
        deps.liveDockShowFrame = 0;
        deps.root.classList.add("is-live-dock");
      } else if (!deps.root.classList.contains("is-live-dock") && !deps.liveDockShowFrame) {
        deps.liveDockShowFrame = requestAnimationFrame(() => {
          deps.liveDockShowFrame = 0;
          if (!deps.runIsActive(deps.activeRun) && !deps.compacting && !deps.pendingSend) return;
          deps.root.classList.add("is-live-dock");
          followLiveDockSlide();
        });
      }
      // "Jump to latest" hands its spinner to this line once it shows. After
      // that it is not measured here, right after the transcript and this line
      // were written (a forced layout every frame): the thread's
      // ResizeObserver measures it after layout whenever either changes size.
      if (!wasShown) deps.syncLatest();
      return;
    }
    // A slide-in still waiting for its frame must not show the line now gone.
    if (deps.liveDockShowFrame) {
      cancelAnimationFrame(deps.liveDockShowFrame);
      deps.liveDockShowFrame = 0;
    }
    if (!deps.root.classList.contains("is-live-dock") && deps.liveDock.hidden) return;
    if (instant) {
      clearTimeout(deps.liveDockHideTimer);
      deps.liveDockHideTimer = 0;
      spokenPhase = "";
      spokenMsg = null;
      deps.root.classList.remove("is-live-dock");
      hideLiveDock();
      return;
    }
    if (deps.liveDockHideTimer) return;
    speakEnd();
    deps.root.classList.remove("is-live-dock");
    followLiveDockSlide();
    deps.liveDock.setAttribute("aria-hidden", "true");
    deps.syncLatest();
    const wait = liveDockMotionMs();
    if (!wait) {
      hideLiveDock();
      return;
    }
    deps.liveDockHideTimer = setTimeout(() => {
      deps.liveDockHideTimer = 0;
      if ((!deps.runIsActive(deps.activeRun) || !deps.activeAssistant()) && !deps.compacting && !deps.pendingSend) hideLiveDock();
    }, wait);
  }

function activityLabel(msg, groups, live) {
    return currentActivity(msg, groups, live).label;
  }

const CONSOLE_SPIN_FRAMES = ["·", "✢", "✳", "✶", "✻", "✽", "✻", "✶", "✳", "✢"];

const CONSOLE_SPIN_STILL = "✻";

// Slots this view is not showing now (styles/base/chat-history.css): the
// sidebar's, while it is collapsed on a wide screen and not peeking. The
// runtime's run-spin clock offers them again (setConsoleSpin) once shown.
const UNSHOWN_SPIN = ".chat.history-collapsed:not(.history-peek, .history-peek-leave) .chat-history [data-run-spin]";
const WIDE = window.matchMedia("(min-width: 801px)");
const spinMarks = new Set();

  return { setLiveLabelText, setLivePhase, currentActivity, activityKind, liveDockMotionMs, followLiveDockSlide, hideLiveDock, consoleSpinGlyph, consoleSpinMarks, stopConsoleSpin, setConsoleSpin, syncLiveDock, activityLabel, CONSOLE_SPIN_FRAMES, CONSOLE_SPIN_STILL };
}
