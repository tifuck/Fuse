// The Images window. Dependencies are live getters supplied by index.js.
export function create(deps) {
// One <dialog data-images-window> around the pictures the model viewed, oldest
// first: chat/images.js opens it as a modal and shows the picked one on the
// stage. The house dialog of the Protect secrets window, so it reads like the view.
function imagesWindowHtml(traces) {
    const esc = deps.escapeHtml;
    const count = traces.length;
    const thumbs = traces.map((trace, index) => {
      const image = deps.toolImage(trace);
      const src = image ? image.preview_url || `data:${image.mime};base64,${image.data}` : "";
      const path = String(trace.path || "");
      const name = path.split(/[\\/]/).pop() || "Image";
      const meta = [trace.host, deps.toolImageInfo(trace)].filter(Boolean).join(" · ");
      const pic = src ? `<img src="${esc(src)}" alt="" loading="lazy" decoding="async">` : '<span class="chat-images-gone">No preview</span>';
      return `<button type="button" class="chat-images-thumb" data-images-item="${index}" data-src="${esc(src)}" data-name="${esc(name)}" data-path="${esc(path)}" data-meta="${esc(meta)}" aria-label="${esc(`Image ${index + 1}: ${name}`)}" title="${esc(path || name)}">${pic}<b aria-hidden="true">${index + 1}</b></button>`;
    }).join("");
    const close = `<button type="button" class="chat-menu-close" data-images-close aria-label="Close" title="Close (Esc)">
          <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>
        </button>`;
    const step = (dir, label, d) => `<button type="button" class="chat-images-step is-${dir}" data-images-step="${dir === "prev" ? -1 : 1}" aria-label="${label}" title="${label}">
            <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"><path d="${d}" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
          </button>`;
    const body = count ? `<figure class="chat-images-stage">
        <div class="chat-images-frame">
          <img data-images-img alt="">
          <p class="chat-images-gone" data-images-gone hidden>This preview was not kept.</p>
          ${step("prev", "Previous image (←)", "M10 3.5L5.5 8l4.5 4.5")}
          ${step("next", "Next image (→)", "M6 3.5L10.5 8 6 12.5")}
        </div>
        <figcaption class="chat-images-caption">
          <span class="chat-images-name" data-images-name></span>
          <span class="chat-images-pos" data-images-pos></span>
          <span class="chat-images-path" data-images-path></span>
          <span class="chat-images-meta" data-images-meta></span>
        </figcaption>
      </figure>
      <div class="chat-images-strip" data-images-strip role="group" aria-label="Viewed images, oldest first">${thumbs}</div>`
      : '<p class="chat-images-empty">No images viewed in this chat yet. When the model views a picture, it shows up here.</p>';
    return `<dialog class="modal chat-secrets chat-images" aria-modal="true" aria-labelledby="chat-images-title" data-images-window>
      <header class="chat-secrets-head chat-images-head">
        <div>
          <h2 id="chat-images-title">Images</h2>
          <p data-images-sub>${count === 1 ? "1 image" : `${count} images`} viewed in this chat, oldest first.</p>
        </div>
        ${close}
      </header>
      ${body}
    </dialog>`;
  }

  return { imagesWindowHtml };
}
