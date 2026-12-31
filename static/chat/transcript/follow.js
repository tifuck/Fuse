// Scroll capture, follow/pause, snap, restore, and the reader input that
// moves a transcript (the main one, a subagent's) between following its end
// and staying where the reader put it.
import { S } from '../state.js';

let threadFollowFrame = 0;

let threadFollowThread = null;

// The transcript a row was opened in while it followed its end, and so
// stopped following (see disclosureFollow): which ("main" or "agent"), the
// chat or subagent it showed, and the rows open since.
let held = null;

// Within this many pixels of its end, a transcript is at its end.
const AT_END = 8;

// Scroll events until the next frame are the runtime's own (key: "ignoreScroll"
// or "agentIgnoreScroll"). Counted, so overlapping holds never end one
// another early.
export function muteScroll(key) {
  S[key] += 1;
  requestAnimationFrame(() => { S[key] = Math.max(0, S[key] - 1); });
}

// A transcript's reader input. Only the reader moving the view up stops
// following: the wheel, a finger, the keys, the scrollbar, or the page moving
// it for them (find, focus, a jump to a row). Content shrinking under a view
// at its end, or the runtime placing the view, never does. The reader
// scrolling into the end follows again, as does a step down that reaches it;
// the runtime placing the view there (a row folding open upward) does not.
// ctl:
// following(), pause(), resume(), ignore(), inner(target, dy), scrolled(), and
// `last`, where the view was last seen or put.
export function bindFollow(box, ctl) {
  const gap = () => box.scrollHeight - box.scrollTop - box.clientHeight;
  // A chat shorter than its view has nothing above to scroll to.
  const up = () => { if (ctl.following() && box.scrollTop > 0) ctl.pause(); };
  const down = (px) => { if (!ctl.following() && gap() - px <= AT_END) ctl.resume(); };
  let grabbed = false;
  let touchY = null;
  let touchMoved = false;
  // A scroll before this is the reader's: a wheel's or a key's eased scroll,
  // a flick's momentum after the finger lifts.
  let readerUntil = 0;
  const reading = (ms) => { readerUntil = Math.max(readerUntil, performance.now() + ms); };
  // A row opened in place (disclosureFollow): what scrolls next is not the reader's.
  box._followCalm = () => { readerUntil = 0; };
  box.addEventListener("wheel", (event) => {
    // Pinch/ctrl-zoom and sideways swipes are not a request to stop following.
    if (event.ctrlKey || Math.abs(event.deltaX) > Math.abs(event.deltaY) || ctl.inner(event.target, event.deltaY)) return;
    const px = event.deltaY * (event.deltaMode === 1 ? 40 : event.deltaMode === 2 ? box.clientHeight : 1);
    reading(400);
    if (px < 0) up();
    else if (px > 0) down(px);
  }, { passive: true });
  // The scrollbar sits outside the content box; the middle button drags the view.
  box.addEventListener("pointerdown", (event) => {
    grabbed = event.button === 1 || (event.target === box && event.offsetX >= box.clientWidth);
  }, { passive: true });
  ["pointerup", "pointercancel"].forEach((type) => box.ownerDocument.addEventListener(type, () => { grabbed = false; }, { passive: true }));
  // A tap is not reading; a drag is, and so is the momentum after it lifts.
  box.addEventListener("touchstart", (event) => { touchY = event.touches[0]?.clientY ?? null; touchMoved = false; }, { passive: true });
  box.addEventListener("touchend", () => { if (touchMoved) reading(1500); }, { passive: true });
  box.addEventListener("touchmove", (event) => {
    const y = event.touches[0]?.clientY;
    if (y == null || touchY == null) { touchY = y ?? null; return; }
    if (ctl.inner(event.target, touchY - y)) { touchY = y; return; }
    // Measured from the last decision: a slow drag reports sub-pixel steps.
    if (Math.abs(y - touchY) <= 1) return;
    touchMoved = true;
    reading(1500);
    if (y > touchY) up();
    else down(0);
    touchY = y;
  }, { passive: true });
  box.addEventListener("keydown", (event) => {
    if (event.target.closest?.("input, textarea, select, [contenteditable]")) return;
    // Space on a control presses it.
    const space = event.key === " " && !event.target.closest?.("button, a, summary, [role='button']");
    if (space || ["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End"].includes(event.key)) reading(600);
    if (["ArrowUp", "PageUp", "Home"].includes(event.key) || (space && event.shiftKey)) up();
    else if (event.key === "End") down(Infinity);
    else if (event.key === "PageDown" || space) down(box.clientHeight * 0.85);
    else if (event.key === "ArrowDown") down(40);
  });
  box.addEventListener("scroll", () => {
    const top = box.scrollTop;
    if (!ctl.ignore()) {
      // Up, and not just clamped to an end that came closer.
      if (ctl.following()) { if (top < ctl.last - 1 && (grabbed || gap() > AT_END)) ctl.pause(); }
      else if (grabbed || performance.now() < readerUntil) {
        if (top >= ctl.last - 0.5 && gap() <= AT_END) ctl.resume();
        // The reader moved a held view: a row folded later leaves it there.
        else if (held && Math.abs(top - ctl.last) >= 1) ctl.pause();
      }
    }
    ctl.last = top;
    ctl.scrolled();
  }, { passive: true });
}

export function createFollow(ctx) {
  const { agents, ui } = ctx;
    function restoreThreadScroll(wasAtBottom, savedTop) {
    if (!S.thread) return;
    S.ignoreScroll += 1;
    if (wasAtBottom) {
      S.stickToBottom = true;
      snapThread();
    } else {
      S.thread.scrollTop = savedTop;
    }
    syncLatest();
    window.requestAnimationFrame(() => {
      if (S.stickToBottom) snapThread();
      S.ignoreScroll = Math.max(0, S.ignoreScroll - 1);
      syncLatest();
    });
  }

    function nearBottom() {
    const gap = S.thread.scrollHeight - S.thread.scrollTop - S.thread.clientHeight;
    return gap < 96;
  }

    // threadId: whose transcript the log shows. A chat created in this page
    // keeps the unsent chat's log id until its next full paint; a caller that
    // knows the log is the current chat's (boot.js, leaving the page) says so.
    // skip: children about to be replaced. The first line on screen holds the
    // place unless it is one of them; then what follows it does, so what they
    // become grows into the scrollback instead of pushing the reading down.
    function captureThreadViewport(threadId = S.log._threadId === undefined ? S.currentId : S.log._threadId, skip = null) {
    // Another thread's reading position is never restored (see
    // restoreThreadViewport), so do not force a layout to measure it.
    if (threadId !== S.currentId) return { threadId, top: S.lastThreadScrollTop || 0, following: S.stickToBottom };
    const edge = S.thread.getBoundingClientRect().top;
    const rows = S.log.children;
    // Hidden turns have no geometry. Probe the next visible one and keep
    // the original midpoint as the upper bound when it crosses the edge.
    let lo = 0, hi = rows.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      let i = mid;
      while (i < hi && rows[i].hidden) i++;
      if (i === hi || rows[i].getBoundingClientRect().bottom > edge) hi = mid;
      else lo = i + 1;
    }
    while (lo < rows.length && (rows[lo].hidden || skip?.has(rows[lo]))) lo++;
    const anchor = rows[lo];
    return { threadId, top: S.thread.scrollTop, following: S.stickToBottom,
      anchorId: anchor?.dataset.messageId, offset: anchor ? anchor.getBoundingClientRect().top - edge : 0 };
  }

    function restoreThreadViewport(saved) {
    if (!saved || saved.threadId !== S.currentId) return;
    const anchor = saved.anchorId && [...S.log.children].find(el => el.dataset.messageId === saved.anchorId && !el.hidden);
    // Restore the reading anchor synchronously, before a follow animation can
    // start. Never animate from the temporary zero caused by replacing nodes.
    // A view already in place is not written: a write ends the reader's
    // smooth scroll in progress.
    const target = Math.max(0, anchor ? S.thread.scrollTop + anchor.getBoundingClientRect().top - S.thread.getBoundingClientRect().top - saved.offset : saved.top);
    if (Math.abs(target - S.thread.scrollTop) >= 1) S.thread.scrollTop = target;
    S.lastThreadScrollTop = S.thread.scrollTop;
    if (saved.following && S.stickToBottom) scrollThread();
    else syncLatest();
  }

    // The scroll gap at which the running reply's status line slips out of
  // view: its spinner's middle (or its text's, in a view without one)
  // reaches the composer laid over the transcript, or the transcript's
  // bottom edge where the composer sits below it. Never the whole line: its
  // padding holds the room under the composer. Null while no status line is
  // showing.
  function liveStatusEdge(gap) {
    if (!S.liveDock || S.liveDock.hidden || S.liveDock.getAttribute("aria-hidden") === "true") return null;
    const mark = (S.liveDockSpin?.getClientRects().length ? S.liveDockSpin : S.liveDock.querySelector("[data-dock-status]") || S.liveDock).getBoundingClientRect();
    const view = S.thread.getBoundingClientRect();
    const dockTop = S.form ? S.form.getBoundingClientRect().top : view.bottom;
    return gap - (mark.top + mark.height / 2 - Math.min(view.bottom, dockTop));
  }

    function syncLatestSpin(live) {
    S.latestPill.classList.toggle("is-live", live);
    if (!S.latestSpin) return;
    if (!live) {
      if (S.latestSpin.firstChild) S.latestSpin.replaceChildren();
      delete S.latestSpin.dataset.spinSet;
    } else ui.setConsoleSpin(S.latestSpin);
  }

    function syncLatest() {
    if (!S.latestPill) return;
    // A reader who nudged up a line is still at the end; the pill waits until
    // they are genuinely away (or output piles up below), and once shown it
    // holds until they are back near the bottom, so it never flickers at the
    // threshold. While a reply runs, its status line ends the transcript and
    // the pill takes over its spinner the moment that line scrolls out of
    // view, handing it back once the line is visible again.
    const gap = S.thread.scrollHeight - S.thread.scrollTop - S.thread.clientHeight;
    const edge = liveStatusEdge(gap);
    const away = edge == null ? Math.max(160, S.thread.clientHeight * 0.35) : edge;
    const back = edge == null ? 48 : edge - 8;
    const hide = !S.messages.length || gap <= 1 || (S.stickToBottom && nearBottom()) || gap < (S.latestPill.hidden ? away : back);
    if (hide) {
      if (!S.latestPill.hidden) S.latestPill.hidden = true;
      syncLatestSpin(false);
      return;
    }
    syncLatestSpin(edge != null);
    if (S.latestPill.hidden) S.latestPill.hidden = false;
  }

    function threadFollowTarget() {
    return Math.max(0, S.thread.scrollHeight - S.thread.clientHeight);
  }

    function snapThread() {
    if (!S.thread || !S.stickToBottom) return;
    const target = threadFollowTarget();
    // Tolerate a rounding pixel: fractional console geometry can flip the
    // integer scrollHeight by 1px, and correcting that flip makes the whole
    // viewport oscillate a pixel; real growth is a line or more.
    if (Math.abs(target - S.thread.scrollTop) > 1) S.thread.scrollTop = target;
    S.lastThreadScrollTop = S.thread.scrollTop;
    syncLatest();
  }

    function pauseThreadFollow() {
    S.stickToBottom = false;
    if (held?.which === "main") held = null;
    if (threadFollowFrame) cancelAnimationFrame(threadFollowFrame);
    if (S.liveDockFollowFrame) cancelAnimationFrame(S.liveDockFollowFrame);
    threadFollowFrame = S.liveDockFollowFrame = 0;
    S.lastThreadScrollTop = S.thread.scrollTop;
    syncLatest();
  }

    // The reader came back to the end: follow it, gliding the last stretch.
    function resumeThreadFollow() {
    if (held?.which === "main") held = null;
    S.stickToBottom = true;
    scrollThread(true);
  }

    function pauseAgentFollow() {
    S.agentStick = false;
    if (held?.which === "agent") held = null;
    if (S.agentFollowFrame) cancelAnimationFrame(S.agentFollowFrame);
    S.agentFollowFrame = 0;
  }

    // A row opened in a transcript that follows its end holds the view where
    // it is, so the row does not scroll away under new output. Once every row
    // opened since is folded again, and the reader has not scrolled, the
    // transcript follows its end again: folding a call inside an open one does
    // not take the view away from the rest.
    function disclosureFollow(el, open) {
    const which = el?.closest?.("[data-agent-log]") ? "agent" : "main";
    const following = which === "agent" ? S.agentStick : S.stickToBottom;
    const view = which === "agent" ? S.agentViewId : S.currentId;
    if (open) {
      if (!following) {
        if (held?.which === which && held.view === view) held.rows.add(el);
        return;
      }
      if (which === "agent") pauseAgentFollow();
      else pauseThreadFollow();
      (which === "agent" ? S.agentLogEl : S.thread)?._followCalm?.();
      held = { which, view, rows: new Set([el]) };
    } else if (held?.which === which) {
      const same = held.view === view;
      held.rows.forEach((row) => {
        if (row === el || row.isConnected === false || el.contains?.(row)) held.rows.delete(row);
      });
      if (same && held.rows.size) return;
      held = null;
      if (following || !same) return;
      if (which === "agent") agents.restoreAgentScroll(true, 0);
      else resumeThreadFollow();
    }
  }

    // A theme placing a transcript itself (a fold's motion): not the reader's
    // scroll, so following neither pauses nor resumes.
    function pinScrollTop(box, top) {
    if (!box) return;
    muteScroll(box === S.agentLogEl ? "agentIgnoreScroll" : "ignoreScroll");
    box.scrollTop = top;
    if (box === S.thread) S.lastThreadScrollTop = box.scrollTop;
    else if (box === S.agentLogEl) S.agentLastScrollTop = box.scrollTop;
  }

    // Following the bottom is pinning, not scrolling: the content grows and the
  // viewport moves with it in the same frame, so the newest text and the status
  // line hold one screen position while text fills in above them. An eased
  // follow (the old behavior) let each chunk land below the view first and
  // glide up a few frames later, which read as text popping in under the
  // composer. Only a return to the end glides (Jump to latest, the reader
  // scrolling back), tracking the end as it grows.
  function scrollThread(glide = false) {
    const entering = threadFollowThread !== S.currentId;
    threadFollowThread = S.currentId;
    if (!S.stickToBottom) {
      syncLatest();
      return;
    }
    const target = threadFollowTarget();
    const gap = target - S.thread.scrollTop;
    if (entering || !glide || S.reduceMotion.matches || Math.abs(gap) <= 1) {
      if (threadFollowFrame) {
        cancelAnimationFrame(threadFollowFrame);
        threadFollowFrame = 0;
      }
      snapThread();
      return;
    }
    if (threadFollowFrame) return;
    let lastTime = performance.now();
    const step = now => {
      if (!S.stickToBottom) { threadFollowFrame = 0; return; }
      const next = threadFollowTarget();
      const remain = next - S.thread.scrollTop;
      if (S.reduceMotion.matches || Math.abs(remain) <= 1) {
        threadFollowFrame = 0;
        snapThread();
        return;
      }
      const dt = Math.min(48, Math.max(8, now - lastTime));
      lastTime = now;
      S.thread.scrollTop += Math.sign(remain) * Math.max(1, Math.abs(remain) * (1 - Math.exp(-dt / 48)));
      S.lastThreadScrollTop = S.thread.scrollTop;
      threadFollowFrame = requestAnimationFrame(step);
    };
    threadFollowFrame = requestAnimationFrame(step);
    syncLatest();
  }

  return {
    bindFollow,
    captureThreadViewport,
    disclosureFollow,
    nearBottom,
    pauseAgentFollow,
    pauseThreadFollow,
    pinScrollTop,
    restoreThreadScroll,
    restoreThreadViewport,
    resumeThreadFollow,
    scrollThread,
    snapThread,
    syncLatest,
    threadFollowTarget,
    get threadFollowFrame() { return threadFollowFrame; },
  };
}

export { threadFollowFrame };
