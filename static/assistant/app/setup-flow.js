// A companion and an optional preferences screen. No DOM; setup.js draws it.

export const STEPS = [
  { id: "meet", title: "Meet" },
  { id: "done", title: "Preferences" },
];

const clone = (v) => JSON.parse(JSON.stringify(v));

function pick(profile) {
  const s = profile.settings || {};
  return {
    name: profile.name || "",
    avatar: clone(profile.avatar || {}),
    settings: { level: s.level, involvement: s.involvement, quiet: s.quiet ?? null, features: clone(s.features || {}) },
  };
}

export function startFlow(profile) {
  return { step: 0, draft: pick(profile), saved: pick(profile) };
}

export const stepId = (flow) => STEPS[flow.step].id;
export const progress = (flow) => (flow.step + 1) / STEPS.length;
export const isLast = (flow) => flow.step === STEPS.length - 1;

export function go(flow, delta) {
  const step = Math.max(0, Math.min(STEPS.length - 1, flow.step + delta));
  return { ...flow, step };
}

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

// Changes by group: {avatar} for PUT /assistant/avatar and
// {profile} for PATCH /assistant/profile, each only when changed; null when
// nothing did. The done step also sets setup_done.
export function stepPatch(id, draft, saved) {
  const out = {};
  if (id === "meet" || id === "look") {
    if (!same(draft.avatar, saved.avatar)) out.avatar = draft.avatar;
    if (draft.name.trim() !== saved.name && draft.name.trim()) out.profile = { name: draft.name.trim() };
  } else if (id === "reach") {
    if (draft.settings.level !== saved.settings.level) out.profile = { settings: { level: draft.settings.level } };
  } else if (id === "involve") {
    const settings = {};
    if (draft.settings.involvement !== saved.settings.involvement) settings.involvement = draft.settings.involvement;
    if (!same(draft.settings.quiet, saved.settings.quiet)) settings.quiet = draft.settings.quiet;
    if (Object.keys(settings).length) out.profile = { settings };
  } else if (id === "features") {
    const features = {};
    for (const [k, v] of Object.entries(draft.settings.features)) if (saved.settings.features[k] !== v) features[k] = v;
    if (Object.keys(features).length) out.profile = { settings: { features } };
  } else if (id === "done") out.profile = { setup_done: true };
  return Object.keys(out).length ? out : null;
}

// Only send settings explicitly changed, even if the user revisits a screen.
export function finishPatch({ draft, saved }) {
  const patch = stepPatch("meet", draft, saved) || {};
  const settings = {};
  for (const group of ["reach", "involve", "features"]) {
    Object.assign(settings, stepPatch(group, draft, saved)?.profile.settings);
  }
  patch.profile = { ...patch.profile, setup_done: true };
  if (Object.keys(settings).length) patch.profile.settings = settings;
  return patch;
}

// After a save the draft's fields count as saved.
export function markSaved(flow, patch) {
  const saved = clone(flow.saved);
  if (patch.avatar) saved.avatar = clone(patch.avatar);
  if (patch.profile && patch.profile.name) saved.name = patch.profile.name;
  const s = patch.profile && patch.profile.settings;
  if (s) {
    if ("level" in s) saved.settings.level = s.level;
    if ("involvement" in s) saved.settings.involvement = s.involvement;
    if ("quiet" in s) saved.settings.quiet = clone(s.quiet);
    if (s.features) Object.assign(saved.settings.features, s.features);
  }
  return { ...flow, saved };
}

// Retired characters still render on saved profiles and shared looks.
export function selectableAnimals(catalog) {
  return catalog.ids.animals.filter(id => id !== "lizard" && id !== "snake");
}

// A new companion with a preset palette, sometimes an accessory. Keep motion.
export function shuffleLook(catalog, current, rand = Math.random) {
  const any = (list) => list[Math.floor(rand() * list.length)];
  const fav = catalog.favorites || {};
  const animals = selectableAnimals(catalog);
  const palettes = catalog.ids.palettes.filter((p) => p !== "custom");
  let look;
  for (let i = 0; i < 8; i += 1) {
    look = {
      v: 1,
      style: any(fav.styles || catalog.ids.styles),
      animal: any(rand() < 0.6 && fav.animals ? fav.animals : animals),
      palette: palettes.includes("natural") && rand() < .6 ? "natural" : any(palettes),
      accessory: rand() < 0.35 ? any(catalog.ids.accessories.filter((a) => a !== "none")) : "none",
      motion: (current && current.motion) || "lively",
    };
    if (!current || look.animal !== current.animal || look.style !== current.style) break;
  }
  return look;
}
