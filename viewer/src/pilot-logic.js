// Pilot-mode maths with no three.js import, so it is unit-tested headlessly.
// Keys -> a stick vector in the SIMULATION frame (x east, y north, z up), relative to where the camera looks:
// W/S (or arrows) = forward/back along the camera's ground direction, A/D = left/right, E/Space = up, Q/C = down.

export const KEYMAP = {
  forward: ['w', 'arrowup'], back: ['s', 'arrowdown'], left: ['a', 'arrowleft'], right: ['d', 'arrowright'],
  up: ['e', ' '], down: ['q', 'c'],
};
export const PILOT_KEYS = new Set(Object.values(KEYMAP).flat());

const any = (keys, names) => names.some((k) => keys.has(k));

// camFwdThree: the camera's forward vector in three.js coordinates (x right, y up, z toward the viewer).
export function stickFromKeys(keys, camFwdThree) {
  const [fx3, , fz3] = camFwdThree;
  const h = Math.hypot(fx3, fz3);
  // ground-projected forward in sim coordinates (three -> sim: x, -z); looking straight down -> north
  const fx = h > 1e-6 ? fx3 / h : 0, fy = h > 1e-6 ? -fz3 / h : 1;
  const rx = fy, ry = -fx;                         // right = forward rotated -90 deg about up
  const f = (any(keys, KEYMAP.forward) ? 1 : 0) - (any(keys, KEYMAP.back) ? 1 : 0);
  const r = (any(keys, KEYMAP.right) ? 1 : 0) - (any(keys, KEYMAP.left) ? 1 : 0);
  const u = (any(keys, KEYMAP.up) ? 1 : 0) - (any(keys, KEYMAP.down) ? 1 : 0);
  let x = f * fx + r * rx, y = f * fy + r * ry, z = u;
  const n = Math.hypot(x, y, z);
  if (n > 1) { x /= n; y /= n; z /= n; }
  return [x, y, z];
}

// Index of the drone whose screen position is nearest to (px, py), within maxPx; -1 if none.
// screen: Float32Array [x0, y0, x1, y1, ...] in pixels, NaN for drones behind the camera or hidden.
export function nearestOnScreen(screen, px, py, maxPx = 24) {
  let best = -1, bd = maxPx * maxPx;
  for (let i = 0; i < screen.length / 2; i++) {
    const dx = screen[2 * i] - px, dy = screen[2 * i + 1] - py;
    const d = dx * dx + dy * dy;
    if (d < bd) { bd = d; best = i; }
  }
  return best;
}

// Scorecard: for each column, the index of the best (lowest) value among finished racers, or -1.
export function bestPerColumn(rows, cols) {
  const out = {};
  for (const c of cols) {
    let best = -1;
    rows.forEach((r, i) => {
      if (!r.finished || r[c] == null) return;
      if (best < 0 || r[c] < rows[best][c]) best = i;
    });
    out[c] = best;
  }
  return out;
}
