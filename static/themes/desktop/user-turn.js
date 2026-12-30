import { projectAutoSteps } from '../../chat/traces/rows.js';

// user-turn presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
function renderAutoSteps(msg, traces) {
    const article = document.createElement("article");
    article.className = "chat-turn is-user is-auto-steps";
    article.setAttribute("aria-label", "Background command results");
    deps.restoreDisclosures(msg);
    const steps = deps.consoleAutoStepsHtml(traces, msg.stepOpen);
    article.innerHTML = '<div class="chat-auto-steps"><ol class="chat-timeline">' + steps + "</ol></div>";
    article.hidden = !steps;
    article.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-step-toggle]");
      if (!btn || event.target.closest(".chat-step-open")) return;
      const li = btn.closest("[data-step]");
      if (!li) return;
      const reveal = li.querySelector(":scope > .chat-step-main > .chat-step-reveal");
      if (!reveal) return;
      event.preventDefault();
      // A one-line call opens its body under the line, as in a reply.
      const hang = li.classList.contains("is-console-call") && li.querySelector(":scope > .chat-step-main .chat-console-hang");
      const completion = li.classList.contains("is-completion-row");
      const open = li._dkFold ? !li._dkFold.open
        : hang ? !li.classList.contains("is-console-expanded") : !reveal.classList.contains("is-open");
      if (hang) {
        deps.foldInPlace(li, hang, open, () => {
          if (open) hang.classList.add("is-expanded");
          li.classList.toggle("is-console-expanded", open);
        }, () => { if (!open) hang.classList.remove("is-expanded"); });
      } else {
        if (completion) li.classList.toggle("is-open", open);
        deps.foldInPlace(li, reveal, open, () => { if (open) reveal.classList.add("is-open"); },
          () => { if (!open) reveal.classList.remove("is-open"); });
      }
      li.querySelectorAll(":scope > .chat-step-main > .chat-step-head [data-step-toggle]").forEach((el) => el.setAttribute("aria-expanded", String(open)));
      if (!msg.stepOpen) msg.stepOpen = {};
      msg.stepOpen[li.dataset.step] = open;
      deps.saveDisclosures(msg);
      if (open) deps.tailConsoleOutput(li);
    });
    // Restored open: its output starts at the newest line once it is on the page.
    requestAnimationFrame(() => deps.tailConsoleOutput(article));
    return article;
  }

function fillUserText(bubble, text) {
    // Rendered like a reply; the source stays on the element so a patch can tell it changed.
    bubble.dataset.userText = text;
    bubble.classList.add("chat-md");
    bubble.innerHTML = deps.renderMarkdown(text, false, []);
  }

// Older prompts have no sent time. Use the paired run's start date, not
// today's date, and leave it blank when the run has no timing information.
function syncUserDate(article, reply, sentAt) {
    const date = article?.querySelector(":scope > .dk-user-foot > time");
    if (!date || date.dateTime) return;
    if (!sentAt && (reply?.role !== "assistant" || !reply.endedAt || reply.elapsedMs == null)) return;
    const start = sentAt ? new Date(sentAt) : new Date(Date.parse(reply.endedAt) - reply.elapsedMs);
    if (!Number.isFinite(start.getTime())) return;
    date.dateTime = start.toISOString();
    date.title = sentAt ? start.toLocaleString() : `Reply started ${start.toLocaleString()}`;
    date.textContent = start.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  }

function renderUser(msg, index) {
    const article = document.createElement("article");
    article.className = "chat-turn is-user";
    article.setAttribute("aria-label", "Your message");
    if (msg.fromParent || msg.pending) {
      // A parent follow-up inside a subagent panel: a real message, not an
      // automated-event chip. Queued ones (the user's own message to a busy
      // subagent too) say they are still being delivered.
      if (msg.fromParent) article.classList.add("is-from-agent");
      const label = msg.fromParent ? "Message from the main agent" : "Your message";
      article.setAttribute("aria-label", msg.pending ? label + ", awaiting delivery" : label);
      const tag = document.createElement("div");
      tag.className = "chat-agent-note";
      const who = msg.fromParent ? "From main agent" : "You";
      tag.textContent = msg.pending ? who + " · delivering at the next step" : who;
      const bubble = document.createElement("div");
      bubble.className = "chat-bubble";
      fillUserText(bubble, msg.content);
      article.append(tag, bubble);
      return article;
    }
    if (msg.auto) {
      // Every result already shown by an earlier reply: the turn is hidden.
      const steps = projectAutoSteps(msg, deps);
      if (steps.length || msg.autoSteps?.length) return renderAutoSteps(msg, steps);
      const label = deps.autoEventLabel(msg.content);
      article.classList.add("is-auto");
      article.setAttribute("aria-label", label);
      article.innerHTML =
        '<button type="button" class="chat-auto-chip" data-auto-toggle aria-expanded="false">' +
        '<span class="chat-auto-dot" aria-hidden="true"></span>' +
        '<span class="chat-auto-label">' + deps.escapeHtml(label) + "</span>" +
        STEP_CHEVRON +
        "</button>" +
        '<div class="chat-auto-reveal"><div class="chat-auto-reveal-inner"><pre>' + deps.escapeHtml(msg.content) + "</pre></div></div>";
      return article;
    }
    deps.fillUserFiles(article, msg, index);
    if (msg.content) {
      const bubble = document.createElement("div");
      bubble.className = "chat-bubble";
      fillUserText(bubble, msg.content);
      article.appendChild(bubble);
      // A long message folds to a few lines with "Show more" (chrome.js toggles it).
      if (msg.content.length > 420 || msg.content.split("\n").length > 6) {
        article.classList.add("is-long");
        const more = document.createElement("button");
        more.type = "button";
        more.className = "dk-show-more";
        more.dataset.themeExpand = "";
        more.setAttribute("aria-expanded", "false");
        more.textContent = "Show more";
        article.appendChild(more);
      }
    }
    if ((index >= 0 || msg.sending) && !msg.noActions) {
      const foot = document.createElement("div");
      foot.className = "chat-console-turn dk-user-foot";
      foot.innerHTML = "<time></time>" + deps.userActionsHtml(Boolean(msg.content));
      article.appendChild(foot);
      syncUserDate(article, deps.messages[index + 1], msg.endedAt);
    }
    return article;
  }

function fileExtLabel(name) {
    const match = String(name || "").match(/\.([a-z0-9]{1,5})$/i);
    return match ? match[1].toUpperCase() : "";
  }

function imagePreviewButton(att) {
    const name = att.name || "";
    // A size the message carries (composer/attachments.js) lays the image out
    // before it loads (chat-composer.css), so the transcript does not move.
    const w = Number(att.width);
    const h = Number(att.height);
    const size = Number.isInteger(w) && Number.isInteger(h) && w > 0 && h > 0
      ? ` width="${w}" height="${h}" style="contain-intrinsic-size: ${w}px ${h}px"` : "";
    return `<button type="button" class="chat-user-file-view" data-image-preview="${deps.escapeHtml(att.data)}" data-image-name="${deps.escapeHtml(name)}" aria-label="Preview ${deps.escapeHtml(name || "image")} full screen"><img src="${deps.escapeHtml(att.data)}" alt="${deps.escapeHtml(name || "Image")}"${size} loading="lazy"></button>`;
  }

const STEP_CHEVRON =
    '<svg class="chat-step-chevron" viewBox="0 0 16 16" width="11" height="11" aria-hidden="true"><path d="M5 6.5l3 3 3-3" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  return { renderAutoSteps, renderUser, syncUserDate, fillUserText, fileExtLabel, imagePreviewButton, STEP_CHEVRON };
}
