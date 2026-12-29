// user-turn presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
// A monitor's end, as one aligned row: monitor, what it watched, how it
// ended. A finished background command prints as its call (consoleAutoStepsHtml).
function consoleWakeNoticeHtml(trace) {
    const label = deps.ccFlat(trace.description) || deps.ccFlat(trace.url) || deps.ccFlat(deps.displayCommand(trace)) || "monitor";
    const state = deps.executionState(trace);
    const exit = deps.shellExitCode(trace);
    const stopped = trace.status === "interrupted" || ["cancelled", "interrupted", "lost"].includes(state);
    let text;
    let tone = "dim";
    const events = Number(trace.event_count) || 0;
    if (stopped || state === "timed_out") { text = "stopped"; tone = "gold"; }
    else if (trace.status === "done") {
      text = "finished";
      tone = "green";
    }
    else { text = `failed${exit !== null ? ` (exit ${exit})` : ""}`; tone = "red"; }
    const took = Number(trace.latency_ms ?? trace.duration_ms);
    const detail = Number.isFinite(took) && took > 0 ? ` ${deps.ccDuration(Math.max(1000, took))}` : "";
    return (
      `<li class="chat-step is-console-notice is-${tone}" data-execution="${deps.escapeHtml(deps.executionIdentity(trace))}">` +
      `<span class="chat-step-node" aria-hidden="true"></span>` +
      `<div class="chat-step-main"><div class="chat-step-head"><span class="chat-console-notice-text tail-note-call"><span class="tail-note-verb">watch</span>` +
      `<span class="tail-note-subject">${deps.escapeHtml(label)}</span></span><span class="tail-note-leader" aria-hidden="true"></span>` +
      `<span class="tail-note-result">${detail ? `<span class="chat-console-dim">${deps.escapeHtml(detail.trim())}</span> ` : ""}${deps.consoleStatusHtml(text + (events ? `, ${events} ${events === 1 ? "event" : "events"}` : ""))}</span></div></div></li>`
    );
  }

function renderAutoSteps(msg) {
    const article = document.createElement("article");
    article.className = "chat-turn is-user is-auto-steps";
    article.setAttribute("aria-label", "Background command results");
    const steps = (deps.consoleAutoStepsHtml(msg));
    article.innerHTML = '<div class="chat-auto-steps"><ol class="chat-timeline">' + steps + "</ol></div>";
    article.addEventListener("click", (event) => {
      // A folded call opens from its line too, as in a reply.
      const folded = !String(window.getSelection() || "").trim() && !event.target.closest("a, button")
        && event.target.closest(".chat-step.is-console-call > .chat-step-main .chat-console-hang:not(.is-expanded)");
      const btn = event.target.closest("[data-step-toggle]")
        || (folded && folded.closest(".chat-step.is-console-call").querySelector(":scope > .chat-step-main > .chat-step-head [data-step-toggle]"));
      if (!btn || event.target.closest(".chat-step-open")) return;
      const li = btn.closest("[data-step]");
      if (!li) return;
      const reveal = li.querySelector(":scope > .chat-step-main > .chat-step-reveal");
      if (!reveal) return;
      event.preventDefault();
      const hang = li.classList.contains("is-console-call") && reveal.querySelector(".chat-console-hang");
      const open = hang ? !hang.classList.contains("is-expanded") : !reveal.classList.contains("is-open");
      if (hang) {
        hang.classList.toggle("is-expanded", open);
        li.classList.toggle("is-console-expanded", open);
      } else reveal.classList.toggle("is-open", open);
      li.querySelectorAll(":scope > .chat-step-main > .chat-step-head [data-step-toggle]").forEach((el) => el.setAttribute("aria-expanded", String(open)));
      if (open) deps.tailConsoleOutput(li);
    });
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
      if (Array.isArray(msg.autoSteps) && msg.autoSteps.length) {
        return renderAutoSteps(msg);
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

  return { consoleWakeNoticeHtml, renderAutoSteps, renderUser, fillUserText, fileExtLabel, imagePreviewButton, STEP_CHEVRON };
}
