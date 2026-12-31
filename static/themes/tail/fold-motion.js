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

const FOLDED = { height: 0, top: "0px", bottom: "0px", padTop: "0px", padBottom: "0px", opacity: "0" };

function measure(el) {
    if (!el.getClientRects().length) return FOLDED;
    const style = getComputedStyle(el);
    return { height: el.getBoundingClientRect().height, top: style.marginTop, bottom: style.marginBottom,
      padTop: style.paddingTop, padBottom: style.paddingBottom, opacity: style.opacity };
  }

const keyframe = (size) => ({ height: `${size.height}px`, marginTop: size.top, marginBottom: size.bottom,
    paddingTop: size.padTop, paddingBottom: size.padBottom, opacity: size.opacity });

// part: what appears and goes; a list of rows when others between them stay
// (a folded burst keeps its failed calls). apply: sets the open or folded state (at
// once when opening, once shrunk when folding); settle:
// what waits until a fold has stopped moving. A folding part stays drawn
// until its motion ends, then settle hides it.
function foldInPlace(li, part, open, apply, settle) {
    const box = scrollerOf(li);
    const owner = li.closest(".chat-turn");
    const prev = li._tlFold;
    const parts = [part].flat().filter(Boolean);
    const from = parts.map(measure);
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
    // What only the folded state changes (a chevron, a kept row's verb) goes with the motion.
    li.classList.toggle("is-folding", !open);
    let motions = [];
    if (parts.length && !deps.reduceMotion?.matches) {
      // Rows folded away are skipped by content-visibility and would measure
      // at their placeholder height: draw them for real while it opens.
      if (open) {
        run.drawn = parts.flatMap((el) => [...(el === part ? [] : [el]), ...el.querySelectorAll(".chat-step")]);
        run.drawn.forEach((row) => row.style.setProperty("content-visibility", "visible"));
      }
      const to = parts.map((el) => open ? { ...measure(el), opacity: "1" } : FOLDED);
      const sum = (sizes) => sizes.reduce((total, size) => total + size.height, 0);
      run.full = open ? sum(to) : run.full || sum(from);
      const share = run.full ? Math.min(1, Math.abs(sum(to) - sum(from)) / run.full) : 1;
      parts.forEach((el) => el.style.setProperty("overflow", "hidden"));
      if (share > 0.02) {
        const timing = { duration: Math.max(60, DURATION * share), easing: EASING };
        motions = parts.map((el, i) => el.animate([keyframe(from[i]), keyframe(to[i])], timing));
      }
    }
    const done = (finished) => {
      run.sizes?.disconnect();
      box?.removeEventListener("wheel", release);
      box?.removeEventListener("touchstart", release);
      parts.forEach((el) => el.style.removeProperty("overflow"));
      run.drawn?.forEach((row) => row.style.removeProperty("content-visibility"));
      if (finished) { if (!open) apply(); settle?.(); }
      li.classList.remove("is-folding");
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
      motions.forEach((motion) => { motion.onfinish = null; motion.cancel(); });
      done(false);
    };
    pin();
    if (!motions.length) { done(true); return; }
    // Pinned as the part changes size: after the frame's layout, before paint.
    run.sizes = new ResizeObserver(pin);
    parts.forEach((el) => run.sizes.observe(el));
    motions[0].onfinish = () => done(true);
  }

  return { foldInPlace };
}
