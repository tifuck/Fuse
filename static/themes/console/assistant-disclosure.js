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
      const open = !activityEl.classList.contains("is-open");
      deps.disclosureFollow(activityEl, open);
      activityEl.classList.toggle("is-open", open);
      summaryBtn.setAttribute("aria-expanded", String(open));
      if (!msg.activityOpenMap) msg.activityOpenMap = {};
      msg.activityOpenMap[activityEl.dataset.activityBlock] = open;
      deps.saveDisclosures(msg);
      if (open) requestAnimationFrame(() => {
        activityEl.querySelectorAll(".is-live-think .chat-think-preview").forEach(body => deps.followThinking(body, true));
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
    article.addEventListener("click", (event) => {
      const thinkingSize = event.target.closest("[data-think-size]");
      if (thinkingSize) {
        const li = thinkingSize.closest("[data-step]");
        const open = li._ccFold ? !li._ccFold.open : li.dataset.thinkMode !== "expanded";
        if (open && li._ccFold && !li._ccFold.open) li._ccFold.cancel();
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
      // Spawns that started nothing share one row; a tap lists each and why.
      const fails = event.target.closest("[data-spawn-fails]");
      if (fails) {
        event.preventDefault();
        const open = fails.getAttribute("aria-expanded") !== "true";
        fails.setAttribute("aria-expanded", String(open));
        fails.closest(".chat-console-agent-tree").classList.toggle("is-fails-open", open);
        if (!msg.stepOpen) msg.stepOpen = {};
        msg.stepOpen[fails.dataset.spawnFails] = open;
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
      // A folded call's line under it opens the call too, as its header does,
      // inside an opened summary line as well.
      const folded = !String(window.getSelection() || "").trim() && !event.target.closest("a, button")
        && event.target.closest(".chat-step.is-console-call > .chat-step-main .chat-console-hang:not(.is-expanded)");
      const foldedToggle = folded && folded.closest(".chat-step.is-console-call").querySelector(":scope > .chat-step-main > .chat-step-head [data-step-toggle]");
      const btn = event.target.closest("[data-step-toggle]") || foldedToggle;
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
      // A fold still moving is reversed: it is going where its last click sent it.
      const open = li._ccFold ? !li._ccFold.open
        : isThink
        ? ((li.dataset.thinkMode !== "expanded"))
        : isConsoleCall
          ? !hang?.classList.contains("is-expanded")
          : isConsoleGroup
            ? !li.classList.contains("is-console-expanded")
            : !reveal.classList.contains("is-open");
      const liveThink = isThink && li.classList.contains("is-live-think");
      if (!liveThink) deps.disclosureFollow(li, open);
      // A call's box goes from its summary line to its whole output and
      // back; anything else grows from nothing. A folding part keeps its
      // content drawn until it has shrunk.
      if (isConsoleCall && hang) {
        deps.foldInPlace(li, hang, open, () => {
          if (open) hang.classList.add("is-expanded");
          li.classList.toggle("is-console-expanded", open);
        }, () => { if (!open) hang.classList.remove("is-expanded"); }, (size) => {
          hang.classList.remove("is-expanded");
          li.classList.remove("is-console-expanded");
          const folded = size();
          hang.classList.add("is-expanded");
          li.classList.add("is-console-expanded");
          return folded;
        });
      } else if (isConsoleGroup) {
        deps.foldInPlace(li, li.querySelector(":scope > .chat-step-main > .chat-console-bundle"), open,
          () => li.classList.toggle("is-console-expanded", open));
      } else if (reveal && !isThink) {
        if (li.classList.contains("is-completion-row")) li.classList.toggle("is-open", open);
        deps.foldInPlace(li, reveal, open, () => { if (open) reveal.classList.add("is-open"); },
          () => { if (!open) reveal.classList.remove("is-open"); });
      } else if (reveal) {
        reveal.classList.toggle("is-open", open);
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
        if (open && li._ccFold && !li._ccFold.open) li._ccFold.cancel();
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
    // Agent tree rows are role=button: Enter and Space open the agent (or the failed spawns).
    article.addEventListener("keydown", (event) => {
      if ((event.key !== "Enter" && event.key !== " ") || !event.target.matches?.("li.chat-console-agent:is([data-open-agent], [data-spawn-fails])")) return;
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
    root.querySelectorAll(':is(:is([data-tool="run_terminal_command"], [data-tool="get_command_output"], .is-event) .chat-console-hang.is-expanded, .is-completion-row .chat-step-reveal.is-open) pre.chat-console-out.is-stdout').forEach((box) => {
      // A folded summary line draws none of its rows: asking such a box for its
      // height on every repaint forced a layout to learn that.
      if (box._tailed || box.closest(".chat-step.is-console-group:not(.is-console-expanded) > .chat-step-main > .chat-console-bundle") || !box.clientHeight) return;
      box._tailed = true;
      box.scrollTop = box.scrollHeight;
    });
  }

  return { consoleGroupOpenKeys, renderAssistant, tailConsoleOutput };
}
