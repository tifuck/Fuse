// Attachments: pick, resize, render, drop.
import { S } from '../state.js';
import { escapeHtml } from '../core.js';
import { currentDraftKey, draftKey, newSession } from '../state.js';

// Console prints an ended background command or monitor as Claude Code's
// notice: 'Background command "<description>" completed · 12s'.

function dropAttachment(list, key, position) {
  return list.filter((att, i) => {
    const id = String(att.id || "");
    return id ? id !== key : i !== position;
  });
}

function isComposerPrintable(event) {
  return event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey;
}

const TEXT_EXTS = /\.(txt|md|markdown|csv|json|xml|html|htm|css|js|ts|py|rb|go|rs|java|c|h|cpp|sh|yml|yaml|toml|ini|log)$/i;

function readAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("Could not read " + (file.name || "file")));
    reader.readAsDataURL(file);
  });
}

function loadImage(url) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("Could not read image"));
    img.src = url;
  });
}

// app/chat_schema.py accepts these exact types. Browsers label source files
// differently across platforms, but we send their decoded text, not bytes.
function textMime(file, mime) {
  if (["text/plain", "text/markdown", "text/csv", "text/html", "application/json", "application/xml", "text/xml"].includes(mime)) return mime;
  return mime.startsWith("text/") || TEXT_EXTS.test(file.name || "") ? "text/plain" : "";
}

export function createAttachments(ctx) {
  const { context, input, net, picker, sidebar, sync, traces, ui } = ctx;
    function removeAttachment(index, key, position) {
    if (traces.runIsActive(S.activeRun) || S.sending) {
      picker.setHint("Wait for the reply to finish before changing attachments.", "warn");
      return;
    }
    if (!net.requireLive()) return;
    const msg = S.messages[index];
    if (!msg || msg.role !== "user") return;
    const atts = Array.isArray(msg.attachments) ? msg.attachments : [];
    if (!atts.length) return;
    const kept = dropAttachment(atts, key, position);
    if (kept.length === atts.length) return;
    const empties = !kept.length && !(msg.content || "").trim();
    sidebar.mutateTranscript(() => {
      const target = S.messages[index];
      if (!target || target.role !== "user") return;
      const rest = dropAttachment(Array.isArray(target.attachments) ? target.attachments : [], key, position);
      if (rest.length === (target.attachments || []).length) return;
      if (!rest.length && !(target.content || "").trim()) S.messages.splice(index, 1);
      else target.attachments = rest;
    }, empties ? "Removed the attachment and its empty message." : "Attachment removed. It will leave the model's context on the next turn.",
    { detach: msg.id, index: atts.findIndex(att => !kept.includes(att)) });
  }

    const ATTACH_CHARS = Number(S.config.limits && S.config.limits.attachment_chars) || 1500000;
    const ATTACH_TOTAL = Number(S.config.limits && S.config.limits.attachment_total) || 18000000;

    function renderAttachList() {
    if (!S.attachList) return;
    if (!S.pendingAttachments.length) {
      S.attachList.hidden = true;
      S.attachList.innerHTML = "";
      input.syncComposer();
      context.syncContextMeter();
      input.syncEmptyComposer();
      return;
    }
    S.attachList.hidden = false;
    S.attachList.innerHTML = S.pendingAttachments
      .map((att, index) => {
        const thumb =
          att.kind === "image" && att.data
            ? `<button type="button" class="chat-attach-thumb" data-image-preview="${escapeHtml(att.data)}" data-image-name="${escapeHtml(att.name || "")}" title="${escapeHtml(att.name || "")}" aria-label="Preview ${escapeHtml(att.name || "image")}"><img src="${escapeHtml(att.data)}" alt=""></button>`
            : `<span class="chat-attach-icon">${ui.FILE_CHIP_ICON}</span>`;
        return `<div class="chat-attach-chip">${thumb}<span>${escapeHtml(att.name || "File")}</span><button type="button" data-remove-attach="${index}" aria-label="Remove ${escapeHtml(att.name || "file")}">×</button></div>`;
      })
      .join("");
    input.syncComposer();
    context.syncContextMeter();
    input.syncEmptyComposer();
  }

    // The image's url and mime, and its pixel size, which the transcript lays
    // it out with before it loads (themes' user-turn.js).
    async function resizeImage(file, maxChars = ATTACH_CHARS) {
    const original = await readAsDataUrl(file);
    if (file.type === "image/gif" && original.length <= ATTACH_CHARS) {
      // Kept as sent (animated): decoded only for its size.
      const gif = await loadImage(original).catch(() => null);
      return { url: original, mime: "image/gif", width: gif?.width, height: gif?.height };
    }
    const img = await loadImage(original);
    const maxEdge = 1280;
    // PNG/WebP keep transparency and sharp text; re-encode only when too big.
    const keep = file.type === "image/png" || file.type === "image/webp";
    if (keep && original.length <= maxChars && Math.max(img.width || 0, img.height || 0) <= maxEdge) {
      return { url: original, mime: file.type, width: img.width, height: img.height };
    }
    const scale = Math.min(1, maxEdge / Math.max(img.width || 1, img.height || 1));
    const width = Math.max(1, Math.round((img.width || 1) * scale));
    const height = Math.max(1, Math.round((img.height || 1) * scale));
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("Could not process image");
    // JPEG has no alpha: without a fill, transparent pixels turn black.
    ctx.fillStyle = "#fff";
    ctx.fillRect(0, 0, width, height);
    ctx.drawImage(img, 0, 0, width, height);
    let quality = 0.84;
    let url = canvas.toDataURL("image/jpeg", quality);
    while (url.length > maxChars && quality > 0.5) {
      quality -= 0.08;
      url = canvas.toDataURL("image/jpeg", quality);
    }
    if (url.length > ATTACH_CHARS) throw new Error((file.name || "Image") + " is too large after shrinking");
    return { url, mime: "image/jpeg", width, height };
  }

    async function fileToAttachment(file, maxImageChars) {
    const mime = (file.type || "").toLowerCase();
    const name = (file.name || "attachment").slice(0, 200);
    if (mime.startsWith("image/") || /\.(png|jpe?g|gif|webp)$/i.test(name)) {
      const data = await resizeImage(file, maxImageChars);
      const att = { id: newSession(), name, mime: data.mime, kind: "image", data: data.url };
      if (data.width > 0 && data.height > 0) Object.assign(att, { width: data.width, height: data.height });
      return att;
    }
    if (mime === "application/pdf" || /\.pdf$/i.test(name)) {
      const url = await readAsDataUrl(file);
      if (url.length > ATTACH_CHARS) throw new Error((name || "PDF") + " is too large (about 1 MB max)");
      return { id: newSession(), name, mime: "application/pdf", kind: "file", data: url };
    }
    const type = textMime(file, mime);
    if (type) {
      const text = await file.text();
      if (text.length > 200000) throw new Error((name || "File") + " is too long");
      return { id: newSession(), name, mime: type, kind: "text", data: text };
    }
    throw new Error("Attach an image, PDF, or text file.");
  }

    async function addFiles(fileList) {
    const files = [...(fileList || [])];
    if (!files.length) return;
    // Reading a file is async: the chat may change, and a second paste may
    // run concurrently. Resolve the target list and the limit after the await.
    // Keyed like every draft: an unsent project session is not the plain new chat.
    const initial = draftKey();
    const gen = S.generation;
    const target = () => {
      const origin = currentDraftKey(initial);
      const key = draftKey();
      // Same composer when the unsent chat became a thread without navigating.
      const created = gen === S.generation && currentDraftKey(S.createdFrom?.key) === origin && S.createdFrom.id === key;
      if (origin === key || created) return S.pendingAttachments;
      if (!S.draftFiles.has(origin)) S.draftFiles.set(origin, []);
      return S.draftFiles.get(origin);
    };
    const full = () => {
      if (target().length < S.ATTACH_MAX) return false;
      picker.setHint("Up to " + S.ATTACH_MAX + " attachments per message.", "warn");
      return true;
    };
    for (const file of files) {
      if (full()) break;
      try {
        // The first few images keep their full size; a big batch is shrunk so all of it fits.
        const att = await fileToAttachment(file, target().length < 4 ? ATTACH_CHARS : ATTACH_CHARS / 2);
        if (full()) break;
        if (target().reduce((sum, item) => sum + (item.data || "").length, att.data.length) > ATTACH_TOTAL) {
          throw new Error("One message holds up to " + Math.floor(ATTACH_TOTAL / 1e6) + " MB of attachments");
        }
        target().push(att);
      } catch (error) {
        sync.showFailure("Could not attach file", error);
      }
    }
    renderAttachList();
    context.warnTextOnlyModel();
  }

  return {
    addFiles,
    resizeImage,
    removeAttachment,
    renderAttachList,
    isComposerPrintable,
  };
}

export { isComposerPrintable };
