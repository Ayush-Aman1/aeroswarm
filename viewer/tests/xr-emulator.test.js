import { describe, it, expect } from 'vitest';
import { emulationWanted } from '../src/xr-emulator.js';

describe('emulationWanted', () => {
  it('emulates only when no real VR is supported', () => {
    expect(emulationWanted('', false)).toBe(true);
    expect(emulationWanted('', true)).toBe(false);          // a real headset is never overridden by default
  });
  it('?vr=emulate forces it, ?vr=off disables it', () => {
    expect(emulationWanted('?vr=emulate', true)).toBe(true);
    expect(emulationWanted('?vr=off', false)).toBe(false);
    expect(emulationWanted('?scenario=x&vr=off', false)).toBe(false);
  });
});
