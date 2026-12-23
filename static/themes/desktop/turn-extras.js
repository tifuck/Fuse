// The transcript pieces the runtime used to build itself: the optimistic
// send, a deferred (load-on-demand) answer, recaps, the compaction turn, the
// rewind list and queued messages. Each keeps the runtime's data-* hooks.
export function create(deps) {
  const esc = (value) => deps.escapeHtml(value);

  // Local feedback while a send is in flight; never part of the saved transcript.
  // It is drawn as the accepted turn will be (the same bubble, images included,
  // and the status line's place and type), so the swap changes only the word.
  function pendingSendHtml(text, attachments = []) {
    const files = Array.isArray(attachments) ? attachments : [];
    // An image-only send has no text: the runtime's "N attachment(s)" stand-in is not shown.
    const content = files.length && /^\d+ attachment\(s\)$/.test(text) ? "" : text;
    const turn = deps.renderUser({ role: "user", content, attachments: files }, -1).outerHTML;
    return '<div class="chat-log chat-pending-send" role="status" data-pending-send>' + turn +
      '<small class="dk-pending-status"><span class="chat-status-verb">Sending…</span></small></div>';
  }

  // An older answer drawn on demand: [data-load-earlier] hydrates it.
  function deferredShellHtml() {
    return '<article class="chat-turn is-assistant chat-deferred-message" data-deferred-message>' +
      '<button type="button" class="btn ghost sm" data-load-earlier>Load earlier reply</button></article>';
  }

  function recapHtml(text) {
    return `<p class="chat-recap" aria-label="Work recap" data-recap><svg class="chat-recap-icon" viewBox="0 0 12 12" width="12" height="12" aria-hidden="true"><path d="M2 7.5c0-2.5 1-4 2.8-4.5M2 7.5a1.4 1.4 0 1 0 2.8 0a1.4 1.4 0 1 0-2.8 0M6.6 7.5c0-2.5 1-4 2.8-4.5M6.6 7.5a1.4 1.4 0 1 0 2.8 0a1.4 1.4 0 1 0-2.8 0" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg><span class="chat-recap-copy"><span class="chat-recap-text">${esc(text)}</span></span></p>`;
  }

  // Suggested replies, or the agent's own question and its answers
  // (app/chat_questions.py): soft padded card with rounded rows; a row fills
  // the composer, the first is also its gray text (Tab).
  function nextHtml(items, question) {
    const head = question ? esc(question.question) : `Next step${items.length > 1 ? "s" : ""}`;
    return `<div class="chat-next${question ? " is-question" : ""}" role="group" aria-label="${question ? head : "Suggested next steps"}" data-recap-next><p class="chat-next-head">${head}</p><div class="chat-next-list">` +
      items.map((text, i) => `<button type="button" class="chat-next-item${i ? "" : " is-top"}" data-suggest-fill="${i}"><span class="chat-next-n" aria-hidden="true">${i + 1}</span><span class="chat-next-text">${esc(text)}</span>${i ? "" : '<kbd class="chat-next-key">Tab</kbd>'}</button>`).join("") +
      "</div>" + (question ? '<button type="button" class="chat-next-dismiss" data-attn-dismiss="question" hidden>Dismiss question</button>' : "") + "</div>";
  }

  // An earlier reply's question, once the chat moved on.
  function askedHtml(question) {
    return `<p class="chat-asked" data-recap-next><span class="chat-asked-label">Asked</span> ${esc(question)}</p>`;
  }

  // A compaction checkpoint as its own turn.
  function markerTurnHtml(title, summary) {
    return `<article class="chat-turn is-marker">${deps.compactionMarkHtml(title, summary)}</article>`;
  }

  // Under a handoff with no reply after it yet: the background work the chat waits for.
  function waitLineHtml(text) {
    return `<p class="chat-foot-meta chat-compact-wait" role="status" data-compact-wait><span class="chat-console-turn"><span>Waiting for ${esc(text)} to finish</span></span></p>`;
  }

  function rewindListHtml(items) {
    if (!items.length) return '<p class="chat-rewind-empty">No messages to rewind to yet.</p>';
    return items.map((item) =>
      `<button type="button" class="chat-rewind-item" data-rewind-index="${item.index}"><strong>${esc(item.preview.slice(0, 72))}</strong><span>${
        item.after ? item.after + " after this" : "latest"
      }</span></button>`).join("");
  }

  // One queued message. q: {index, agent, open, sending, held, streaming, state}.
  // agent: it waits for the subagent on screen, which takes it at its next step.
  function queueItemHtml(item, q) {
    const off = q.sending ? " disabled" : "";
    // Fixed columns (number, text, state, actions) so every row's right edge
    // lines up; Send now keeps its slot even when there is nothing to send now.
    const canSend = q.streaming || q.held;
    return `<li class="chat-qrow${item.immediate ? " is-immediate" : ""}${q.sending ? " is-sending" : ""}${q.held ? " is-held" : ""}" data-queue-index="${q.index}" data-queue-id="${esc(item.id)}" aria-busy="${q.sending}">` +
      `<span class="chat-qrow-n mono" aria-hidden="true">${q.index + 1}</span>` +
      `<span class="chat-qrow-text" title="${esc(item.text)}">${esc(item.text || "Attached files")}</span>` +
      '<span class="chat-qrow-meta">' +
      (q.attached ? `<span class="chat-qrow-att" title="${q.attached} attached"><svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M10.5 4.5 5.8 9.2a1.5 1.5 0 0 0 2.1 2.1l5-5a3 3 0 0 0-4.2-4.2l-5 5a4.5 4.5 0 0 0 6.4 6.4l3.4-3.4" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>${q.attached}<span class="visually-hidden"> attached</span></span>` : "") +
      `<span class="chat-queue-state" role="status">${q.state}</span></span>` +
      '<span class="chat-qrow-actions">' +
      (q.agent ? "" : `<button type="button" class="chat-qrow-btn is-send" data-queue-send="${q.index}" aria-label="Send now" title="${q.streaming ? "Stop the current reply and send this message now" : "Send this message now"}"${q.sending || !canSend ? " disabled" : ""}><svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M8 13V3M3.5 7.5 8 3l4.5 4.5" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg></button>`) +
      '<span class="chat-queue-more-wrap">' +
      `<button type="button" class="chat-qrow-btn" data-queue-more="${q.index}" aria-haspopup="menu" aria-expanded="${q.open}" aria-label="Edit or remove: ${esc((item.text || "Attached files").slice(0, 40))}" title="Edit or remove"${off}>` +
      '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="3.5" cy="8" r="1.3" fill="currentColor"/><circle cx="8" cy="8" r="1.3" fill="currentColor"/><circle cx="12.5" cy="8" r="1.3" fill="currentColor"/></svg></button>' +
      `<span class="chat-queue-menu" role="menu"${q.open ? "" : " hidden"}>` +
      `<button type="button" class="chat-queue-action" role="menuitem" data-queue-edit="${q.index}"${off}>Edit</button>` +
      `<button type="button" class="chat-queue-action" role="menuitem" data-queue-cancel="${q.index}"${off}>Remove</button>` +
      "</span></span></span></li>";
  }

  return { askedHtml, deferredShellHtml, markerTurnHtml, nextHtml, pendingSendHtml, queueItemHtml, recapHtml, rewindListHtml, waitLineHtml };
}
