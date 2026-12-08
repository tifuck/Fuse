// Tool row reveal gestures and motion batching.
import { S } from '../state.js';

let toolGestureTimer = 0;

let pendingToolPaint = null;

const motionPaints = new Map();

function revealToolRow(row) {
  if (!row) return;
  const activity = row.closest("[data-activity]");
  if (activity && !activity.classList.contains("is-open")) activity.querySelector("button[data-activity-summary]")?.click();
  const group = row.parentElement?.closest(".is-stack, .is-console-group");
  if (group) {
    const toggle = group.querySelector(":scope > .chat-step-main > .chat-step-head > [data-step-toggle]");
    if (toggle?.getAttribute("aria-expanded") !== "true") toggle?.click();
  }
  const toggle = row.querySelector(":scope > .chat-step-main > .chat-step-head > [data-step-toggle]");
  if (toggle?.getAttribute("aria-expanded") !== "true") toggle?.click();
}

export function createReveal(ctx) {
  const { agents, follow, paint, ui } = ctx;
    function flushToolGesture() {
    if (toolGestureTimer) clearTimeout(toolGestureTimer);
    toolGestureTimer = 0;
    S.toolGestureOwner = null;
    const pending = pendingToolPaint;
    const full = S.pendingFullPaint;
    const agent = S.pendingAgentPaint;
    const list = S.pendingAgentListPaint;
    pendingToolPaint = null;
    S.pendingFullPaint = S.pendingAgentPaint = S.pendingAgentListPaint = false;
    if (full) paint.paint();
    else if (pending?.article.isConnected) ui.updateAssistant(pending.article, pending.msg, pending.live);
    if (agent && S.agentsOpen) agents.renderAgentView();
    if (list) agents.renderAgentsList();
    if (S.followHeld) {
      S.followHeld = false;
      if (S.stickToBottom && !follow.threadFollowFrame) follow.snapThread();
      if (S.agentStick && S.agentsOpen) agents.restoreAgentScroll(true, 0);
    }
  }

    function beginToolGesture(event) {
    const control = event.target.closest?.("[data-step-toggle], [data-think-size], [data-activity-summary], .chat-step-open, [data-open-agent], [data-agent-id]");
    if (!control) return;
    flushToolGesture();
    // A followed transcript holds still under the press: new output moving
    // the row away would land the click elsewhere. Whether the row's opening
    // stops following is the theme's call (follow.js disclosureFollow).
    S.followHeld = true;
    S.toolGestureOwner = control.closest(".chat-turn") || S.agentsListEl;
  }

    function endToolGesture() {
    if (!S.toolGestureOwner) return;
    if (toolGestureTimer) clearTimeout(toolGestureTimer);
    toolGestureTimer = setTimeout(flushToolGesture, 0); // after the native click
  }

    // A collapsed call row's output is drawn by its theme as the row opens
  // (themes/*/tool-rows.js fillLazyBody), before any of this measures it.

  function setToolReveal(reveal, open, fromHeight) {
    if (!reveal) return;
    const owner = reveal.closest(".chat-turn");
    const start = fromHeight ?? reveal.getBoundingClientRect().height;
    if (reveal._disclosureAnimation) {
      // Its finish event comes later and must not undo this call.
      reveal._disclosureAnimation.cancel();
      reveal._disclosureAnimation = null;
      reveal.style.display = ""; reveal.style.overflow = "";
    }
    // A closing row stays .is-open (shown) until it has shrunk: hidden on the
    // first frame, it would leave an empty box shrinking. .is-closing says so.
    const closing = !open && !S.reduceMotion.matches;
    reveal.classList.toggle("is-closing", closing);
    if (!closing) reveal.classList.toggle("is-open", open);
    if (S.reduceMotion.matches) return;
    reveal.style.display = "block";
    reveal.style.overflow = "hidden";
    const end = open ? reveal.scrollHeight : 0;
    const animation = reveal.animate([{ height: `${start}px`, opacity: open ? 0.3 : 1 }, { height: `${end}px`, opacity: open ? 1 : 0 }],
      { duration: (S.MOTION.fast), easing: S.MOTION.snap });
    reveal._disclosureAnimation = animation;
    if (owner) S.toolMotions.set(owner, (S.toolMotions.get(owner) || 0) + 1);
    const finish = () => {
      if (reveal._disclosureAnimation === animation) {
        reveal.style.display = ""; reveal.style.overflow = "";
        reveal._disclosureAnimation = null;
        if (closing) reveal.classList.remove("is-open", "is-closing");
      }
      if (owner) {
        const n = (S.toolMotions.get(owner) || 1) - 1;
        if (n) S.toolMotions.set(owner, n);
        else {
          S.toolMotions.delete(owner);
          const paint = motionPaints.get(owner);
          motionPaints.delete(owner);
          if (paint && owner.isConnected) ui.updateAssistant(owner, paint.msg, paint.live);
          if (S.pendingAgentPaint) { S.pendingAgentPaint = false; agents.renderAgentView(); }
        }
      }
    };
    animation.onfinish = finish;
    animation.oncancel = finish;
  }

  return {
    beginToolGesture,
    endToolGesture,
    flushToolGesture,
    setToolReveal,
    motionPaints,
    get pendingToolPaint() { return pendingToolPaint; },
    set pendingToolPaint(value) { pendingToolPaint = value; },
    revealToolRow,
  };
}

export { motionPaints, pendingToolPaint, revealToolRow };
