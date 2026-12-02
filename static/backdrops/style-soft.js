// Soft: painted light. Smooth gradients, blurred forms, glows and haze, no
// hard edges. Moving light is painted into small soft() buffers and
// stretched over a baked ground; glows are pre-rendered sprites.

import { seeded, noise, hash } from "./noise.js";
import { TAU, clamp01, layer, soft, rgba } from "./art.js";

const wrap = (v, m) => ((v % m) + m) % m;
const ease = (v) => v * v * (3 - 2 * v);
// Fade toward the quiet centre: 1 at the sides, `floor` in the middle.
const sides = (x, floor) => floor + (1 - floor) * (1 - Math.exp(-(((x - 0.5) / 0.22) ** 2)));
const unitOf = (s) => Math.min(s.w, s.h) / 900 / Math.sqrt(s.k || 1);

// A soft buffer whose context draws in CSS px of the scene.
function buffer(s, scale = Math.max(2, Math.min(8, Math.round(Math.min(s.w, s.h) / 100)))) {
  const [c, g] = soft(s, scale);
  g.setTransform(c.width / s.w, 0, 0, c.height / s.h, 0, 0);
  return { c, g };
}

// Faint static grain, baked into grounds so stretched gradients do not band.
let grainTile = null;
function grain(g, s, amount) {
  if (!grainTile) {
    grainTile = document.createElement("canvas");
    grainTile.width = grainTile.height = 128;
    const x = grainTile.getContext("2d");
    const img = x.createImageData(128, 128);
    const r = seeded(9001);
    for (let i = 0; i < img.data.length; i += 4) {
      const v = r() < 0.5 ? 0 : 255;
      img.data[i] = img.data[i + 1] = img.data[i + 2] = v;
      img.data[i + 3] = Math.round(r() * 255);
    }
    x.putImageData(img, 0, 0);
  }
  const p = g.createPattern(grainTile, "repeat");
  if (p.setTransform && typeof DOMMatrix === "function") p.setTransform(new DOMMatrix().scale(1 / s.dpr));
  g.save();
  g.globalAlpha = amount;
  g.fillStyle = p;
  g.fillRect(0, 0, s.w, s.h);
  g.restore();
}

function ground(s, stops, paint, amount = 0.035) {
  const [c, g] = layer(s);
  const lg = g.createLinearGradient(0, 0, 0, s.h);
  for (const [o, col] of stops) lg.addColorStop(o, col);
  g.fillStyle = lg;
  g.fillRect(0, 0, s.w, s.h);
  paint?.(g);
  grain(g, s, amount);
  return c;
}

// Pre-rendered radial glows, cached by colour and profile.
const GAUSS = [[0, 1], [0.2, 0.8], [0.42, 0.42], [0.65, 0.14], [0.85, 0.03], [1, 0]];
const sprites = new Map();
function glow(hex, stops = GAUSS, size = 64, key = "") {
  const id = hex + key + size;
  if (sprites.has(id)) return sprites.get(id);
  const c = document.createElement("canvas");
  c.width = c.height = size;
  const g = c.getContext("2d");
  const r = size / 2;
  const rg = g.createRadialGradient(r, r, 0, r, r, r);
  for (const [o, a] of stops) rg.addColorStop(o, rgba(hex, a));
  g.fillStyle = rg;
  g.fillRect(0, 0, size, size);
  sprites.set(id, c);
  return c;
}

// A wide hazy blur of something drawn small: paint at 1/scale, stretch up.
function blurred(s, scale, paint) {
  const c = document.createElement("canvas");
  c.width = Math.max(2, Math.ceil(s.w / scale));
  c.height = Math.max(2, Math.ceil(s.h / scale));
  const g = c.getContext("2d");
  g.setTransform(c.width / s.w, 0, 0, c.height / s.h, 0, 0);
  paint(g);
  return c;
}

function ridge(g, s, y, amp, f, ph, fill) {
  g.beginPath();
  g.moveTo(0, s.h);
  for (let i = 0; i <= 48; i += 1) {
    const u = i / 48;
    g.lineTo(u * s.w, s.h * (y - amp * (0.6 * Math.sin(u * TAU * f + ph) + 0.4 * Math.sin(u * TAU * f * 2.3 + ph * 1.7))));
  }
  g.lineTo(s.w, s.h);
  g.closePath();
  g.fillStyle = fill;
  g.fill();
}

// The still picture (ground plus stretched soft light) changes so slowly
// that one horizontal band of it is repainted per frame, cycling through
// the screen; small sprites on top repaint their old box and redraw. On a
// canvas without a GPU a full smoothed stretch costs several ms a frame.
function settle(s, layers) {
  s.layers = layers;
  s.bands = Math.max(1, Math.ceil((s.w * s.h * s.dpr * s.dpr) / 150000));
  s.band = 0;
  s.full = true;
  s.dirty = [];
}

// Whether the band present() paints next reaches rows y0..y1, so light that
// lives only there can skip its repaint (sprite boxes accept a stale frame).
function due(s, y0, y1) {
  if (s.full) return true;
  const a = (s.h * s.band) / s.bands;
  const b = (s.h * (s.band + 1)) / s.bands;
  return b > y0 && a < y1;
}

function base(s, x0, y0, x1, y1) {
  const { ctx, dpr } = s;
  const a = Math.max(0, Math.floor(x0 * dpr)) / dpr;
  const b = Math.max(0, Math.floor(y0 * dpr)) / dpr;
  const c = Math.min(Math.round(s.w * dpr), Math.ceil(x1 * dpr)) / dpr;
  const d = Math.min(Math.round(s.h * dpr), Math.ceil(y1 * dpr)) / dpr;
  if (c <= a || d <= b) return;
  ctx.save();
  ctx.beginPath();
  ctx.rect(a, b, c - a, d - b);
  ctx.clip();
  for (const [img, x, y, w, h] of s.layers) ctx.drawImage(img, x, y, w, h);
  ctx.restore();
}

// sprites: [img, x, y, r, alpha]; drawn additively.
function present(s, sprites) {
  const { ctx, w, h } = s;
  if (s.full) {
    s.full = false;
    base(s, 0, 0, w, h);
  } else {
    const i = s.band;
    s.band = (i + 1) % s.bands;
    base(s, 0, (h * i) / s.bands, w, (h * (i + 1)) / s.bands);
    for (const r of s.dirty) base(s, r[0], r[1], r[2], r[3]);
  }
  s.dirty = [];
  ctx.globalCompositeOperation = "lighter";
  for (const [img, x, y, r, a] of sprites) {
    if (a <= 0.003) continue;
    sprite(img, ctx, x, y, r, a);
    s.dirty.push([x - r - 1, y - r - 1, x + r + 1, y + r + 1]);
  }
  ctx.globalAlpha = 1;
  ctx.globalCompositeOperation = "source-over";
}

function sprite(img, g, x, y, r, a) {
  if (a <= 0.003) return;
  g.globalAlpha = a;
  g.drawImage(img, x - r, y - r, r * 2, r * 2);
}

// Points that stay mostly near the sides and corners.
function edgePoints(seed, n, yMax = 1) {
  const r = seeded(seed);
  const out = [];
  while (out.length < n) {
    const x = r();
    const y = r() * yMax;
    const d = Math.max(Math.abs(x - 0.5) * 2, Math.abs(y - 0.5) * 2);
    if (r() < d ** 1.6 + 0.08) out.push({ x, y, a: r(), z: r(), ph: r() * TAU });
  }
  return out;
}

// —— Auroras ——
// Photographic auroras. A curtain is a lower edge sweeping across the sky
// with fine rays rising from it: a hot, almost white-green foot, saturated
// green above it, fading upward into red or violet where the air thins. It
// is drawn as a run of parallelograms, each mapping a slice of a baked ray
// texture (rays of varying length, coloured by height) onto the sky; the far
// end of a curtain is lower and shorter than the near end, as a band seen in
// perspective. The rays travel along the curtain while bright patches drift
// through it. Everything adds light, so folds and overlaps burn brighter. Two
// blurred copies, one tight and one wide, are the glow that fills the sky
// around a curtain; stars are baked sharp.


// Periodic 1D value noise over [0, 1): `cells` lattice points, wrapping.
function loop1(x, cells, seed) {
  const f = x * cells;
  const i = Math.floor(f);
  const u = ease(f - i);
  const a = hash(i % cells, seed);
  const b = hash((i + 1) % cells, seed);
  return a + (b - a) * u;
}

// Light at height p (0 at the lower edge, 1 at the top of the texture).
// Channels may pass 1: the texture clips them, which whitens the hot foot.
// A palette may add a third colour between foot and crown (mid).
function emission(pal, p) {
  const on = ease(clamp01(p / 0.07));
  const body = on * (0.85 * Math.exp(-p * 12) + 0.85 * Math.exp(-p * pal.decay));
  const core = on * 0.9 * Math.exp(-p * 24);
  const crown = pal.crownA * Math.exp(-(((p - pal.crownAt) / pal.crownW) ** 2));
  const hem = (pal.hemA || 0) * Math.exp(-(((p - 0.012) / 0.02) ** 2));
  const mid = (pal.midA || 0) * Math.exp(-(((p - pal.midAt) / pal.midW) ** 2));
  const hot = pal.core || [0.55, 1, 0.8];
  return [0, 1, 2].map((i) => pal.foot[i] * body + hot[i] * core + pal.crown[i] * crown + (pal.hem ? pal.hem[i] * hem : 0) + (pal.mid ? pal.mid[i] * mid : 0));
}

// Rays of varying strength and length across the texture, which wraps: its
// last columns repeat the first, so any slice up to that pad wide is whole.
// c.rw is the width that wraps. A picker card takes a quarter-size one.
const rayTextures = new Map();
function rayTexture(pal, seed, small) {
  const id = JSON.stringify(pal) + seed + (small ? "s" : "");
  if (rayTextures.has(id)) return rayTextures.get(id);
  const RAY_W = small ? 1024 : 2048;
  const RAY_H = small ? 128 : 256;
  const c = document.createElement("canvas");
  c.rw = RAY_W;
  c.width = RAY_W + RAY_W / 16;
  c.height = RAY_H;
  const g = c.getContext("2d");
  const img = g.createImageData(c.width, RAY_H);
  const d = img.data;
  const ray = new Float32Array(RAY_W);
  const len = new Float32Array(RAY_W);
  const foot = new Float32Array(RAY_W);
  const table = Array.from({ length: 512 }, (_, i) => emission(pal, i / 511 - 0.1));
  for (let x = 0; x < RAY_W; x += 1) {
    const u = x / RAY_W;
    const n = 0.46 * loop1(u, 23, seed) + 0.3 * loop1(u, 67, seed + 1) + 0.24 * loop1(u, 181, seed + 2);
    const fine = 0.6 + 0.4 * loop1(u, 521, seed + 3);
    ray[x] = 0.34 + 0.66 * clamp01((n - 0.24) * 2.1) ** 1.3 * fine;
    len[x] = 0.6 + 0.4 * (0.7 * loop1(u, 13, seed + 4) + 0.3 * loop1(u, 43, seed + 5));
    foot[x] = 0.03 * (0.7 * loop1(u, 31, seed + 6) + 0.3 * loop1(u, 89, seed + 7)) ** 2;
  }
  for (let y = 0; y < RAY_H; y += 1) {
    const p = 1 - (y + 0.5) / RAY_H;
    for (let x = 0; x < c.width; x += 1) {
      const k = x % RAY_W;
      const l = len[k];
      const [r, gr, b] = table[Math.max(0, Math.min(511, Math.round((p - foot[k] + 0.1) * 511)))];
      // Long rays keep their light further up; short ones die near the foot.
      const v = ray[k] * (1 - ease(clamp01((p - l * 0.2) / (l * 0.8))));
      const R = r * v;
      const G = gr * v;
      const B = b * v;
      const a = Math.min(1, Math.max(R, G, B));
      if (a < 0.004) continue;
      const o = (y * c.width + x) * 4;
      d[o] = Math.min(255, (R / a) * 255);
      d[o + 1] = Math.min(255, (G / a) * 255);
      d[o + 2] = Math.min(255, (B / a) * 255);
      d[o + 3] = a * 255;
    }
  }
  g.putImageData(img, 0, 0);
  rayTextures.set(id, c);
  return c;
}

// A lower edge sweeping across the sky, in screen fractions, from its far
// end (u = 0) to its near end: folds (x doubling back on itself, the near
// side of a fold hanging lower), a sag toward the ends and slow waves, all
// drifting with t. On a tall screen the wiggles flatten, or they would read
// as peaks.
const sweep = ({ x0, x1, y, tilt = 0, sag = 0, fold = 0, ff = 1, fv = 0, curl = fold * 0.35, wave = 0, wf = 1, wv = 0, ph = 0 }) => (u, t, s) => [
  s.w * (x0 + (x1 - x0) * u + fold * Math.sin(TAU * (u * ff + t * fv) + ph)),
  s.h * (y + tilt * (u - 0.5) + sag * (2 * u - 1) ** 2 + Math.min(1, s.w / s.h) * (wave * Math.sin(TAU * (u * wf - t * wv) + ph * 1.7) + 0.005 * Math.sin(TAU * (u * 9 - t * 0.02) + ph * 3) - curl * Math.cos(TAU * (u * ff + t * fv) + ph))),
];
// Overhead: the lower edge circles a pole above the screen (radius in screen
// heights, angles in turns, a quarter turn straight down).
const ring = ({ r, a0, a1, fold = 0, ff = 1, fv = 0, wave = 0, wf = 1, wv = 0, ph = 0 }, pole) => (u, t, s) => {
  const a = TAU * (a0 + (a1 - a0) * u + fold * Math.sin(TAU * (u * ff + t * fv) + ph));
  const rr = s.h * r * (1 + wave * Math.sin(TAU * (u * wf - t * wv) + ph * 1.7));
  return [s.w * pole[0] + rr * Math.cos(a), s.h * pole[1] + rr * Math.sin(a)];
};

function curtain(s, g, c, k, t, o) {
  const { w, h, bx, by, xs, ys } = s;
  const n = c.n || 80;
  const tex = s.tex[k];
  const RAY_W = tex.rw;
  const RAY_H = tex.height;
  for (let j = 0; j <= n; j += 1) {
    const p = c.path(j / n, t, s);
    xs[j] = p[0];
    ys[j] = p[1];
  }
  const span = RAY_W * (c.rays || 1.2);
  const sw = span / n;
  const off = (t * 7 + k * 611) * (RAY_W / 2048);
  const [far, near] = c.near || [1, 1];
  for (let j = 0; j < n; j += 1) {
    const u = (j + 0.5) / n;
    const x0 = xs[j];
    const y0 = ys[j];
    const x1 = xs[j + 1];
    const y1 = ys[j + 1];
    const xm = (x0 + x1) / 2;
    const ym = (y0 + y1) / 2;
    if (xm < -w * 0.1 || xm > w * 1.1) continue;
    const env = ease(clamp01(u / 0.14)) * ease(clamp01((1 - u) / 0.14));
    const depth = far + (near - far) * ease(u);
    const H = c.hgt * h * depth * (0.5 + 0.5 * env) * (0.72 + 0.56 * noise(u * 3 - t * 0.012, k * 9.7 + 3));
    let ux = 0;
    let uy = -1;
    if (o.pole) {
      const dx = o.pole[0] * w - xm;
      const dy = o.pole[1] * h - ym;
      const dd = Math.hypot(dx, dy) || 1;
      ux = dx / dd;
      uy = dy / dd;
    }
    const vx = ux * H;
    const vy = uy * H;
    if (Math.max(y0, y1, y0 + vy, y1 + vy) < 0 || Math.min(y0, y1, y0 + vy, y1 + vy) > h) continue;
    const patch = noise(u * (c.patch || 4) + t * 0.035, k * 7.1 + t * 0.02);
    const a = c.a * env * (0.7 + 0.9 * patch * patch) * sides(xm / w, o.calm);
    if (a < 0.008) continue;
    g.globalAlpha = Math.min(1, a * 1.2);
    g.setTransform((bx * (x1 - x0)) / sw, (by * (y1 - y0)) / sw, (-bx * vx) / RAY_H, (-by * vy) / RAY_H, bx * (x0 + vx), by * (y0 + vy));
    g.drawImage(tex, wrap(off + (j / n) * span, RAY_W), 0, sw, RAY_H, 0, 0, sw, RAY_H);
  }
}

const twinkles = (s, t, img, list, r) => list.map((p) => [img, p.x * s.w, p.y * s.h, r, 0.1 + 0.22 * (0.5 + 0.5 * Math.sin(t * (0.35 + p.a * 0.3) + p.ph)) ** 2]);

const STAR_TINTS = ["#a8c2ff", "#cfdcff", "#f4f7ff", "#f4f7ff", "#fff2dc", "#ffd6ad"];

// Many faint stars, a few bright ones with a halo, crowding into the Milky
// Way when there is one and dimming toward the horizon.
function starfield(g, s, seed, density, mw) {
  const { w, h } = s;
  const r = seeded(seed);
  const n = Math.round((w * h) / density);
  const size = Math.max(0.7, Math.min(1.3, Math.min(w, h) / 900));
  const m = Math.max(w, h);
  for (let i = 0; i < n; i += 1) {
    let x = r() * w;
    let y = r() * h;
    if (mw && r() < 0.4) {
      const q = r();
      const off = (r() + r() + r() - 1.5) * mw.wd * m;
      const len = Math.hypot((mw.x1 - mw.x0) * w, (mw.y1 - mw.y0) * h) || 1;
      x = (mw.x0 + (mw.x1 - mw.x0) * q) * w - (((mw.y1 - mw.y0) * h) / len) * off;
      y = (mw.y0 + (mw.y1 - mw.y0) * q) * h + (((mw.x1 - mw.x0) * w) / len) * off;
    }
    const b = r() ** 8;
    const tint = STAR_TINTS[Math.floor(r() * STAR_TINTS.length)];
    const a = (0.16 + 0.84 * Math.min(1, b * 2.6 + r() * 0.3)) * (0.3 + 0.7 * clamp01((1 - y / h) * 4));
    const rad = (0.32 + 1.05 * b) * size;
    if (b > 0.45) sprite(glow(tint), g, x, y, rad * 7, a * 0.4);
    g.globalAlpha = a;
    g.fillStyle = tint;
    g.beginPath();
    g.arc(x, y, rad, 0, TAU);
    g.fill();
  }
  g.globalAlpha = 1;
}

// The Milky Way: a soft band of clumped light split by a dark dust rift,
// painted small per pixel and stretched.
function milkyWay(g, s, mw) {
  const { w, h } = s;
  const sc = Math.max(3, Math.round(Math.min(w, h) / 200));
  const c = document.createElement("canvas");
  c.width = Math.ceil(w / sc);
  c.height = Math.ceil(h / sc);
  const x = c.getContext("2d");
  const img = x.createImageData(c.width, c.height);
  const d = img.data;
  const ax = mw.x0 * w;
  const ay = mw.y0 * h;
  const L = Math.hypot(mw.x1 * w - ax, mw.y1 * h - ay) || 1;
  const tx = (mw.x1 * w - ax) / L;
  const ty = (mw.y1 * h - ay) / L;
  const wd = mw.wd * Math.max(w, h);
  const f = 5 / Math.max(w, h);
  for (let j = 0; j < c.height; j += 1) {
    for (let i = 0; i < c.width; i += 1) {
      const X = (i + 0.5) * sc;
      const Y = (j + 0.5) * sc;
      const along = (X - ax) * tx + (Y - ay) * ty;
      const q = ((X - ax) * -ty + (Y - ay) * tx) / wd - 0.5 * (noise(along * f * 0.6, 3.3) - 0.5);
      const body = Math.exp(-q * q * 1.5);
      if (body < 0.02) continue;
      const clump = 0.45 * noise(X * f * 2, Y * f * 2) + 0.35 * noise(X * f * 6, Y * f * 6 + 9) + 0.2 * noise(X * f * 16, Y * f * 16 + 4);
      const lane = Math.exp(-(((q - 0.15 - 0.5 * (noise(along * f, 7) - 0.5)) / 0.16) ** 2)) * clamp01(noise(X * f * 5 + 20, Y * f * 5) * 1.6 - 0.3);
      const v = mw.a * body * (0.3 + 1.1 * clump * clump) * (1 - 0.6 * lane);
      const o = (j * c.width + i) * 4;
      d[o] = 150 + 95 * body;
      d[o + 1] = 165 + 60 * body;
      d[o + 2] = 215 - 15 * body;
      d[o + 3] = Math.min(255, v * 255);
    }
  }
  x.putImageData(img, 0, 0);
  g.save();
  g.globalCompositeOperation = "lighter";
  g.imageSmoothingQuality = "high";
  g.drawImage(c, 0, 0, w, h);
  g.restore();
}

function small(of, div) {
  const c = document.createElement("canvas");
  c.width = Math.max(2, Math.ceil(of.width / div));
  c.height = Math.max(2, Math.ceil(of.height / div));
  const g = c.getContext("2d");
  g.imageSmoothingQuality = "high";
  return { c, g };
}

function auroraScene(given) {
  const o = { horizonA: 0.28, stars: 480, calm: 0.8, bloom: 0.45, wide: 1.2, ...given };
  return {
    fps: 20,
    wallpaper: true,
    scheme: "dark",
    previewK: 0.4,
    resize(s) {
      const { w, h } = s;
      s.ground = ground(s, o.sky, (g) => {
        const hz = g.createLinearGradient(0, h * 0.6, 0, h);
        hz.addColorStop(0, rgba(o.horizon, 0));
        hz.addColorStop(1, rgba(o.horizon, o.horizonA));
        g.fillStyle = hz;
        g.fillRect(0, h * 0.6, w, h * 0.4);
        if (o.milky) milkyWay(g, s, o.milky);
        starfield(g, s, o.seed, o.stars, o.milky);
      }, 0.03);
      s.raw = buffer(s, Math.max(2, Math.min(w, h) / 450));
      s.bx = s.raw.c.width / w;
      s.by = s.raw.c.height / h;
      s.halo = small(s.raw.c, 4);
      s.wide = small(s.halo.c, 4);
      s.xs = new Float32Array(121);
      s.ys = new Float32Array(121);
      s.tex = o.curtains.map((c) => rayTexture(c.pal || o.pal, o.seed, s.k < 1));
      s.twinkle = edgePoints(o.seed + 1, 8, 0.7);
      glow("#eef2ff");
    },
    // Unlike the other soft scenes, every frame repaints the whole screen:
    // the rays move too much for a banded repaint. The light is painted at
    // half size and its two glows smaller still, each stretched back over
    // the one before, so a frame is two full-size drawImage calls.
    draw(s, t) {
      const { ctx, w, h } = s;
      const { g, c } = s.raw;
      const { halo, wide } = s;
      g.setTransform(1, 0, 0, 1, 0, 0);
      g.clearRect(0, 0, c.width, c.height);
      g.globalCompositeOperation = "lighter";
      o.curtains.forEach((cu, k) => curtain(s, g, cu, k, t, o));
      g.setTransform(1, 0, 0, 1, 0, 0);
      halo.g.globalCompositeOperation = "copy";
      halo.g.globalAlpha = 1;
      halo.g.drawImage(c, 0, 0, halo.c.width, halo.c.height);
      wide.g.globalCompositeOperation = "copy";
      wide.g.drawImage(halo.c, 0, 0, wide.c.width, wide.c.height);
      halo.g.globalCompositeOperation = "lighter";
      halo.g.globalAlpha = o.wide;
      halo.g.drawImage(wide.c, 0, 0, halo.c.width, halo.c.height);
      g.globalAlpha = o.bloom;
      g.drawImage(halo.c, 0, 0, c.width, c.height);
      g.globalAlpha = 1;
      g.globalCompositeOperation = "source-over";
      ctx.drawImage(s.ground, 0, 0, w, h);
      ctx.globalCompositeOperation = "lighter";
      ctx.drawImage(c, 0, 0, w, h);
      const img = glow("#eef2ff");
      for (const [, x, y, r, a] of twinkles(s, t, img, s.twinkle, 3 * Math.max(0.6, unitOf(s)))) sprite(img, ctx, x, y, r, a);
      ctx.globalAlpha = 1;
      ctx.globalCompositeOperation = "source-over";
    },
  };
}

// Oxygen green, a little red where the rays end.
const GREEN = { foot: [0.08, 1, 0.38], decay: 2.4, crown: [0.9, 0.1, 0.42], crownAt: 0.7, crownW: 0.2, crownA: 0.32, hem: [1, 0.3, 0.7] };

// One great band from the far horizon, lower left, rising to tower on the
// right; a fainter one behind it.
export const aurora = auroraScene({
  seed: 701,
  sky: [[0, "#01040c"], [0.5, "#041020"], [0.85, "#061a26"], [1, "#0a2630"]],
  horizon: "#1f8a62",
  horizonA: 0.3,
  stars: 520,
  calm: 0.8,
  bloom: 0.45,
  wide: 1.2,
  pal: GREEN,
  curtains: [
    { path: sweep({ x0: 1.2, x1: -0.15, y: 0.34, tilt: -0.14, fold: 0.03, ff: 2.2, fv: -0.004, wave: 0.045, wf: 1.3, wv: 0.007, ph: 2.3 }), hgt: 0.34, near: [0.5, 1.1], a: 0.55, patch: 5 },
    { path: sweep({ x0: -0.18, x1: 1.16, y: 0.64, tilt: -0.3, sag: 0.03, fold: 0.045, ff: 2.4, fv: 0.004, wave: 0.03, wf: 1.2, wv: 0.006, ph: 0.4 }), hgt: 0.6, near: [0.22, 1.25], a: 1, patch: 4, n: 110 },
  ],
});

// A great storm: tall blood-red rays over a thin green foot.
export const auroracrimson = auroraScene({
  seed: 702,
  sky: [[0, "#06020a"], [0.5, "#0d0412"], [0.85, "#160717"], [1, "#200a1c"]],
  horizon: "#8a1c44",
  horizonA: 0.34,
  stars: 650,
  calm: 0.8,
  bloom: 0.45,
  wide: 1.2,
  pal: { foot: [0.2, 1, 0.3], decay: 13, core: [0.6, 1, 0.45], crown: [1, 0.04, 0.22], crownAt: 0.55, crownW: 0.3, crownA: 1.1, hem: [1, 0.3, 0.5] },
  curtains: [
    { path: sweep({ x0: 1.25, x1: 0.1, y: 0.52, tilt: -0.08, fold: 0.03, ff: 2, fv: 0.003, wave: 0.015, wf: 1.3, wv: 0.005, ph: 5 }), hgt: 0.7, near: [0.6, 1], a: 0.5, patch: 3 },
    { path: sweep({ x0: -0.2, x1: 1.2, y: 0.7, tilt: -0.16, fold: 0.04, ff: 2.6, fv: 0.004, wave: 0.025, wf: 1.3, wv: 0.006, ph: 0.9 }), hgt: 0.85, near: [0.45, 1.2], a: 0.85, patch: 4, n: 110 },
  ],
});

// Looking straight up: curtains ring a pole above the top edge and their
// rays converge on it, green at the foot, violet where they meet.
const POLE = [0.5, -0.32];
export const auroracorona = auroraScene({
  seed: 703,
  sky: [[0, "#05030f"], [0.5, "#060c1e"], [1, "#081a2a"]],
  horizon: "#165a5a",
  horizonA: 0.22,
  stars: 460,
  calm: 0.75,
  bloom: 0.45,
  wide: 1.2,
  pole: POLE,
  pal: { foot: [0.1, 1, 0.5], decay: 2.6, crown: [0.68, 0.2, 1], crownAt: 0.62, crownW: 0.27, crownA: 0.8, hem: [1, 0.25, 0.7], hemA: 0.3 },
  curtains: [
    { path: ring({ r: 1.34, a0: 0.08, a1: 0.42, fold: 0.008, ff: 2, fv: 0.003, wave: 0.02, wf: 1.2, wv: 0.005, ph: 4.4 }, POLE), hgt: 0.55, a: 0.4, patch: 3 },
    { path: ring({ r: 0.95, a0: 0.24, a1: 0.5, fold: 0.01, ff: 2.5, fv: -0.004, wave: 0.03, wf: 1.6, wv: 0.007, ph: 2.2 }, POLE), hgt: 0.6, a: 0.4, patch: 4 },
    { path: ring({ r: 1.12, a0: 0.47, a1: 0.03, fold: 0.012, ff: 3, fv: 0.004, wave: 0.03, wf: 2, wv: 0.006, ph: 0.5 }, POLE), hgt: 0.78, a: 0.85, patch: 5, n: 120 },
  ],
});

// Two quiet arcs with short rays across a sky crossed by the Milky Way.
export const aurorabands = auroraScene({
  seed: 704,
  sky: [[0, "#02040c"], [0.5, "#050d1e"], [0.85, "#071624"], [1, "#0a202c"]],
  horizon: "#1f7a5a",
  horizonA: 0.26,
  stars: 400,
  calm: 0.8,
  bloom: 0.45,
  wide: 1.2,
  milky: { x0: 0.02, y0: 1.1, x1: 0.98, y1: -0.1, wd: 0.07, a: 0.55 },
  pal: { ...GREEN, decay: 4.5, crownA: 0.22 },
  curtains: [
    { path: sweep({ x0: -0.1, x1: 1.1, y: 0.5, sag: 0.13, fold: 0.012, ff: 2.4, fv: -0.003, wave: 0.012, wf: 1.7, wv: 0.007, ph: 3.5 }), hgt: 0.17, a: 0.75, patch: 5, rays: 1.6 },
    { path: sweep({ x0: -0.1, x1: 1.1, y: 0.33, sag: 0.16, fold: 0.015, ff: 2, fv: 0.003, wave: 0.015, wf: 1.4, wv: 0.006, ph: 1.2 }), hgt: 0.24, a: 1, patch: 4, rays: 1.6 },
  ],
});

// Sunlit tops: blue-violet crowns high above green curtains, a pink fringe
// along the foot.
export const aurorasunlit = auroraScene({
  seed: 705,
  sky: [[0, "#04030f"], [0.5, "#080a24"], [0.85, "#0c1030"], [1, "#12163a"]],
  horizon: "#4a32a0",
  horizonA: 0.3,
  stars: 520,
  calm: 0.8,
  bloom: 0.45,
  wide: 1.2,
  pal: { foot: [0.08, 1, 0.52], decay: 3.6, crown: [0.42, 0.28, 1], crownAt: 0.56, crownW: 0.3, crownA: 1.1, hem: [1, 0.18, 0.7], hemA: 0.25 },
  curtains: [
    { path: sweep({ x0: -0.1, x1: 1.3, y: 0.38, tilt: 0.12, fold: 0.03, ff: 3.2, fv: -0.005, wave: 0.045, wf: 1.4, wv: 0.008, ph: 4.6 }), hgt: 0.5, near: [1, 0.55], a: 0.5, patch: 5 },
    { path: sweep({ x0: 1.18, x1: -0.16, y: 0.66, tilt: -0.24, sag: 0.03, fold: 0.045, ff: 2.6, fv: 0.004, wave: 0.025, wf: 1.3, wv: 0.006, ph: 2 }), hgt: 0.72, near: [0.3, 1.2], a: 0.95, patch: 4, n: 110 },
  ],
});

// A low green glow along the horizon under a bright arch of the Milky Way.
export const auroramilkyway = auroraScene({
  seed: 706,
  sky: [[0, "#01030a"], [0.5, "#040b1a"], [0.85, "#061826"], [1, "#0a2630"]],
  horizon: "#1f8a62",
  horizonA: 0.4,
  stars: 300,
  calm: 0.85,
  bloom: 0.45,
  wide: 1.2,
  milky: { x0: 0.78, y0: 1.05, x1: 0.08, y1: -0.05, wd: 0.085, a: 0.9 },
  pal: GREEN,
  curtains: [
    { path: sweep({ x0: -0.1, x1: 1.1, y: 0.9, fold: 0.03, ff: 2, fv: -0.003, wave: 0.008, wf: 1.2, wv: 0.005, ph: 3.3 }), hgt: 0.26, a: 0.6, patch: 3 },
    { path: sweep({ x0: -0.15, x1: 1.15, y: 0.82, tilt: -0.05, sag: 0.03, fold: 0.035, ff: 2.6, fv: 0.004, wave: 0.012, wf: 1.4, wv: 0.006, ph: 0.8 }), hgt: 0.42, near: [0.7, 1.1], a: 0.95, patch: 4 },
  ],
});

// Teal curtains sweeping in a long S across a deep blue sky.
export const auroraswirl = auroraScene({
  seed: 707,
  sky: [[0, "#01050e"], [0.5, "#031424"], [0.85, "#052030"], [1, "#082a38"]],
  horizon: "#12808a",
  horizonA: 0.28,
  stars: 500,
  calm: 0.8,
  bloom: 0.45,
  wide: 1.2,
  pal: { foot: [0.02, 0.72, 0.6], decay: 2.8, core: [0.3, 0.8, 0.72], crown: [0.22, 0.4, 1], crownAt: 0.6, crownW: 0.26, crownA: 0.6, hem: [0.6, 0.35, 1], hemA: 0.3 },
  curtains: [
    { path: sweep({ x0: 1.3, x1: -0.2, y: 0.34, tilt: 0.06, fold: 0.025, ff: 3.5, fv: -0.004, wave: 0.07, wf: 0.9, wv: 0.005, ph: 4.4 }), hgt: 0.26, near: [0.6, 1], a: 0.5, patch: 5 },
    { path: sweep({ x0: -0.25, x1: 1.25, y: 0.56, tilt: -0.12, fold: 0.03, ff: 3, fv: 0.004, wave: 0.13, wf: 0.8, wv: 0.004, ph: 1.6 }), hgt: 0.55, near: [0.35, 1.2], a: 0.85, patch: 4, n: 120 },
  ],
});

// —— More auroras: other colours ——
// Not what the sky does, but painted the same way: each is a palette (and a
// sky tinted to suit it) on one of a few arrangements of curtains. A curtain
// may carry a palette of its own, so two colours can cross.
const flip = (p, m) => (m ? { ...p, x0: 1 - p.x0, x1: 1 - p.x1 } : p);
const night = (a, b, c, d) => [[0, a], [0.5, b], [0.85, c], [1, d]];

// One band from the far horizon rising to tower at the other side, a
// fainter one behind it.
const rise = (q, m, pals = []) => [
  { path: sweep(flip({ x0: 1.2, x1: -0.15, y: 0.34, tilt: -0.14, fold: 0.03, ff: 2.2, fv: -0.004, wave: 0.045, wf: 1.3, wv: 0.007, ph: 2.3 + q }, m)), hgt: 0.34, near: [0.5, 1.1], a: 0.55, patch: 5, pal: pals[1] },
  { path: sweep(flip({ x0: -0.18, x1: 1.16, y: 0.64, tilt: -0.3, sag: 0.03, fold: 0.045, ff: 2.4, fv: 0.004, wave: 0.03, wf: 1.2, wv: 0.006, ph: 0.4 + q }, m)), hgt: 0.6, near: [0.22, 1.25], a: 1, patch: 4, n: 110, pal: pals[0] },
];
// Tall rays over most of the sky.
const tall = (q, m) => [
  { path: sweep(flip({ x0: 1.25, x1: 0.1, y: 0.52, tilt: -0.08, fold: 0.03, ff: 2, fv: 0.003, wave: 0.015, wf: 1.3, wv: 0.005, ph: 5 + q }, m)), hgt: 0.7, near: [0.6, 1], a: 0.5, patch: 3 },
  { path: sweep(flip({ x0: -0.2, x1: 1.2, y: 0.7, tilt: -0.16, fold: 0.04, ff: 2.6, fv: 0.004, wave: 0.025, wf: 1.3, wv: 0.006, ph: 0.9 + q }, m)), hgt: 0.85, near: [0.45, 1.2], a: 0.85, patch: 4, n: 110 },
];
// Two quiet arcs with short rays.
const arcs = (q) => [
  { path: sweep({ x0: -0.1, x1: 1.1, y: 0.5, sag: 0.13, fold: 0.012, ff: 2.4, fv: -0.003, wave: 0.012, wf: 1.7, wv: 0.007, ph: 3.5 + q }), hgt: 0.17, a: 0.75, patch: 5, rays: 1.6 },
  { path: sweep({ x0: -0.1, x1: 1.1, y: 0.33, sag: 0.16, fold: 0.015, ff: 2, fv: 0.003, wave: 0.015, wf: 1.4, wv: 0.006, ph: 1.2 + q }), hgt: 0.24, a: 1, patch: 4, rays: 1.6 },
];
// A glow low along the horizon.
const low = (q, m) => [
  { path: sweep(flip({ x0: -0.1, x1: 1.1, y: 0.9, fold: 0.03, ff: 2, fv: -0.003, wave: 0.008, wf: 1.2, wv: 0.005, ph: 3.3 + q }, m)), hgt: 0.3, a: 0.6, patch: 3 },
  { path: sweep(flip({ x0: -0.15, x1: 1.15, y: 0.8, tilt: -0.07, sag: 0.03, fold: 0.035, ff: 2.6, fv: 0.004, wave: 0.012, wf: 1.4, wv: 0.006, ph: 0.8 + q }, m)), hgt: 0.5, near: [0.6, 1.15], a: 0.95, patch: 4 },
];
// A long S across the sky.
const swirl = (q, m) => [
  { path: sweep(flip({ x0: 1.3, x1: -0.2, y: 0.34, tilt: 0.06, fold: 0.025, ff: 3.5, fv: -0.004, wave: 0.07, wf: 0.9, wv: 0.005, ph: 4.4 + q }, m)), hgt: 0.26, near: [0.6, 1], a: 0.5, patch: 5 },
  { path: sweep(flip({ x0: -0.25, x1: 1.25, y: 0.56, tilt: -0.12, fold: 0.03, ff: 3, fv: 0.004, wave: 0.13, wf: 0.8, wv: 0.004, ph: 1.6 + q }, m)), hgt: 0.55, near: [0.35, 1.2], a: 0.85, patch: 4, n: 120 },
];
// Curtains ringing a pole above the screen, their rays converging on it.
const rings = (pole, q) => [
  { path: ring({ r: 1.34, a0: 0.08, a1: 0.42, fold: 0.008, ff: 2, fv: 0.003, wave: 0.02, wf: 1.2, wv: 0.005, ph: 4.4 + q }, pole), hgt: 0.55, a: 0.4, patch: 3 },
  { path: ring({ r: 0.95, a0: 0.24, a1: 0.5, fold: 0.01, ff: 2.5, fv: -0.004, wave: 0.03, wf: 1.6, wv: 0.007, ph: 2.2 + q }, pole), hgt: 0.6, a: 0.4, patch: 4 },
  { path: ring({ r: 1.12, a0: 0.47, a1: 0.03, fold: 0.012, ff: 3, fv: 0.004, wave: 0.03, wf: 2, wv: 0.006, ph: 0.5 + q }, pole), hgt: 0.78, a: 0.85, patch: 5, n: 120 },
];
// Two bands of different colours crossing mid-sky.
const cross = (q, [a, b]) => [
  { path: sweep({ x0: 1.18, x1: -0.16, y: 0.52, tilt: -0.3, fold: 0.035, ff: 2.3, fv: -0.004, wave: 0.03, wf: 1.3, wv: 0.006, ph: 3.4 + q }), hgt: 0.5, near: [0.4, 1.15], a: 0.85, patch: 5, n: 100, pal: b },
  { path: sweep({ x0: -0.16, x1: 1.18, y: 0.56, tilt: -0.34, fold: 0.04, ff: 2.5, fv: 0.004, wave: 0.03, wf: 1.2, wv: 0.006, ph: 0.6 + q }), hgt: 0.55, near: [0.35, 1.2], a: 0.95, patch: 4, n: 110, pal: a },
];
const ROSE = { foot: [1, 0.12, 0.5], core: [1, 0.6, 0.8], decay: 3, crown: [0.5, 0.2, 1], crownAt: 0.6, crownW: 0.28, crownA: 0.8 };
const AZURE = { foot: [0.12, 0.5, 1], core: [0.6, 0.9, 1], decay: 3, crown: [0.3, 0.2, 1], crownAt: 0.6, crownW: 0.28, crownA: 0.7 };

// Pink curtains under violet crowns.
export const aurorarose = auroraScene({
  seed: 708,
  sky: night("#08030c", "#12061a", "#1c0a24", "#26102c"),
  horizon: "#a02a6a",
  pal: ROSE,
  curtains: rise(1.3, true),
});

// An amber S burning to red at its tips.
export const auroragold = auroraScene({
  seed: 709,
  sky: night("#05040a", "#0c0a14", "#16101a", "#22161c"),
  horizon: "#a0601c",
  pal: { foot: [1, 0.62, 0.08], core: [1, 0.9, 0.5], decay: 3.2, crown: [1, 0.15, 0.1], crownAt: 0.6, crownW: 0.26, crownA: 0.7 },
  curtains: swirl(2.2, true),
});

// White-blue light in a cold sky.
export const auroraice = auroraScene({
  seed: 710,
  sky: night("#02050c", "#06101e", "#0a1c2e", "#10283a"),
  horizon: "#3a8ab0",
  pal: { foot: [0.45, 0.85, 1], core: [0.9, 1, 1], decay: 3.4, crown: [0.25, 0.4, 1], crownAt: 0.58, crownW: 0.3, crownA: 0.6 },
  curtains: rise(3.1, false),
});

// Overhead in purple: violet rays meeting in blue, a pink fringe below.
const ZENITH = [0.5, -0.32];
export const auroraviolet = auroraScene({
  seed: 711,
  sky: night("#05030e", "#0a0720", "#100c30", "#18123c"),
  horizon: "#5a32b0",
  pole: ZENITH,
  pal: { foot: [0.55, 0.2, 1], core: [0.85, 0.65, 1], decay: 3, crown: [0.15, 0.3, 1], crownAt: 0.6, crownW: 0.28, crownA: 0.7, hem: [1, 0.2, 0.7], hemA: 0.35 },
  curtains: rings(ZENITH, 1.9),
});

// Tall rays in dusk colours: orange at the foot, magenta, then purple.
export const aurorasunset = auroraScene({
  seed: 712,
  sky: night("#06030c", "#100618", "#1c0a20", "#2a1024"),
  horizon: "#b04a3a",
  pal: { foot: [1, 0.42, 0.08], core: [1, 0.8, 0.45], decay: 7, mid: [1, 0.1, 0.45], midAt: 0.3, midW: 0.16, midA: 0.75, crown: [0.45, 0.15, 1], crownAt: 0.62, crownW: 0.24, crownA: 0.8 },
  curtains: tall(3.3, false),
});

// Tall green rays crowned in gold.
export const auroraemerald = auroraScene({
  seed: 713,
  sky: night("#020608", "#051210", "#081c18", "#0c2a20"),
  horizon: "#3a8a3a",
  pal: { foot: [0.06, 1, 0.4], decay: 5, crown: [1, 0.7, 0.1], crownAt: 0.56, crownW: 0.26, crownA: 0.8 },
  curtains: tall(1.7, true),
});

// Deep blue arcs with a cyan foot across the Milky Way.
export const aurorasapphire = auroraScene({
  seed: 714,
  sky: night("#02030c", "#040818", "#060e26", "#091630"),
  horizon: "#2a4ab0",
  horizonA: 0.2,
  stars: 400,
  milky: { x0: 0.98, y0: 1.1, x1: 0.02, y1: -0.1, wd: 0.07, a: 0.55 },
  pal: { foot: [0.08, 0.3, 1], core: [0.3, 0.9, 1], decay: 3.4, crown: [0.3, 0.12, 0.9], crownAt: 0.62, crownW: 0.26, crownA: 0.7 },
  curtains: arcs(2),
});

// A fan from the upper left: teal, green, then royal purple.
const UPLEFT = [0.14, -0.3];
export const aurorapeacock = auroraScene({
  seed: 715,
  sky: night("#02050c", "#04101c", "#061c2a", "#0a2834"),
  horizon: "#1a808a",
  pole: UPLEFT,
  pal: { foot: [0.02, 0.68, 0.58], core: [0.25, 0.75, 0.68], decay: 6, mid: [0.1, 0.9, 0.3], midAt: 0.3, midW: 0.15, midA: 0.5, crown: [0.5, 0.15, 0.95], crownAt: 0.64, crownW: 0.24, crownA: 0.85 },
  curtains: rings(UPLEFT, 0.8),
});

// A pink band and a blue one crossing.
export const auroratwin = auroraScene({
  seed: 716,
  sky: night("#05030e", "#0a0820", "#100e2e", "#181638"),
  horizon: "#6a4ab0",
  pal: ROSE,
  curtains: cross(0, [ROSE, AZURE]),
});

// A red glow low on the horizon, orange where it is hottest.
export const auroraember = auroraScene({
  seed: 717,
  sky: night("#060204", "#0e0406", "#18070a", "#240a0c"),
  horizon: "#b0321c",
  horizonA: 0.36,
  pal: { foot: [1, 0.16, 0.06], core: [1, 0.6, 0.25], decay: 4, crown: [0.6, 0.03, 0.12], crownAt: 0.5, crownW: 0.3, crownA: 0.8 },
  curtains: low(4.1, true),
});

// A fan from the upper right: aqua turning lime.
const UPRIGHT = [0.86, -0.3];
export const auroralagoon = auroraScene({
  seed: 718,
  sky: night("#01060a", "#031418", "#052224", "#082e2c"),
  horizon: "#1c9a7a",
  pole: UPRIGHT,
  pal: { foot: [0.05, 0.8, 0.62], core: [0.5, 1, 0.6], decay: 3, crown: [0.45, 0.85, 0.1], crownAt: 0.58, crownW: 0.28, crownA: 0.7 },
  curtains: rings(UPRIGHT, 2.9),
});

// Peach at the foot, pink above it, indigo at the top.
export const auroratwilight = auroraScene({
  seed: 719,
  sky: night("#05040e", "#0c0a20", "#16102e", "#221838"),
  horizon: "#b05a6a",
  pal: { foot: [1, 0.55, 0.35], core: [1, 0.85, 0.7], decay: 7, mid: [1, 0.2, 0.55], midAt: 0.32, midW: 0.16, midA: 0.7, crown: [0.25, 0.2, 0.9], crownAt: 0.64, crownW: 0.24, crownA: 0.85 },
  curtains: swirl(0.7, false),
});

// Two crossing bands, each green at the foot, blue above it, magenta on top.
const PRISM = { foot: [0.08, 1, 0.4], decay: 8, mid: [0.15, 0.5, 1], midAt: 0.32, midW: 0.16, midA: 0.8, crown: [1, 0.15, 0.7], crownAt: 0.64, crownW: 0.24, crownA: 0.85 };
export const auroraprism = auroraScene({
  seed: 720,
  sky: night("#03040c", "#060918", "#0a1024", "#0f172e"),
  horizon: "#3a5ab0",
  pal: PRISM,
  curtains: cross(2.5, [PRISM, PRISM]),
});

// —— Nebula ——
const CLOUD_COLORS = ["#3a2448", "#24305a", "#2f2652", "#43284e"];
let cloudSprites = null;
function clouds() {
  if (cloudSprites) return cloudSprites;
  cloudSprites = [0, 1, 2, 3].map((n) => {
    const size = 160;
    const c = document.createElement("canvas");
    c.width = c.height = size;
    const g = c.getContext("2d");
    const r = seeded(300 + n);
    for (let i = 0; i < 14; i += 1) {
      const ang = r() * TAU;
      const d = r() ** 0.8 * size * 0.24;
      const br = size * (0.1 + r() * 0.16);
      const x = size / 2 + Math.cos(ang) * d * 1.25;
      const y = size / 2 + Math.sin(ang) * d * 0.8;
      const col = CLOUD_COLORS[(n + (r() < 0.6 ? 0 : 1 + Math.floor(r() * 3))) % 4];
      const a = 0.4 + r() * 0.4;
      const rg = g.createRadialGradient(x, y, 0, x, y, br);
      for (const [o, v] of GAUSS) rg.addColorStop(o, rgba(col, v * a));
      g.fillStyle = rg;
      g.fillRect(x - br, y - br, br * 2, br * 2);
    }
    return c;
  });
  return cloudSprites;
}
const NEBULA = [
  { x: 0.1, y: 0.16, r: 0.62, n: 0, a: 1, ph: 0.2, spin: 1 },
  { x: 0.9, y: 0.84, r: 0.66, n: 1, a: 1, ph: 1.9, spin: -1 },
  { x: 0.92, y: 0.1, r: 0.42, n: 2, a: 0.8, ph: 3.3, spin: 1 },
  { x: 0.08, y: 0.92, r: 0.48, n: 3, a: 0.85, ph: 4.1, spin: -1 },
  { x: 0.55, y: 1.08, r: 0.5, n: 0, a: 0.55, ph: 5.6, spin: 1 },
];

export const nebula = {
  fps: 15,
  wallpaper: true,
  scheme: "dark",
  previewK: 0.4,
  resize(s) {
    const { w, h } = s;
    s.ground = ground(s, [[0, "#0b0914"], [0.6, "#0c0a17"], [1, "#0a0812"]], (g) => {
      const n = Math.round((w * h) / 5200);
      g.fillStyle = "#e4dcef";
      for (const p of edgePoints(81, n)) {
        g.globalAlpha = 0.05 + p.a ** 2.4 * 0.34;
        g.beginPath();
        g.arc(p.x * w, p.y * h, 0.4 + p.z * 0.6, 0, TAU);
        g.fill();
      }
    });
    s.buf = buffer(s);
    s.twinkle = edgePoints(82, 8);
    clouds();
    glow("#ece4f4");
    settle(s, [[s.ground, 0, 0, w, h], [s.buf.c, 0, 0, w, h]]);
  },
  draw(s, t) {
    const { ctx, w, h } = s;
    const { g } = s.buf;
    const m = Math.max(w, h);
    const imgs = clouds();
    g.clearRect(0, 0, w, h);
    for (const c of NEBULA) {
      const x = w * (c.x + 0.045 * Math.sin(t * 0.011 + c.ph));
      const y = h * (c.y + 0.035 * Math.cos(t * 0.0083 + c.ph * 1.3));
      const r = m * c.r * (1 + 0.04 * Math.sin(t * 0.02 + c.ph));
      g.save();
      g.translate(x, y);
      g.rotate(c.ph + t * 0.0055 * c.spin);
      g.globalAlpha = c.a * (0.85 + 0.15 * Math.sin(t * 0.045 + c.ph));
      g.drawImage(imgs[c.n], -r, -r, r * 2, r * 2);
      g.restore();
    }
    g.globalAlpha = 1;
    const star = glow("#ece4f4");
    const r = 3.4 * Math.max(0.6, unitOf(s));
    present(s, s.twinkle.map((p) => [star, p.x * w, p.y * h, r, 0.08 + 0.24 * (0.5 + 0.5 * Math.sin(t * (0.3 + p.a * 0.35) + p.ph)) ** 2]));
  },
};

// —— Abyss ——
let shaftSprite = null;
function shaft() {
  if (shaftSprite) return shaftSprite;
  const c = document.createElement("canvas");
  c.width = 64;
  c.height = 256;
  const g = c.getContext("2d");
  const lg = g.createLinearGradient(0, 0, 64, 0);
  for (const [o, a] of [[0, 0], [0.18, 0.12], [0.35, 0.55], [0.5, 1], [0.65, 0.55], [0.82, 0.12], [1, 0]]) lg.addColorStop(o, rgba("#6fb6b0", a));
  g.fillStyle = lg;
  g.fillRect(0, 0, 64, 256);
  g.globalCompositeOperation = "destination-in";
  const vg = g.createLinearGradient(0, 0, 0, 256);
  for (const [o, a] of [[0, 0.5], [0.06, 1], [0.3, 0.7], [0.6, 0.28], [0.85, 0.07], [1, 0]]) vg.addColorStop(o, rgba("#000000", a));
  g.fillStyle = vg;
  g.fillRect(0, 0, 64, 256);
  shaftSprite = c;
  return c;
}
let ripple = null;
function rippleSprite() {
  if (ripple) return ripple;
  const c = document.createElement("canvas");
  c.width = 64;
  c.height = 24;
  const g = c.getContext("2d");
  g.setTransform(1, 0, 0, 24 / 64, 0, 0);
  g.drawImage(glow("#8ccfc6"), 0, 0);
  ripple = c;
  return c;
}
const SHAFTS = [
  { x: 0.03, wd: 0.11, a: 0.34, ph: 0.4 },
  { x: 0.17, wd: 0.06, a: 0.26, ph: 1.7 },
  { x: 0.33, wd: 0.13, a: 0.18, ph: 2.9 },
  { x: 0.68, wd: 0.07, a: 0.2, ph: 4.2 },
  { x: 0.84, wd: 0.12, a: 0.3, ph: 5.1 },
  { x: 0.97, wd: 0.07, a: 0.24, ph: 0.9 },
];

export const abyss = {
  fps: 20,
  wallpaper: true,
  scheme: "dark",
  previewK: 0.4,
  resize(s) {
    const { w, h } = s;
    s.ground = ground(s, [[0, "#06202a"], [0.4, "#05151c"], [0.75, "#040d12"], [1, "#03090d"]]);
    s.buf = buffer(s);
    const sc = Math.max(1.5, Math.min(4, Math.min(w, h) / 220));
    s.bandH = h * 0.16;
    const c = document.createElement("canvas");
    c.width = Math.max(2, Math.ceil(w / sc));
    c.height = Math.max(2, Math.ceil(s.bandH / sc));
    const g = c.getContext("2d");
    g.setTransform(c.width / w, 0, 0, c.height / s.bandH, 0, 0);
    s.caustic = { c, g };
    const r = seeded(91);
    s.ripples = Array.from({ length: Math.max(8, Math.min(48, Math.round(w / 36))) }, () => ({
      x: r(), y: 0.25 + r() * 0.5, sz: 0.5 + r(), v: r.sign() * (0.002 + r() * 0.004), f: 0.25 + r() * 0.3, ph: r() * TAU,
    }));
    const n = Math.round(8 + 12 * clamp01((w * h) / (1440 * 900)));
    s.motes = edgePoints(92, n).map((p) => ({ ...p, v: 0.006 + p.z * 0.008 }));
    settle(s, [[s.ground, 0, 0, w, h], [s.buf.c, 0, 0, w, h], [c, 0, 0, w, s.bandH]]);
    shaft();
    rippleSprite();
    glow("#a8d8cf");
  },
  draw(s, t) {
    const { ctx, w, h } = s;
    const u = unitOf(s);
    const { g } = s.buf;
    const img = shaft();
    g.clearRect(0, 0, w, h);
    g.globalCompositeOperation = "lighter";
    for (const sh of SHAFTS) {
      const wd = w * sh.wd * (0.85 + 0.15 * Math.sin(t * 0.06 + sh.ph)) + h * 0.02;
      const len = h * (0.85 + 0.12 * Math.sin(t * 0.04 + sh.ph * 2));
      g.save();
      g.translate(w * (sh.x + 0.012 * Math.sin(t * 0.05 + sh.ph)), -h * 0.04);
      g.rotate(-0.3 + 0.035 * Math.sin(t * 0.085 + sh.ph));
      g.globalAlpha = sh.a * (0.65 + 0.35 * Math.sin(t * 0.07 + sh.ph * 1.3));
      g.drawImage(img, -wd / 2, 0, wd, len);
      g.restore();
    }
    g.globalAlpha = 1;
    g.globalCompositeOperation = "source-over";
    const b = s.caustic;
    const bh = s.bandH;
    const rip = rippleSprite();
    if (due(s, 0, bh)) {
      b.g.clearRect(0, 0, w, bh);
      b.g.globalCompositeOperation = "lighter";
      const pad = w * 0.1;
      for (const p of s.ripples) {
        const x = wrap(p.x * (w + pad * 2) + t * p.v * w, w + pad * 2) - pad;
        const a = 0.13 * sides(x / w, 0.5) * Math.sin(Math.PI * (p.y - 0.15) / 0.7) * (0.5 + 0.5 * Math.sin(t * p.f + p.ph)) ** 2;
        if (a < 0.004) continue;
        const rx = (w * 0.05 + bh * 0.4) * p.sz;
        b.g.globalAlpha = a;
        const ry = Math.min(bh * 0.3, rx * 0.2);
        b.g.drawImage(rip, x - rx, p.y * bh - ry, rx * 2, ry * 2);
    }
    b.g.globalAlpha = 1;
    }
    const mote = glow("#a8d8cf");
    const L = h * 1.1;
    const dots = [];
    for (const p of s.motes) {
      const q = wrap(p.ph / TAU + (t * p.v * h) / L, 1);
      const y = h * 1.04 - q * L;
      const x = w * (p.x + 0.012 * Math.sin(t * 0.12 + p.ph));
      const a = 0.32 * (0.5 + 0.5 * p.a) * ease(clamp01(q / 0.12)) * (1 - q) ** 1.6 * sides(p.x, 0.4);
      dots.push([mote, x, y, (2.2 + p.z * 2.6) * Math.max(0.6, u), a]);
    }
    present(s, dots);
  },
};

// —— Aura and Bloom: drifting colour fields ——
function mesh({ seed, top, bottom, colors, alpha, fps, scheme, amount }) {
  const r = seeded(seed);
  const blobs = colors.map((col, i) => ({
    col,
    ax: 0.36 + r() * 0.16, ay: 0.34 + r() * 0.18,
    fx: (0.008 + r() * 0.008) * r.sign(), fy: (0.006 + r() * 0.008) * r.sign(),
    px: r() * TAU, py: r() * TAU,
    size: 0.42 + r() * 0.18 + (i === 0 ? 0.08 : 0),
    a: alpha * (0.8 + r() * 0.2), ph: r() * TAU,
  }));
  return {
    fps,
    wallpaper: true,
    scheme,
    previewK: 0.4,
    resize(s) {
      s.ground = ground(s, [[0, top], [1, bottom]], null, amount);
      s.buf = buffer(s);
      settle(s, [[s.ground, 0, 0, s.w, s.h], [s.buf.c, 0, 0, s.w, s.h]]);
      for (const b of blobs) glow(b.col, GAUSS, 96);
    },
    draw(s, t) {
      const { ctx, w, h } = s;
      const { g } = s.buf;
      const m = Math.max(w, h);
      g.clearRect(0, 0, w, h);
      for (const b of blobs) {
        const x = w * (0.5 + b.ax * Math.sin(t * b.fx + b.px));
        const y = h * (0.5 + b.ay * Math.sin(t * b.fy + b.py));
        const rad = m * b.size * (1 + 0.06 * Math.sin(t * 0.03 + b.ph));
        sprite(glow(b.col, GAUSS, 96), g, x, y, rad, b.a * (0.85 + 0.15 * Math.sin(t * 0.025 + b.ph)));
      }
      g.globalAlpha = 1;
      present(s, []);
    },
  };
}

export const aura = mesh({
  seed: 401, top: "#0d0f1a", bottom: "#0c0d18", fps: 15, scheme: "dark", amount: 0.035,
  colors: ["#2a2f6b", "#4a2a5c", "#1f4a5a", "#2a2f6b", "#3a2c62"], alpha: 0.75,
});

export const bloom = mesh({
  seed: 512, top: "#f4efe9", bottom: "#f1ece6", fps: 15, scheme: "light", amount: 0.025,
  colors: ["#f0d6c8", "#ddd4ee", "#d6e6dc", "#d4e2ef", "#ecd9d0"], alpha: 1,
});

// —— Lanterns ——
let lanternSprites = null;
function lanternImgs() {
  if (lanternSprites) return lanternSprites;
  const near = document.createElement("canvas");
  near.width = near.height = 64;
  const g = near.getContext("2d");
  g.drawImage(glow("#e0a060", [[0, 0.55], [0.2, 0.36], [0.45, 0.13], [0.7, 0.04], [1, 0]]), 0, 0);
  g.save();
  g.translate(32, 32);
  g.scale(0.8, 1);
  const core = g.createRadialGradient(0, 0, 0, 0, 0, 12);
  core.addColorStop(0, rgba("#f2c890", 1));
  core.addColorStop(0.45, rgba("#e8ac6c", 0.7));
  core.addColorStop(1, rgba("#e0a060", 0));
  g.fillStyle = core;
  g.fillRect(-13, -13, 26, 26);
  g.restore();
  const far = glow("#e0a060", [[0, 0.62], [0.45, 0.55], [0.7, 0.36], [0.88, 0.1], [1, 0]], 64, "disc");
  lanternSprites = { near, far };
  return lanternSprites;
}

export const lanterns = {
  fps: 20,
  wallpaper: true,
  scheme: "dark",
  previewK: 0.4,
  resize(s) {
    const { w, h } = s;
    s.ground = ground(s, [[0, "#0d0c18"], [0.55, "#130f1e"], [1, "#1a1222"]], (g) => {
      const haze = blurred(s, Math.max(3, Math.min(22, Math.min(w, h) / 40)), (b) => {
        const hz = b.createRadialGradient(w * 0.5, h * 1.15, 0, w * 0.5, h * 1.15, Math.max(w, h) * 0.75);
        hz.addColorStop(0, rgba("#4a2c34", 0.45));
        hz.addColorStop(0.5, rgba("#3a2230", 0.18));
        hz.addColorStop(1, rgba("#3a2230", 0));
        b.fillStyle = hz;
        b.fillRect(0, 0, w, h);
        ridge(b, s, 0.95, 0.025, 1.1, 1.4, rgba("#0b0912", 0.8));
      });
      g.drawImage(haze, 0, 0, w, h);
    });
    const r = seeded(611);
    const n = Math.round(14 + 10 * clamp01((w * h) / (1440 * 900)));
    s.lanterns = Array.from({ length: n }, () => {
      const side = r() ** 2 * 0.5;
      const x = r() < 0.5 ? side : 1 - side;
      const z = r();
      return { x, z, a: 0.6 + r() * 0.4, q0: r(), ph: r() * TAU, v: 0.007 + z * 0.008, sway: 0.006 + r() * 0.01 };
    }).sort((a, b) => a.z - b.z);
    settle(s, [[s.ground, 0, 0, w, h]]);
    lanternImgs();
  },
  draw(s, t) {
    const { ctx, w, h } = s;
    const u = Math.max(0.55, unitOf(s));
    const imgs = lanternImgs();
    const L = h * 1.2;
    const glows = [];
    for (const p of s.lanterns) {
      const q = wrap(p.q0 + (t * p.v * h) / L, 1);
      const y = h * 1.08 - q * L;
      const x = w * (p.x + p.sway * Math.sin(t * 0.14 + p.ph) + 0.004 * Math.sin(t * 0.37 + p.ph * 2));
      const fade = ease(clamp01(q / 0.1)) * (1 - q) ** 1.3;
      const calm = 1 - 0.7 * (1 - sides(x / w, 0)) * clamp01((h * 0.8 - y) / (h * 0.25));
      const flick = 0.92 + 0.08 * Math.sin(t * 0.9 + p.ph);
      if (p.z < 0.45) glows.push([imgs.far, x, y, (14 + (0.45 - p.z) * 44) * u, 0.26 * p.a * fade * calm]);
      else glows.push([imgs.near, x, y, (20 + p.z * 22) * u, 0.75 * p.a * fade * calm * flick]);
    }
    present(s, glows);
  },
};
