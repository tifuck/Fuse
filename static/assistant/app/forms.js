// Settings controls shared by setup and the settings sheet: the reach and
// involvement choices, quiet hours and the feature switches, as native
// inputs, and reading them back as a settings patch.
import { FEATURES, INVOLVEMENTS, LEVELS } from "./state.js";
import { esc } from "./md.js";

function choices(name, label, options, value) {
  return '<div class="as-choices" role="radiogroup" aria-label="' + esc(label) + '">' + options.map((o) =>
    '<label class="as-choice"><input type="radio" name="' + name + '" value="' + o.id + '"' + (o.id === value ? " checked" : "") + ">" +
    '<span class="as-choice-t"><b>' + esc(o.label) + "</b><small>" + esc(o.line) + '</small></span><i class="as-radio" aria-hidden="true"></i></label>').join("") + "</div>";
}

export const levelField = (value) => choices("level", "Reach", LEVELS, value);
export const involvementField = (value) => choices("involvement", "Involvement", INVOLVEMENTS, value);

export function toggle(name, title, line, on, warn) {
  return '<label class="as-toggle"><span class="as-toggle-t"><b>' + esc(title) + "</b>" + (line ? "<small>" + esc(line) + "</small>" : "") +
    (warn ? '<small class="as-warn">' + esc(warn) + "</small>" : "") + "</span>" +
    '<input type="checkbox" role="switch" name="' + name + '"' + (on ? " checked" : "") + '><i class="as-switch" aria-hidden="true"></i></label>';
}

export function quietField(quiet) {
  const q = quiet || { from: "23:00", to: "07:00" };
  const zone = quiet?.timezone || window.fuseTime.zone();
  return '<div class="as-quietbox">' + toggle("quiet", "Quiet hours", "Mute push notifications during these hours (" + zone + ").", Boolean(quiet)) +
    '<div class="as-quiet" data-zone="' + esc(zone) + '"' + (quiet ? "" : " hidden") + '><label><span>From</span><input type="time" name="quiet-from" value="' + esc(q.from) + '" required></label>' +
    '<label><span>To</span><input type="time" name="quiet-to" value="' + esc(q.to) + '" required></label></div></div>';
}

export function featuresField(features) {
  return '<div class="as-toggles">' + FEATURES.map((f) => toggle("f-" + f.id, f.label, f.line, Boolean(features && features[f.id]), f.warn)).join("") + "</div>";
}

// The settings the controls in scope show; only the groups present.
export function readSettings(scope) {
  const out = {};
  const level = scope.querySelector('input[name="level"]:checked');
  if (level) out.level = level.value;
  const inv = scope.querySelector('input[name="involvement"]:checked');
  if (inv) out.involvement = inv.value;
  const quiet = scope.querySelector('input[name="quiet"]');
  if (quiet) {
    const from = scope.querySelector('input[name="quiet-from"]').value;
    const to = scope.querySelector('input[name="quiet-to"]').value;
    const times = scope.querySelector(".as-quiet");
    times.hidden = !quiet.checked;
    if (!quiet.checked) out.quiet = null;
    else if (/^\d\d:\d\d$/.test(from) && /^\d\d:\d\d$/.test(to)) out.quiet = { from, to, timezone: times.dataset.zone };
  }
  const features = {};
  for (const f of FEATURES) {
    const box = scope.querySelector('input[name="f-' + f.id + '"]');
    if (box) features[f.id] = box.checked;
  }
  if (Object.keys(features).length) out.features = features;
  return out;
}
