// highlight.js off the chat page's main thread, for its large code blocks
// (static/themes/<t>/markdown-syntax.js highlightCode). The first message
// names the versioned highlight.js the page loads; every later one is a block,
// { id, language, source }, answered with { id, html }: what hljs.highlight
// gives in the page, or null when it throws.
self.onmessage = ({ data }) => {
  if (data.hljs) {
    importScripts(data.hljs);
    return;
  }
  let html = null;
  try {
    html = self.hljs.highlight(data.source, { language: data.language, ignoreIllegals: true }).value;
  } catch (_) {}
  self.postMessage({ id: data.id, html });
};
