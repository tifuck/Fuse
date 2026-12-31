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

// part: what grows and shrinks (a group's list, a call's box, a reveal).
// apply: sets the open or folded state (at once when opening, once shrunk
// when folding); settle: what waits until a fold has
// stopped moving (the part's own closed state, so its content does not jump
// while it shrinks). closed: for a part still drawn once folded (a call's box
// keeps its one-line summary), how it settles: given a measure of the part,
// it returns that measure taken in the folded state.
function foldInPlace(li, part, open, apply, settle, closed) {
    const box = scrollerOf(li);
    const owner = li.closest(".chat-turn");
    const prev = li._ccFold;
    // A fold caught mid-motion starts from where it is drawn now.
    const from = measure(part);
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
    // A folding part keeps its open state, and so its text and layout, until
    // it has shrunk: folded at once, its text vanished and the folded line
    // rode the shrinking box.
    if (open) apply();
    // Measured before the fold's own styles start, and with transitions off:
    // the content leaves the page for it, and would fade in again on return.
    let folded = null;
    if (!open && closed && !deps.reduceMotion?.matches) {
      li.classList.add("is-measuring");
      folded = closed(() => measure(part));
      part.getBoundingClientRect();
      li.classList.remove("is-measuring");
    }
    // Its open band goes with the motion (design-010-summaries.css).
    li.classList.toggle("is-folding", !open);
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
        : folded ? { ...folded, opacity: from.opacity }
        : { height: 0, top: "0px", bottom: "0px", opacity: "0" };
      if (open) run.full = to.height;
      else run.full ||= from.height;
      const frac = run.full ? Math.min(1, Math.abs(to.height - from.height) / run.full) : 1;
      // One line for another still takes its time, to fade.
      if (closed || Math.abs(to.height - from.height) >= 0.5) {
        part.style.setProperty("overflow", "hidden");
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
      if (finished) { if (!open) apply(); settle?.(); }
      li.classList.remove("is-folding");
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

// A script's count line is cut to one line with how it ended behind it, and
// wraps whole once opened. A copy of the folded line fades over it both ways,
// so neither the cut nor the ending jumps. Called while the folded line is
// drawn; returns what puts the real line back once a fold has settled.
function fadeFoldedLine(hang, open) {
    const line = hang.querySelector(":scope > .chat-console-hang-body > .chat-console-result-text:has(> .chat-console-codesum):not(.is-folded-copy)");
    if (!line || deps.reduceMotion?.matches) return null;
    let copy = line.parentElement.querySelector(":scope > .is-folded-copy");
    const cut = copy ? copy._cut : [line, ...line.children].some((el) => el.scrollWidth > el.clientWidth + 1 && getComputedStyle(el).overflowX === "hidden");
    if (!cut && !copy && !line.classList.contains("is-folded-only")) return null;
    // One caught midway turns back from how it is drawn now.
    const was = copy ? [getComputedStyle(copy).opacity, getComputedStyle(line).opacity] : open ? ["1", "0"] : ["0", "1"];
    if (!copy) {
      copy = line.cloneNode(true);
      copy._cut = cut;
      copy.classList.remove("is-folded-only");
      copy.classList.add("is-folded-copy");
      copy.setAttribute("aria-hidden", "true");
      line.after(copy);
    }
    const run = (el, from, to) => {
      el.getAnimations().forEach((motion) => { if (motion.id === "folded-line") { motion.onfinish = null; motion.cancel(); } });
      const motion = el.animate([{ opacity: from }, { opacity: to }], { duration: open ? 140 : 80, easing: "ease", fill: "both" });
      motion.id = "folded-line";
      return motion;
    };
    const motions = [run(copy, was[0], open ? "0" : "1"), ...(cut ? [run(line, was[1], open ? "1" : "0")] : [])];
    const end = () => { motions.forEach((motion) => motion.cancel()); copy.remove(); };
    if (open) motions[0].onfinish = end;
    return end;
  }

  return { foldInPlace, fadeFoldedLine };
}
