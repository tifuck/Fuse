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
      '<div class="chat-foot" data-foot hidden><span class="chat-foot-meta" data-meta></span></div>' +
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
        const open = li._dkFold ? !li._dkFold.open : li.dataset.thinkMode !== "expanded";
        if (open && li._dkFold && !li._dkFold.open) li._dkFold.cancel();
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
      // Desktop keeps an opened summary line as its header: only that line
      // folds the group. A click on a row opens that row, or does nothing when
      // the row has nothing to show.
      const btn = event.target.closest("[data-step-toggle]");
      if (!btn || event.target.closest(".chat-step-open")) return;
      if ((event.target.closest("a"))) return;
      const li = btn.closest("[data-step]");
      if (!li) return;
      const reveal = li.querySelector(":scope > .chat-step-main > .chat-step-reveal");
      const hang = li.querySelector(":scope > .chat-step-main .chat-console-hang");
      const isThink = li.hasAttribute("data-think-mode");
      const isConsoleCall = li.classList.contains("is-console-call");
      const isConsoleGroup = !isThink && li.classList.contains("is-console-group");
      const isCompletion = li.classList.contains("is-completion-row");
      if (!reveal && !isThink && !isConsoleCall && !isConsoleGroup) return;
      // A lone call's group has no line of its own to fold it back open.
      if (isConsoleGroup && li.classList.contains("is-dk-single")) return;
      if (isThink && li.dataset.thinkMode !== "collapsed" && String(window.getSelection() || "").trim()) return;
      event.preventDefault();
      const open = li._dkFold ? !li._dkFold.open
        : isThink
        ? ((li.dataset.thinkMode !== "expanded"))
        : isConsoleCall
          ? !li.classList.contains("is-console-expanded")
          : isConsoleGroup
            ? !li.classList.contains("is-console-expanded")
            : !(isCompletion ? li : reveal).classList.contains("is-open");
      const liveThink = isThink && li.classList.contains("is-live-think");
      if (!liveThink) deps.disclosureFollow(li, open);
      // A call or a summary line opens and folds upward: what is under it
      // stays put. A folding call keeps its box drawn until it has shrunk.
      if (isConsoleCall && hang) {
        deps.foldInPlace(li, hang, open, () => {
          if (open) hang.classList.add("is-expanded");
          li.classList.toggle("is-console-expanded", open);
        }, () => { if (!open) hang.classList.remove("is-expanded"); });
      } else if (isConsoleGroup) {
        deps.foldInPlace(li, li.querySelector(":scope > .chat-step-main > :is(.chat-console-bundle, .chat-console-agent-tree)"), open,
          () => li.classList.toggle("is-console-expanded", open));
      } else if (reveal) {
        if (isCompletion) li.classList.toggle("is-open", open);
        reveal.classList.toggle("is-revealing", open);
        deps.setToolReveal(reveal, open);
      }
      li.querySelectorAll(":scope > .chat-step-main > .chat-step-head [data-step-toggle]").forEach((el) => el.setAttribute("aria-expanded", String(open)));
      if (!msg.stepOpen) msg.stepOpen = {};
      msg.stepOpen[li.dataset.step] = open;
      if (isConsoleGroup && !li.classList.contains("is-console-agents")) {
        consoleGroupOpenKeys(li, msg).forEach((key) => { msg.stepOpen[key] = open; });
      }
      if (isThink) {
        if (open && li._dkFold && !li._dkFold.open) li._dkFold.cancel();
        // A live thought opens in place so a pinned transcript stays on its last line.
        deps.syncThinkingMode(li, msg, !liveThink);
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
    // Agent tree rows are role=button: Enter and Space open the agent.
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
// read stays put. A failed one ends with its error and exit code. Listings and
// file bodies keep reading from the top.
function tailConsoleOutput(root) {
    root.querySelectorAll(':is([data-tool="run_terminal_command"], [data-tool="get_command_output"], .is-event) .chat-console-hang.is-expanded :is(pre.chat-console-out.is-stdout, .chat-console-lines.is-error), .is-command-completion .chat-step-reveal.is-open pre.chat-console-out.is-stdout').forEach((box) => {
      // A folded summary line draws none of its rows: asking such a box for its
      // height on every repaint forced a layout to learn that.
      if (box._tailed || box.closest(".chat-step.is-console-group:not(.is-console-expanded) > .chat-step-main > .chat-console-bundle") || !box.clientHeight) return;
      box._tailed = true;
      box.scrollTop = box.scrollHeight;
    });
  }

  return { consoleGroupOpenKeys, renderAssistant, tailConsoleOutput };
}
