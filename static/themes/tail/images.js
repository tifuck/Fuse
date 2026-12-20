// The Images window. Dependencies are live getters supplied by index.js.
export function create(deps) {
// One <dialog data-images-window>: a grid two pictures wide of every picture
// the model viewed, oldest at the top like the chat, and a preview over it.
// chat/images.js opens it as a modal, adds the tiles (imagesTileHtml) and
// fills the preview by the data-images-* hooks. The house dialog of the
// Protect secrets window, so it reads like the view.
function imagesWindowHtml() {
    const icon = (d, size = 14) => `<svg viewBox="0 0 16 16" width="${size}" height="${size}" aria-hidden="true"><path d="${d}" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
    const step = (dir, label, d) => `<button type="button" class="chat-images-step is-${dir}" data-images-step="${dir === "prev" ? -1 : 1}" aria-label="${label}" title="${label}">${icon(d, 16)}</button>`;
    return `<dialog class="modal chat-secrets chat-images" aria-modal="true" aria-labelledby="chat-images-title" data-images-window>
      <header class="chat-secrets-head chat-images-head">
        <div>
          <h2 id="chat-images-title">Images</h2>
          <p data-images-sub></p>
        </div>
        <button type="button" class="chat-menu-close" data-images-close aria-label="Close" title="Close (Esc)">${icon("M3.5 3.5l9 9M12.5 3.5l-9 9")}</button>
      </header>
      <div class="chat-images-body">
        <div class="chat-images-tabs" data-images-tabs role="group" aria-label="Viewed by" hidden></div>
        <div class="chat-images-grid" data-images-grid role="list" aria-label="Viewed images, oldest first"></div>
        <p class="chat-images-empty" data-images-empty hidden>No images viewed in this chat yet. When the model views a picture, it shows up here.</p>
        <figure class="chat-images-preview" data-images-preview tabindex="-1" hidden>
          <div class="chat-images-bar">
            <button type="button" class="chat-images-back" data-images-back title="Back to all images (Esc)">${icon("M10 3.5L5.5 8l4.5 4.5")}<span>All images</span></button>
            <span class="chat-images-pos" data-images-pos></span>
          </div>
          <div class="chat-images-frame">
            <img data-images-img alt="">
            <p class="chat-images-gone" data-images-gone hidden>This preview was not kept.</p>
            ${step("prev", "Previous image (←)", "M10 3.5L5.5 8l4.5 4.5")}
            ${step("next", "Next image (→)", "M6 3.5L10.5 8 6 12.5")}
          </div>
          <figcaption class="chat-images-caption">
            <span class="chat-images-name" data-images-name></span>
            <span class="chat-images-path" data-images-path></span>
            <span class="chat-images-meta" data-images-meta></span>
          </figcaption>
        </figure>
      </div>
    </dialog>`;
  }

  // The agent tabs over the grid: All, then each agent that viewed any.
  function imagesTabsHtml(tabs, active) {
    const esc = deps.escapeHtml;
    return tabs.map((tab) => `<button type="button" class="chat-images-tab" data-images-tab="${esc(tab.key)}" aria-pressed="${tab.key === active}" title="${esc(tab.label)}"><span>${esc(tab.label)}</span><b>${tab.count}</b></button>`).join("");
  }

  // One picture in the grid; its data-* carry what the preview shows.
  // source names the agent that viewed it, in a tab that mixes several.
  function imagesTileHtml(trace, index, source = "") {
    const esc = deps.escapeHtml;
    const image = deps.toolImage(trace);
    const src = image ? image.preview_url || `data:${image.mime};base64,${image.data}` : "";
    const path = String(trace.path || "");
    const name = path.split(/[\\/]/).pop() || "Image";
    const meta = [source, trace.host, deps.toolImageInfo(trace)].filter(Boolean).join(" · ");
    const pic = src ? `<img src="${esc(src)}" alt="" loading="lazy" decoding="async">` : '<span class="chat-images-gone">No preview</span>';
    return `<button type="button" class="chat-images-tile" role="listitem" data-images-item="${index}" data-src="${esc(src)}" data-name="${esc(name)}" data-path="${esc(path)}" data-meta="${esc(meta)}" aria-label="${esc(`Image ${index + 1}: ${name}`)}" title="${esc(path || name)}">
        <span class="chat-images-pic">${pic}</span>
        <span class="chat-images-label"><b>${index + 1}</b><span>${esc(name)}</span></span>${source ? `
        <span class="chat-images-src">${esc(source)}</span>` : ""}
      </button>`;
  }

  return { imagesWindowHtml, imagesTabsHtml, imagesTileHtml };
}
