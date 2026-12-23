import { describe, expect, it } from 'vitest';
import { clampShift } from './clampedShift';

describe('clampShift (audit 63 C-30)', () => {
  it('converts the overflow into the element\'s own zoomed px', () => {
    // 100 screen px over the edge at zoom 0.8: 125 own px moves it 100 screen px.
    expect(clampShift(500, 1100, 0.8, 0, 1008)).toBeCloseTo(-125);
    expect(clampShift(500, 1100, 1, 0, 1008)).toBeCloseTo(-100);
    // Measured with its current shift taken out (placed again after a resize): the same answer.
    expect(clampShift(400, 1000, 0.8, -125, 1008)).toBeCloseTo(-125);
    // Never past the left edge, and nothing when it fits.
    expect(clampShift(20, 2000, 1, 0, 1008)).toBeCloseTo(-12);
    expect(clampShift(100, 400, 1, 0, 1008)).toBe(0);
  });
});
