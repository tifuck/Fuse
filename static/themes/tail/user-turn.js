import { projectAutoSteps } from '../../chat/traces/rows.js';

// user-turn presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
function renderAutoSteps(msg, autoSteps) {
    deps.restoreDisclosures(msg);
    const article = document.createElement("article");
    article.className = "chat-turn is-user is-auto-steps";
    article.setAttribute("aria-label", "Background command results");
    const steps = deps.consoleAutoStepsHtml({ autoSteps, stepOpen: msg.stepOpen });
    article.innerHTML = '<div class="chat-auto-steps"><ol class="chat-timeline">' + steps + "</ol></div>";
    article.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-step-toggle]");
      const li = btn?.closest("[data-step]");
      const reveal = li?.querySelector(":scope > .chat-step-main > .chat-step-reveal");
      if (!reveal) return;
      event.preventDefault();
      const open = li._tlFold ? !li._tlFold.open : !reveal.classList.contains("is-open");
      deps.disclosureFollow(li, open);
      if (li.classList.contains("is-completion-row")) li.classList.toggle("is-open", open);
      deps.foldInPlace(li, reveal, open, () => { if (open) reveal.classList.add("is-open"); },
        () => { if (!open) reveal.classList.remove("is-open"); });
      li.querySelectorAll(":scope > .chat-step-main > .chat-step-head [data-step-toggle]").forEach((el) => el.setAttribute("aria-expanded", String(open)));
      (msg.stepOpen ||= {})[li.dataset.step] = open;
      deps.saveDisclosures(msg);
      if (open) deps.tailConsoleOutput(li);
    });
    // A row restored open starts at its newest line too, once it is on the page.
    if (article.querySelector(".is-completion-row.is-open")) requestAnimationFrame(() => deps.tailConsoleOutput(article));
    return article;
  }

function fillUserText(bubble, text) {
    // Rendered like a reply; the source stays on the element so a patch can tell it changed.
    bubble.dataset.userText = text;
    bubble.classList.add("chat-md");
    bubble.innerHTML = deps.renderMarkdown(text, false, []);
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
      tag.textContent = msg.pending ? who + ", delivering at the next step" : who;
      const bubble = document.createElement("div");
      bubble.className = "chat-bubble";
      fillUserText(bubble, msg.content);
      article.append(tag, bubble);
      return article;
    }
    if (msg.auto) {
      const steps = projectAutoSteps(msg, deps);
      if (steps.length) return renderAutoSteps(msg, steps);
      // Every result it brought is already on the page.
      if (Array.isArray(msg.autoSteps) && msg.autoSteps.length) {
        article.hidden = true;
        return article;
      }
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

  return { renderAutoSteps, renderUser, fillUserText, fileExtLabel, imagePreviewButton, STEP_CHEVRON };
}
