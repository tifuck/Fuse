// chat.html links the stylesheet of what no first paint draws (themes/<id>/
// styles/deferred.css) with media="print", which never holds up first paint.
// Once it has loaded it applies to the screen, in its place in the cascade.
(() => {
  const link = document.querySelector("link[data-deferred-css]");
  if (!link) return;
  const apply = () => { link.media = "all"; };
  if (link.sheet) apply();
  else link.addEventListener("load", apply, { once: true });
})();
