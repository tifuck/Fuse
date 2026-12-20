export const path = (d, fill = 'currentColor') => `<path d="${d}" fill="${fill}"/>`;
export const stroke = (d, w = 4, color = 'var(--face)') => `<path d="${d}" fill="none" stroke="${color}" stroke-width="${w}"/>`;
export const dot = (x, y, r, fill) => `<circle cx="${x}" cy="${y}" r="${r}" fill="${fill}"/>`;
export const group = (name, content) => `<g class="${name}">${content}</g>`;
export const at = (x, y, content) => `<g transform="translate(${x} ${y})">${content}</g>`;
export const eye = (open, half, shut) => group('eye',
  group('open-eyes', open) + group('mid-eyes', half) + group('closed-eyes', shut));
