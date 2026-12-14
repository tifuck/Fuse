// fold-motion: a burst, a thought or a call's tree opens and folds under its
// own line. The line holds its place on screen (anchor: the head) and what is
// under it moves; a fold toggled again mid-motion turns back from where it is
// drawn, in the share of the time its remaining distance needs.
// Dependencies are live getters supplied by index.js.
export function create(deps) {
const DURATION = 160;
const EASING = "cubic-bezier(0.2, 0, 0, 1)";

// The transcript, agent log or pane body that scrolls the row.
function scrollerOf(el) {
    for (let node = el.parentElement; node; node = node.parentElement) {
      if (/^(auto|scroll)$/.test(getComputedStyle(node).overflowY)) return node;
    }
    return null;
  }

// part: what appears and goes. apply: sets the open or folded state (at
// once when opening, once shrunk when folding); settle:
// what waits until a fold has stopped moving. A folding part stays drawn
// until its motion ends, then settle hides it.
function foldInPlace(li, part, open, apply, settle) {
    const box = scrollerOf(li);
    const owner = li.closest(".chat-turn");
    const prev = li._tlFold;
    const height = part?.getClientRects().length ? part.getBoundingClientRect().height : 0;
    const now = height ? getComputedStyle(part) : null;
    const from = { height, top: now?.marginTop || "0px", bottom: now?.marginBottom || "0px", opacity: now?.opacity ?? "0" };
    // Register first: the fold it interrupts must not flush a held repaint in between.
    if (owner) deps.toolMotions.set(owner, (deps.toolMotions.get(owner) || 0) + 1);
    prev?.cancel();
    const run = { y: prev ? prev.y : li.getBoundingClientRect().top, full: prev?.full || 0, open, sizes: null, held: true };
    li._tlFold = run;
    // Following the bottom keeps the end in view already; a turn gone from
    // the page (another chat opened mid-fold) holds no place.
    const pin = () => {
      if (!box || !run.held || !li.isConnected || (owner && !owner.isConnected) || (box === deps.thread && deps.stickToBottom)) return;
      const top = box.scrollTop + li.getBoundingClientRect().top - run.y;
      if (Math.abs(top - box.scrollTop) < 0.5) return;
      if (deps.pinScrollTop) deps.pinScrollTop(box, top);
      else box.scrollTop = top;
    };
    // The reader scrolling mid-motion wins.
    const release = () => { run.held = false; };
    box?.addEventListener("wheel", release, { passive: true });
    box?.addEventListener("touchstart", release, { passive: true });
    // A folding part keeps its open state, and so its text and layout, until
    // it has shrunk: folded at once, its text vanished and the folded line
    // rode the shrinking box.
    if (open) apply();
    let motion = null;
    if (part && !deps.reduceMotion?.matches) {
      // Rows folded away are skipped by content-visibility and would measure
      // at their placeholder height: draw them for real while it opens.
      if (open) {
        run.drawn = [...part.querySelectorAll(".chat-step")];
        run.drawn.forEach((row) => row.style.setProperty("content-visibility", "visible"));
      }
      part.style.setProperty("display", "block", "important");
      const end = getComputedStyle(part);
      const to = open ? { height: part.getBoundingClientRect().height, top: end.marginTop, bottom: end.marginBottom, opacity: "1" }
        : { height: 0, top: "0px", bottom: "0px", opacity: "0" };
      run.full = open ? to.height : run.full || from.height;
      const share = run.full ? Math.min(1, Math.abs(to.height - from.height) / run.full) : 1;
      part.style.setProperty("overflow", "hidden");
      if (share > 0.02) {
        motion = part.animate([
          { height: `${from.height}px`, marginTop: from.top, marginBottom: from.bottom, opacity: from.opacity },
          { height: `${to.height}px`, marginTop: to.top, marginBottom: to.bottom, opacity: to.opacity },
        ], { duration: Math.max(60, DURATION * share), easing: EASING });
      }
    }
    const done = (finished) => {
      run.sizes?.disconnect();
      box?.removeEventListener("wheel", release);
      box?.removeEventListener("touchstart", release);
      part?.style.removeProperty("overflow");
      part?.style.removeProperty("display");
      run.drawn?.forEach((row) => row.style.removeProperty("content-visibility"));
      if (finished) { if (!open) apply(); settle?.(); }
      if (li._tlFold === run) li._tlFold = null;
      pin();
      if (!owner) return;
      const n = (deps.toolMotions.get(owner) || 1) - 1;
      if (n) { deps.toolMotions.set(owner, n); return; }
      deps.toolMotions.delete(owner);
      const paint = deps.motionPaints.get(owner);
      deps.motionPaints.delete(owner);
      if (paint && owner.isConnected) {
        deps.updateAssistant(owner, paint.msg, paint.live);
        pin();
      }
      // A subagent's view held its repaint for the motion (agents/view.js).
      if (deps.pendingAgentPaint) {
        deps.pendingAgentPaint = false;
        deps.renderAgentView?.();
      }
    };
    run.cancel = () => {
      if (motion) { motion.onfinish = null; motion.cancel(); }
      done(false);
    };
    pin();
    if (!motion) { done(true); return; }
    // Pinned as the part changes size: after the frame's layout, before paint.
    run.sizes = new ResizeObserver(pin);
    run.sizes.observe(part);
    motion.onfinish = () => done(true);
  }

  return { foldInPlace };
}
