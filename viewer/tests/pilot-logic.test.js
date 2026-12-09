import { describe, it, expect } from 'vitest';
import { stickFromKeys, nearestOnScreen, bestPerColumn } from '../src/pilot-logic.js';

const close = (a, b) => a.forEach((v, i) => expect(v).toBeCloseTo(b[i], 6));

describe('stickFromKeys', () => {
  it('W moves north when the camera looks north (three -z)', () => {
    close(stickFromKeys(new Set(['w']), [0, -0.5, -1]), [0, 1, 0]);
  });
  it('D moves east when looking north, and the stick is camera-relative', () => {
    close(stickFromKeys(new Set(['d']), [0, 0, -1]), [1, 0, 0]);
    close(stickFromKeys(new Set(['w']), [1, 0, 0]), [1, 0, 0]);        // looking east: W = east
    close(stickFromKeys(new Set(['d']), [1, 0, 0]), [0, -1, 0]);       // looking east: D = south
  });
  it('E/Q climb and descend; diagonals are clipped to unit length', () => {
    close(stickFromKeys(new Set(['e']), [0, 0, -1]), [0, 0, 1]);
    close(stickFromKeys(new Set(['q']), [0, 0, -1]), [0, 0, -1]);
    const s = stickFromKeys(new Set(['w', 'd', 'e']), [0, 0, -1]);
    expect(Math.hypot(...s)).toBeCloseTo(1, 6);
  });
  it('no keys = zero stick (hover)', () => {
    close(stickFromKeys(new Set(), [0, 0, -1]), [0, 0, 0]);
  });
});

describe('nearestOnScreen', () => {
  it('picks the closest drone within the radius, ignores NaN (off-screen)', () => {
    const s = new Float32Array([100, 100, 205, 198, NaN, NaN, 210, 210]);
    expect(nearestOnScreen(s, 200, 200, 24)).toBe(1);
    expect(nearestOnScreen(s, 500, 500, 24)).toBe(-1);
  });
});

describe('bestPerColumn', () => {
  it('lowest value among finished racers', () => {
    const rows = [{ finished: true, time_s: 30, energy: 120 }, { finished: true, time_s: 28, energy: 130 },
                  { finished: false, time_s: null, energy: 90 }];
    expect(bestPerColumn(rows, ['time_s', 'energy'])).toEqual({ time_s: 1, energy: 0 });
  });
});
