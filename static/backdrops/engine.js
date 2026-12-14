// Engine: scene state, the frame runner, picker previews and sync.
// Verbatim extraction from static/chat-backdrop.js; chunk map: backdrop-manifest.json in the snapshot parent.

import { html, reduce } from "./env.js";
import { palette } from "./color.js";
import { SCENES, hasScene, isWallpaper, loadScene } from "./scenes.js";

function makeState(ctx, k) {
  return { ctx, pal: palette(), dpr: 0, w: 0, h: 0, k };
}

// —— Runner ——
const run = { kind: "", engine: null, canvas: null, ctx: null, raf: 0, timer: 0, last: 0, acc: 0, t: 0, state: null, listening: false, shown: true, w: 0, h: 0, dpr: 0, starting: 0, reveal: null };
let startSeq = 0;
// The timer wakes this much before a scene frame is due, so the display
// frame that follows it is the one that draws.
const EARLY = 0.004;

function stop() {
  if (run.raf) cancelAnimationFrame(run.raf);
  clearTimeout(run.timer);
  run.raf = 0;
  run.timer = 0;
  run.last = 0;
}

// One display frame per scene frame: a 12 fps scene sleeps through the rest.
// Nothing is scheduled while the tab or the canvas is out of sight.
function next() {
  if (run.raf || run.timer || document.hidden || !run.shown) return;
  const wake = () => {
    run.timer = 0;
    run.raf = requestAnimationFrame(frame);
  };
  const wait = run.last ? (1 / SCENES[run.kind].fps - run.acc - EARLY) * 1000 : 0;
  if (wait > 0) run.timer = setTimeout(wake, wait);
  else wake();
}

// The canvas covers the window, so its size is read only on a start or a
// resize (fresh): read every frame, it laid the page out each time. A canvas
// still hidden (a scene starting) has the scene's box.
const dprNow = () => Math.min(window.devicePixelRatio || 1, 1.5);
function readSize() {
  const box = run.canvas.hidden ? run.canvas.parentElement || run.canvas : run.canvas;
  run.w = box.clientWidth || window.innerWidth;
  run.h = box.clientHeight || window.innerHeight;
}

function measure(fresh) {
  const s = run.state;
  if (!s || !run.canvas) return false;
  const dpr = dprNow();
  if (fresh || !run.w) readSize();
  const { w, h } = run;
  if (w < 2 || h < 2) return false;
  const bw = Math.round(w * dpr);
  const bh = Math.round(h * dpr);
  if (run.canvas.width !== bw || run.canvas.height !== bh || run.dpr !== dpr) {
    run.canvas.width = bw;
    run.canvas.height = bh;
    run.dpr = dpr;
    run.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  // A state that start() already sized for this canvas is ready.
  if (s.w !== w || s.h !== h || s.dpr !== dpr) {
    Object.assign(s, { w, h, dpr });
    SCENES[run.kind].resize(s);
  }
  return true;
}

function frame(now) {
  run.raf = 0;
  const engine = SCENES[run.kind];
  if (!engine || !run.state) return;
  const sec = now / 1000;
  const dt = run.last ? Math.min(0.25, sec - run.last) : 0;
  run.last = sec;
  run.acc += dt;
  const budget = 1 / engine.fps;
  if (run.acc >= budget - EARLY || !run.t) {
    const step = Math.max(run.acc, budget);
    run.acc = 0;
    run.t += step;
    if (measure()) engine.draw(run.state, run.t, step);
  }
  next();
}

// A scene's setup and sizing take up to tens of milliseconds (a layered
// scene bakes each layer: s.bake), so start() runs them a step per idle
// moment and draws the first frame in the last one. Until then the canvas
// keeps what it shows (hidden on a first start: run.reveal shows it with
// that frame). A newer start, or another scene, ends one still going.
const idle = (fn) => (window.requestIdleCallback ? requestIdleCallback(fn, { timeout: 500 }) : setTimeout(fn, 0));

function start() {
  stop();
  const engine = SCENES[run.kind];
  if (!engine || !run.canvas) return;
  run.engine = engine;
  run.state = null;
  const id = ++startSeq;
  run.starting = id;
  const { kind, canvas } = run;
  const s = makeState(run.ctx, 1);
  s.bake = [];
  let t = 0;
  const steps = [
    () => {
      engine.setup?.(s);
      // Start mid-flight so the first frame already looks settled.
      t = 40 + Math.random() * 60;
      readSize();
      Object.assign(s, { w: run.w, h: run.h, dpr: dprNow() });
      if (s.w >= 2 && s.h >= 2) engine.resize(s);
      steps.unshift(...s.bake);
    },
    () => {
      delete s.bake;
      run.starting = 0;
      run.reveal?.();
      run.reveal = null;
      run.state = s;
      run.t = t;
      // The first frame draws on a cleared canvas.
      run.dpr = 0;
      if (!measure(true)) return;
      // Reduced motion holds one frame, so it should be a finished one.
      engine.warm?.(s, t, reduce.matches);
      engine.draw(s, t, 1 / engine.fps);
      if (reduce.matches) return;
      next();
    },
  ];
  const step = () => {
    if (run.starting !== id || run.kind !== kind || run.canvas !== canvas) return;
    steps.shift()();
    if (steps.length) idle(step);
  };
  step();
}

// A scene's setup, warm-up and first frame take up to a second, so they wait
// for the page: its load, the transcript of the chat it is opening (an idle
// moment comes sooner, while that is still on the wire), then an idle moment.
const settled = new Promise((resolve) => {
  if (document.readyState === "complete") resolve();
  else window.addEventListener("load", resolve, { once: true });
}).then(() => new Promise((resolve) => {
  const log = new URLSearchParams(location.search).get("t") && document.querySelector("[data-chat-log]");
  if (!log || log.childElementCount) return resolve();
  const done = () => {
    filled.disconnect();
    clearTimeout(timer);
    resolve();
  };
  const filled = new MutationObserver(done);
  const timer = setTimeout(done, 4000);
  filled.observe(log, { childList: true });
}));
const whenIdle = (fn) => settled.then(() => (window.requestIdleCallback ? requestIdleCallback(fn, { timeout: 1500 }) : setTimeout(fn, 200)));

function listen() {
  if (run.listening) return;
  run.listening = true;
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stop();
    else if (SCENES[run.kind] && run.state && !reduce.matches) next();
  });
  // A canvas that is not rendered (a hidden ancestor, no size) stops the loop too.
  if (typeof IntersectionObserver === "function") {
    run.watch = new IntersectionObserver((entries) => {
      for (const entry of entries) if (entry.target === run.canvas) run.shown = entry.isIntersecting;
      if (!run.shown) stop();
      else if (SCENES[run.kind] && run.state && !reduce.matches) next();
    });
  }
  let resizeFrame = 0;
  window.addEventListener("resize", () => {
    if (resizeFrame || !run.state) return;
    resizeFrame = requestAnimationFrame(() => {
      resizeFrame = 0;
      if (measure(true) && reduce.matches && SCENES[run.kind]) SCENES[run.kind].draw(run.state, run.t, 0.1);
    });
  });
  reduce.addEventListener?.("change", () => { if (SCENES[run.kind] && run.state) start(); });
}

// —— Custom backdrops ——
// A user's own document ("u-" + id, GET /backdrop/<id>): a sandboxed frame
// with an opaque origin, never focusable, never hit by the pointer.
const CUSTOM = /^u-[a-z0-9]{12}$/;
// Safe mode: /chat?nobackdrop loads no custom document, so one that hangs the
// page can still be switched off in Appearance.
const SAFE = new URLSearchParams(location.search).has("nobackdrop");
export const isCustom = (kind) => CUSTOM.test(kind || "");

function customFrame(kind) {
  const frame = document.createElement("iframe");
  frame.setAttribute("sandbox", "allow-scripts");
  frame.setAttribute("referrerpolicy", "no-referrer");
  frame.setAttribute("tabindex", "-1");
  frame.setAttribute("aria-hidden", "true");
  frame.title = "";
  frame.src = "/backdrop/" + kind.slice(2);
  return frame;
}

function syncFrame(scene, kind) {
  const frame = scene?.querySelector("iframe[data-chat-scene-frame]");
  if (!kind || SAFE) return frame?.remove();
  if (frame?.dataset.kind === kind) return;
  frame?.remove();
  const next = customFrame(kind);
  next.dataset.chatSceneFrame = "";
  next.dataset.kind = kind;
  scene.querySelector("[data-chat-scene-veil]")?.before(next) || scene.append(next);
}

// A custom card runs its document only while the card is on screen.
let framed = null;
function framePreview(el, on) {
  const frame = el.querySelector("iframe");
  if (!on || SAFE) return frame?.remove();
  if (!frame) el.append(customFrame(el.dataset.kind));
}

// —— Picker previews ——
// Each card shows a real, settled frame of its scene; the hovered card runs.
const previews = new Map();
let observer = null;
let seen = null;
const hover = { el: null, raf: 0, timer: 0, last: 0, acc: 0 };

function paintPreview(el) {
  const kind = el.dataset.kind;
  const engine = SCENES[kind];
  if (!engine) return;
  const w = el.clientWidth;
  const h = el.clientHeight;
  if (w < 8 || h < 4) return;
  let canvas = el.querySelector("canvas");
  if (!canvas) {
    canvas = document.createElement("canvas");
    el.append(canvas);
  }
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const s = makeState(ctx, engine.previewK || 0.5);
  Object.assign(s, { w, h, dpr });
  engine.setup?.(s);
  engine.resize(s);
  const t = 50;
  engine.warm?.(s, t, true);
  engine.draw(s, t, 1 / engine.fps);
  previews.set(el, { s, t, engine });
}

// Like the scene, a hovered card sleeps between its frames. It stops once
// the card is not rendered (the sheet closed under the pointer).
function hoverFrame(now) {
  hover.raf = 0;
  const entry = hover.el && previews.get(hover.el);
  if (!entry || document.hidden) return;
  if (hover.el.checkVisibility?.() === false) {
    hover.el = null;
    return;
  }
  const sec = now / 1000;
  const dt = hover.last ? Math.min(0.25, sec - hover.last) : 0;
  hover.last = sec;
  hover.acc += dt;
  const budget = 1 / entry.engine.fps;
  if (hover.acc >= budget - EARLY) {
    const step = Math.max(hover.acc, budget);
    hover.acc = 0;
    entry.t += step;
    entry.engine.draw(entry.s, entry.t, step);
  }
  hover.timer = setTimeout(() => {
    hover.timer = 0;
    hover.raf = requestAnimationFrame(hoverFrame);
  }, (budget - hover.acc - EARLY) * 1000);
}

function stopHover() {
  cancelAnimationFrame(hover.raf);
  clearTimeout(hover.timer);
  hover.raf = 0;
  hover.timer = 0;
  hover.last = 0;
  hover.acc = 0;
}

function hoverPreview(el) {
  if (hover.el === el) return;
  stopHover();
  hover.el = el;
  if (el && previews.has(el) && !reduce.matches && !document.hidden) hover.raf = requestAnimationFrame(hoverFrame);
}

export function scanPreviews(root = document) {
  for (const el of previews.keys()) {
    if (!el.isConnected) {
      if (hover.el === el) hoverPreview(null);
      previews.delete(el);
      observer?.unobserve(el);
    }
  }
  const els = root.querySelectorAll?.(".chat-backdrop-preview[data-kind]") || [];
  if (!observer && typeof ResizeObserver === "function" && typeof IntersectionObserver === "function") {
    // A card's scene loads when the card first comes into view; from then on
    // the card is sized, painted and repainted by the resize observer.
    seen = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        seen.unobserve(entry.target);
        loadScene(entry.target.dataset.kind).then(() => observer.observe(entry.target), () => {});
      }
    });
    observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const el = entry.target;
        const box = entry.contentRect;
        const prev = previews.get(el);
        if (box.width > 8 && (!prev || Math.abs(prev.s.w - el.clientWidth) > 1 || Math.abs(prev.s.h - el.clientHeight) > 1)) paintPreview(el);
      }
    });
    document.addEventListener("pointerover", (event) => {
      const card = event.target.closest?.(".ap-backdrop");
      hoverPreview(card ? card.querySelector(".chat-backdrop-preview[data-kind]") : null);
    });
    // Out of the window: no pointerover follows.
    document.addEventListener("pointerout", (event) => {
      if (!event.relatedTarget) hoverPreview(null);
    });
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) stopHover();
      else if (hover.el && hover.el.isConnected && previews.has(hover.el) && !reduce.matches && !hover.raf && !hover.timer) {
        hover.raf = requestAnimationFrame(hoverFrame);
      }
    });
  }
  for (const el of els) {
    if (isCustom(el.dataset.kind) && !el.dataset.fxObserved) {
      el.dataset.fxObserved = "1";
      if (typeof IntersectionObserver !== "function") {
        framePreview(el, true);
        continue;
      }
      framed ||= new IntersectionObserver((entries) => {
        for (const entry of entries) framePreview(entry.target, entry.isIntersecting);
      });
      framed.observe(el);
      continue;
    }
    if (!hasScene(el.dataset.kind) || el.dataset.fxObserved) continue;
    el.dataset.fxObserved = "1";
    if (observer) seen.observe(el);
    else loadScene(el.dataset.kind).then(() => paintPreview(el), () => {});
  }
}

// Only a theme change alters the scene's colors; Intensity, text size and
// the choice itself leave them as they are. The theme is <html>'s
// data-chat-theme plus a custom one's inline colors: those are compared on
// every call, the computed colors (a restyle of the page) once they change.
const INK = ["--ink", "--mist", "--mute", "--brass", "--steel"];
let ink = "";
let inkKey = "";
function themeInk() {
  const style = getComputedStyle(html);
  return INK.map((p) => style.getPropertyValue(p).trim()).join();
}
const themeKey = () => [html.dataset.chatTheme, ...INK.map((p) => html.style.getPropertyValue(p))].join();

function repaintPreviews() {
  for (const el of previews.keys()) {
    if (!el.isConnected) previews.delete(el);
    else paintPreview(el);
  }
}

// A custom color picker fires on every pointer move; repainting the scene
// and every preview card per tick made dragging it crawl. Recolor once the
// colors stop changing.
const SETTLE_MS = 150;
let settle = 0;

// chat-appearance.js calls this on every appearance change.
export function sync(scene, kind) {
  const key = themeKey();
  if (!ink) ink = themeInk();
  else if (key !== inkKey) {
    clearTimeout(settle);
    settle = setTimeout(() => {
      const next = themeInk();
      if (next === ink) return;
      ink = next;
      repaintPreviews();
      if (run.state || run.starting) start();
    }, SETTLE_MS);
  }
  inkKey = key;
  const canvas = scene && scene.querySelector("canvas[data-chat-scene-fx]");
  const animated = Boolean(canvas && !scene.hidden && hasScene(kind));
  const same = animated && (run.state || run.starting) && run.kind === kind && run.engine === SCENES[kind] && run.canvas === canvas;
  // A custom backdrop is a frame, not a canvas scene: one of the two runs.
  const custom = Boolean(scene && !scene.hidden && isCustom(kind));
  syncFrame(scene, custom ? kind : "");
  // Wallpapers (data-only specs, the landscape scenes and custom documents)
  // paint their own opaque ground: the CSS shows them at full strength,
  // without the centre mask and the veil.
  const dress = () => scene?.toggleAttribute("data-wallpaper", custom || isWallpaper(kind));
  if (!animated) {
    dress();
    stop();
    run.kind = kind || "";
    run.engine = null;
    run.state = null;
    run.starting = 0;
    if (canvas) canvas.hidden = true;
    return;
  }
  listen();
  if (same) return;
  stop();
  run.engine = null;
  run.state = null;
  run.starting = 0;
  if (run.canvas !== canvas) {
    if (run.canvas) run.watch?.unobserve(run.canvas);
    run.watch?.observe(canvas);
    run.shown = true;
  }
  run.canvas = canvas;
  run.ctx = canvas.getContext("2d");
  run.kind = kind;
  // The scene's module loads on first use and its first frame is drawn once
  // the page is idle. Until then the layers stay as they were (the CSS wash
  // and veil, or the previous scene's last frame), so nothing flashes.
  loadScene(kind).then(() => whenIdle(() => {
    if (run.kind !== kind || run.canvas !== canvas || run.state || run.starting || scene.hidden) return;
    run.reveal = () => {
      dress();
      canvas.hidden = false;
    };
    start();
  }), () => {});
}
