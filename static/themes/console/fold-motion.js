// fold-motion: a summary line, a call, a thought or a tree row opens and
// folds under its own header. The header holds its place on screen, however
// often it is toggled; what is under it moves instead. Dependencies are live
// getters supplied by index.js.
export function create(deps) {
const DURATION = 160;
const EASING = "cubic-bezier(0.2, 0, 0, 1)";

// The transcript (or agent log) that scrolls the row.
function scrollerOf(el) {
    for (let node = el.parentElement; node; node = node.parentElement) {
      if (/^(auto|scroll)$/.test(getComputedStyle(node).overflowY)) return node;
    }
    return null;
  }

function measure(part) {
    if (!part?.getClientRects().length) return { height: 0, top: "0px", bottom: "0px", opacity: "0" };
    const style = getComputedStyle(part);
    return { height: part.getBoundingClientRect().height, top: style.marginTop, bottom: style.marginBottom, opacity: style.opacity };
  }

// The measure of `part` with its classes flipped (add/remove): what a folding
// part settles into while it is still drawn at full size, so the collapse does
// not start from an already-collapsed height and snap the text out.
function measureSwapped(part, add, remove) {
    if (add) part.classList.add(add);
    if (remove) part.classList.remove(remove);
    const size = measure(part);
    if (remove) part.classList.remove(remove);
    if (add) part.classList.add(add);
    return size;
  }

// part: what grows and shrinks (a group's list, a call's box, a reveal).
// apply: sets the open state at once; settle: what waits until a fold has
// stopped moving (the part's own closed state, so its content does not jump
// while it shrinks). closed: for a part still drawn once folded (a call's box
// keeps its one-line summary), how it settles: given a measure of the part,
// it returns that measure taken in the folded state.
function foldInPlace(li, part, open, apply, settle, closed, openState, closedState) {
    const box = scrollerOf(li);
    const owner = li.closest(".chat-turn");
    const prev = li._ccFold;
    // A fold caught mid-motion starts from where it is drawn now.
    const from = measure(part);
    // A folding part (one still drawn once folded) measures its collapsed
    // height in the closed state before apply() empties it: animating from an
    // already-collapsed height would snap the text out and jump the view.
    const held = part && closedState ? measureSwapped(part, openState, closedState) : null;
    // Register first: the fold it interrupts must not flush a held repaint in between.
    if (owner) deps.toolMotions.set(owner, (deps.toolMotions.get(owner) || 0) + 1);
    prev?.cancel();
    // The header stays under the pointer: the first spot it was clicked at,
    // so it cannot creep however fast it is toggled.
    const anchor = li.querySelector(":scope > .chat-step-main > .chat-step-head") || li;
    const run = { anchor, y: prev?.anchor === anchor ? prev.y : anchor.getBoundingClientRect().top,
      full: prev?.full || 0, open, sizes: null, held: true };
    li._ccFold = run;
    const setTop = (top) => deps.pinScrollTop ? deps.pinScrollTop(box, top) : (box.scrollTop = top);
    // Opening in a transcript that follows its end (a live thought), the
    // follow keeps the end where it is; pinning too would fight it as new
    // output arrives. A fold back resumes the follow (disclosureFollow), whose
    // glide toward an end that is still moving would drag the header: it
    // waits for the fold. A turn gone from the page (another chat opened
    // mid-fold) holds no place.
    const pin = () => {
      if (!box || !run.held || !anchor.isConnected || (owner && !owner.isConnected) || (open && box === deps.thread && deps.stickToBottom)) return;
      const drift = anchor.getBoundingClientRect().top - run.y;
      if (Math.abs(drift) >= 0.5) setTop(box.scrollTop + drift);
    };
    // The reader scrolling mid-motion wins.
    const release = () => { run.held = false; };
    box?.addEventListener("wheel", release, { passive: true });
    box?.addEventListener("touchstart", release, { passive: true });
    apply();
    let motion = null;
    if (part && !deps.reduceMotion?.matches) {
      // Rows that were folded away are skipped by content-visibility and
      // would be measured at their placeholder height: draw them for real.
      if (open) {
        run.drawn = [...part.querySelectorAll(".chat-step")];
        run.drawn.forEach((row) => row.style.setProperty("content-visibility", "visible"));
      }
      // Measured before the part clips: clipped, it holds its rows' margins
      // and would end taller than it settles.
      const to = open ? { ...measure(part), opacity: "1" }
        : held ? { ...held, opacity: from.opacity }
        : { height: 0, top: "0px", bottom: "0px", opacity: "0" };
      if (open) run.full = to.height;
      else run.full ||= from.height;
      const frac = run.full ? Math.min(1, Math.abs(to.height - from.height) / run.full) : 1;
      if (Math.abs(to.height - from.height) >= 0.5) {
        part.style.setProperty("overflow", "hidden");
        // A folding part stays drawn until it has shrunk away.
        if (!open) part.style.setProperty("display", "block", "important");
        motion = part.animate([
          { height: `${from.height}px`, marginTop: from.top, marginBottom: from.bottom, opacity: from.opacity },
          { height: `${to.height}px`, marginTop: to.top, marginBottom: to.bottom, opacity: to.opacity },
        ], { duration: Math.max(70, DURATION * frac), easing: EASING });
      }
    }
    const done = (finished) => {
      run.sizes?.disconnect();
      box?.removeEventListener("wheel", release);
      box?.removeEventListener("touchstart", release);
      part?.style.removeProperty("overflow");
      run.drawn?.forEach((row) => row.style.removeProperty("content-visibility"));
      part?.style.removeProperty("display");
      if (finished) settle?.();
      if (li._ccFold === run) li._ccFold = null;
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
        deps.renderAgentView();
      }
    };
    run.cancel = () => {
      if (motion) { motion.onfinish = null; motion.cancel(); }
      done(false);
    };
    pin();
    if (!motion) { done(true); return; }
    // Pinned as the part changes size: after the frame's layout, so reading
    // where the header landed forces none, and before it is painted.
    run.sizes = new ResizeObserver(pin);
    run.sizes.observe(part);
    motion.onfinish = () => done(true);
  }

  return { foldInPlace };
}
