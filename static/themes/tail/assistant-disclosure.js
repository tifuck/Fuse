// assistant-disclosure presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
function consoleGroupOpenKeys(group, msg) {
    const keys = new Set();
    group.querySelectorAll(".chat-timeline > [data-step], .chat-timeline > [data-thought]").forEach((row) => {
      keys.add("cgroup-" + (row.dataset.step || `think-${row.dataset.thought}`));
    });
    const foldable = (row) => {
      if (!row || !row.matches("li.chat-step.is-console-call[data-step]")) return false;
      const id = row.dataset.step.replace(/^tool-/, "");
      const trace = (msg?.tools || []).find((item) => item.id === id);
      return Boolean(trace && deps.ccToolClass(trace));
    };
    for (const dir of ["previousElementSibling", "nextElementSibling"]) {
      for (let row = group[dir]; foldable(row); row = row[dir]) keys.add("cgroup-" + row.dataset.step);
    }
    return keys;
  }

function renderAssistant(msg, live) {
    deps.restoreDisclosures(msg);
    const article = document.createElement("article");
    article.className = "chat-turn is-assistant";
    article._message = msg;
    article._rebind = next => { msg = next; article._message = next; };
    article.setAttribute("aria-label", "Assistant response");
    article.innerHTML =
      '<div class="chat-assistant" data-recap-home>' +
      '<div class="chat-flow" data-flow></div>' +
      '<div class="chat-artifact-inline-list" data-artifact-inline-list hidden></div>' +
      '<div class="chat-artifact-cards" data-artifact-cards hidden></div>' +
      '<details class="chat-citations" data-citations hidden><summary><span class="chat-source-badge" data-source-count></span></summary><div data-source-grid></div></details>' +
      '<ul class="chat-notice" data-notice role="status" aria-label="Fuse status" hidden></ul>' +
      '<p class="chat-error" data-err hidden></p>' +
      '<div class="chat-error-actions" data-err-actions hidden><button type="button" class="chat-error-continue" data-continue>Continue</button></div>' +
      '<div class="chat-foot" data-foot hidden><span class="chat-foot-meta" data-meta></span>' +
      '<button type="button" class="chat-speak" data-speak hidden aria-label="Read aloud" aria-pressed="false" title="Read aloud"><svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M2.8 6.2h2.2l3-2.6v8.8l-3-2.6H2.8z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M10.5 5.6a3.2 3.2 0 0 1 0 4.8M12.3 3.9a5.6 5.6 0 0 1 0 8.2" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg></button></div>' +
      "</div>";
    article.addEventListener("click", (event) => {
      const summaryBtn = event.target.closest("[data-activity-summary]");
      if (!summaryBtn || summaryBtn.tagName !== "BUTTON") return;
      const activityEl = summaryBtn.closest("[data-activity]");
      if (activityEl.classList.contains("is-waiting") || activityEl.classList.contains("is-bare")) return;
      const open = activityEl._tlFold ? !activityEl._tlFold.open : !activityEl.classList.contains("is-open");
      deps.disclosureFollow(activityEl, open);
      // A settled burst folds around its failed calls, whose rows stay (tail.css).
      const panel = activityEl.querySelector(":scope > .chat-activity-panel");
      const rows = activityEl.classList.contains("tail-live") ? [] : [...panel.querySelectorAll(":scope > .chat-activity-panel-inner > .chat-timeline > li")];
      const folds = rows.filter((row) => !row.matches(".is-console-call.is-error:not(.is-not-run)"));
      deps.foldInPlace(activityEl, folds.length < rows.length ? folds : panel, open, () => activityEl.classList.toggle("is-open", open));
      summaryBtn.setAttribute("aria-expanded", String(open));
      (msg.stepOpen ||= {})[activityEl.dataset.burst] = open;
      deps.saveDisclosures(msg);
      if (open) requestAnimationFrame(() => {
        activityEl.querySelectorAll(".is-live-think [data-reason-preview]").forEach(body => deps.followThinking(body, true));
      });
    });
    // Tool output that scrolls sideways draws no scrollbar, so a mouse drags it
    // as a finger does, with Shift held: a plain drag selects text, and scrolls
    // the box too once it passes an edge.
    article.addEventListener("mousedown", (event) => {
      const box = event.button === 0 && event.shiftKey && event.detail === 1 && event.target.closest(".chat-console-lines, pre.chat-console-out.is-code");
      if (!box || box.scrollWidth <= box.clientWidth) return;
      const x = event.clientX;
      const left = box.scrollLeft;
      let moved = false;
      const noSelect = (e) => e.preventDefault();
      const noClick = (e) => { e.preventDefault(); e.stopPropagation(); };
      const move = (e) => {
        if (!moved && Math.abs(e.clientX - x) < 4) return;
        moved = true;
        box.classList.add("is-dragging");
        box.scrollLeft = left - (e.clientX - x);
      };
      const up = () => {
        removeEventListener("mousemove", move);
        removeEventListener("mouseup", up);
        removeEventListener("blur", up);
        article.removeEventListener("selectstart", noSelect);
        box.classList.remove("is-dragging");
        // The drag's own click must not fold the row it ended on.
        if (moved) { addEventListener("click", noClick, true); setTimeout(() => removeEventListener("click", noClick, true)); }
      };
      article.addEventListener("selectstart", noSelect);
      addEventListener("mousemove", move);
      addEventListener("mouseup", up);
      // A release the page never hears (the window lost focus mid-drag) ends it too.
      addEventListener("blur", up);
    });
    function collapseConsoleGroup(group, target) {
      group.classList.remove("is-console-expanded");
      deps.disclosureFollow(group, false);
      group.querySelectorAll(":scope > .chat-step-main > .chat-step-head [data-step-toggle]").forEach((el) => el.setAttribute("aria-expanded", "false"));
      if (!target.stepOpen) target.stepOpen = {};
      target.stepOpen[group.dataset.step] = false;
      consoleGroupOpenKeys(group, target).forEach((key) => { target.stepOpen[key] = false; });
      deps.saveDisclosures(target);
    }
    article.addEventListener("click", (event) => {
      const thinkingSize = event.target.closest("[data-think-size]");
      if (thinkingSize) {
        const li = thinkingSize.closest("[data-step]");
        const open = li._tlFold ? !li._tlFold.open : li.dataset.thinkMode !== "expanded";
        if (open && li._tlFold && !li._tlFold.open) li._tlFold.cancel();
        msg.stepOpen ||= {};
        msg.stepOpen[li.dataset.step] = open;
        deps.syncThinkingMode(li, msg, true);
        const peek = li.querySelector("[data-reason-preview]");
        peek._thinking.follow = true;
        deps.followThinking(peek);
        deps.saveDisclosures(msg);
        return;
      }
      const expand = event.target.closest("[data-group-expand]");
      if (expand) {
        const group = expand.closest(".is-stack");
        const toggles = [...group.querySelectorAll(".chat-tool-children > .chat-step > .chat-step-main > .chat-step-head > .chat-step-toggle")];
        const open = !toggles.every(toggle => toggle.getAttribute("aria-expanded") === "true");
        toggles.forEach(toggle => { if ((toggle.getAttribute("aria-expanded") === "true") !== open) toggle.click(); });
        expand.textContent = open ? "Collapse results" : "Expand results";
        return;
      }
      const prev = event.target.closest("[data-prev-toggle]");
      if (prev) {
        event.preventDefault();
        const box = prev.closest("[data-prev]");
        const reveal = box && box.querySelector(":scope > .chat-step-reveal");
        if (!reveal) return;
        const open = !reveal.classList.contains("is-open");
        reveal.classList.toggle("is-open", open);
        prev.setAttribute("aria-expanded", String(open));
        if (!msg.stepOpen) msg.stepOpen = {};
        msg.stepOpen[box.dataset.prev] = open;
        deps.saveDisclosures(msg);
        return;
      }
      const sub = event.target.closest("[data-substep-toggle]");
      if (sub) {
        event.preventDefault();
        const box = sub.closest("[data-substep]");
        const reveal = box && box.querySelector(".chat-step-reveal");
        if (!reveal) return;
        const open = !reveal.classList.contains("is-open");
        reveal.classList.toggle("is-open", open);
        sub.setAttribute("aria-expanded", String(open));
        if (!msg.stepOpen) msg.stepOpen = {};
        msg.stepOpen[box.dataset.substep] = open;
        deps.saveDisclosures(msg);
        return;
      }
      // An opened summary line has no header in Console (as in Claude Code):
      // a click on its printed calls folds it back.
      const openGroup = (event.target.closest(".chat-step.is-console-group.is-console-expanded"));
      if (openGroup && !event.target.closest("a, button, input, textarea, [data-copy-tool]") && !String(window.getSelection() || "").trim()) {
        event.preventDefault();
        collapseConsoleGroup(openGroup, msg);
        return;
      }
      // A folded call's line under it opens the call too, as its header does.
      const folded = !String(window.getSelection() || "").trim() && !event.target.closest("a, button")
        && event.target.closest(".chat-step.is-console-call > .chat-step-main .chat-console-hang:not(.is-expanded)");
      const btn = event.target.closest("[data-step-toggle]")
        || (folded && folded.closest(".chat-step.is-console-call").querySelector(":scope > .chat-step-main > .chat-step-head [data-step-toggle]"));
      if (!btn || event.target.closest(".chat-step-open")) return;
      if ((event.target.closest("a"))) return;
      const li = btn.closest("[data-step]");
      if (!li) return;
      const reveal = li.querySelector(":scope > .chat-step-main > .chat-step-reveal");
      const hang = li.querySelector(":scope > .chat-step-main .chat-console-hang");
      const isThink = li.hasAttribute("data-think-mode");
      const isConsoleCall = li.classList.contains("is-console-call");
      const isConsoleGroup = !isThink && li.classList.contains("is-console-group");
      if (!reveal && !isThink && !isConsoleCall && !isConsoleGroup) return;
      if (isThink && li.dataset.thinkMode !== "collapsed" && String(window.getSelection() || "").trim()) return;
      event.preventDefault();
      const open = li._tlFold ? !li._tlFold.open
        : isThink
        ? ((li.dataset.thinkMode !== "expanded"))
        : isConsoleCall
          ? !li.classList.contains("is-console-expanded")
          : isConsoleGroup
            ? !li.classList.contains("is-console-expanded")
            : !reveal.classList.contains("is-open");
      const liveThink = isThink && li.classList.contains("is-live-think");
      // A call's output opens in the pane, not in the transcript.
      if (isThink ? !liveThink : !isConsoleCall) deps.disclosureFollow(li, open);
      if (isConsoleCall && hang) {
        hang.classList.toggle("is-expanded", open);
        li.classList.toggle("is-console-expanded", open);
      } else if (isConsoleGroup) {
        deps.foldInPlace(li, li.querySelector(":scope > .chat-step-main > .chat-console-bundle"), open,
          () => li.classList.toggle("is-console-expanded", open));
      } else if (reveal) {
        // run_code's own calls open in place, inside the pane's output; a finished command under its line.
        if (li.classList.contains("is-completion-row")) li.classList.toggle("is-open", open);
        deps.foldInPlace(li, reveal, open, () => { if (open) reveal.classList.add("is-open"); },
          () => { if (!open) reveal.classList.remove("is-open"); });
      }
      li.querySelectorAll(":scope > .chat-step-main > .chat-step-head [data-step-toggle]").forEach((el) => el.setAttribute("aria-expanded", String(open)));
      if (!msg.stepOpen) msg.stepOpen = {};
      msg.stepOpen[li.dataset.step] = open;
      // A live thought's line, once the thought lands, opens by its line's key.
      if (li.classList.contains("is-console-live-think")) msg.stepOpen["cgroup-" + li.dataset.step] = open;
      if (isConsoleGroup) {
        consoleGroupOpenKeys(li, msg).forEach((key) => { msg.stepOpen[key] = open; });
      }
      if (isThink) {
        if (open && li._tlFold && !li._tlFold.open) li._tlFold.cancel();
        // A live thought opens in place so a pinned transcript stays on its last line.
        deps.syncThinkingMode(li, msg, true);
        const peek = li.querySelector("[data-reason-preview]");
        if (open && liveThink) {
          deps.snapThread();
          peek._thinking.follow = true;
          deps.followThinking(peek, true);
        } else if (open) {
          deps.stopThinkingFollow(peek);
          peek.scrollTop = 0;
        }
      }
      if (open) tailConsoleOutput(li);
      deps.saveDisclosures(msg);
    });
    // Agent rows are role=button: Enter and Space open the agent.
    article.addEventListener("keydown", (event) => {
      if ((event.key !== "Enter" && event.key !== " ") || !event.target.matches?.("li.chat-console-agent[data-open-agent]")) return;
      event.preventDefault();
      event.target.click();
    });
    deps.updateAssistant(article, msg, live);
    return article;
  }

// An opened command's output box starts at its newest line, once per box: a
// repaint patches the same node (or restores its offset), so scrolling up to
// read stays put. Listings and file bodies keep reading from the top.
function tailConsoleOutput(root) {
    root.querySelectorAll(':is(:is([data-tool="run_terminal_command"], [data-tool="get_command_output"], .is-event) .chat-console-hang.is-expanded, .is-completion-row.is-open) pre.chat-console-out.is-stdout').forEach((box) => {
      // A folded summary line draws none of its rows: asking such a box for its
      // height on every repaint forced a layout to learn that.
      if (box._tailed || box.closest(".chat-step.is-console-group:not(.is-console-expanded) > .chat-step-main > .chat-console-bundle") || !box.clientHeight) return;
      box._tailed = true;
      box.scrollTop = box.scrollHeight;
    });
  }

  return { consoleGroupOpenKeys, renderAssistant, tailConsoleOutput };
}
