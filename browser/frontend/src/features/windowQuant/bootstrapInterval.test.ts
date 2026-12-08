/**
 * Bootstrap intervals of a window's curve mean (3.1.2). The card's interval is the percentile interval of the seeded
 * Poisson bootstrap over reads. A percentile interval need not contain the full-sample value: here the value is the
 * curve's mean with an uncovered bin counting 0 (as the curve draws it), and a resample that leaves out every read over
 * a bin uncovers it. Where few reads cover each bin, resamples read lower than the full sample, and the whole
 * interval can sit below the value. That is the statistic's real sampling behaviour, not an error.
 *
 * What does hold for every cell: lo <= hi, and when one read carries all of a group's signal, the upper bound is not 0
 * (that read is in about 63% of resamples, far above the 2.5% the upper bound needs).
 */
import { describe, expect, it } from 'vitest';
import { buildGroups, computeQuant } from './engine';
import { DEFAULT_QUANT_SPEC, normalizeQuantSpec } from './spec';
import type { BinnedUnit, MeasureData, MeasureDef } from './measures';

const layer: MeasureDef = { id: 'layer:tf', label: 'tf', source: 'layers', kind: 'fraction', unit: 'fraction of covered bp', enrichment: true, windowed: true, available: true };
const panels = [{ key: 'ds', datasetId: 'ds', label: 'DS' }];
const groups = buildGroups('datasets', { panels, clusterPanels: [], visible: [], clusterLabel: String });
const spec = normalizeQuantSpec({ ...DEFAULT_QUANT_SPEC, ci: 'bootstrap', minReads: 0, resamples: 1000 });

/** One read per bin: read i covers bin i only (cov 1) with signal s(i). */
function sparse(nb: number, s: (i: number) => number): MeasureData {
  const units = new Map<string, BinnedUnit>();
  for (let i = 0; i < nb; i++) units.set(`ds\u0001r${i}`, { idx: Int32Array.of(i), sig: Float64Array.of(s(i)), cov: Float64Array.of(1) });
  return { binned: { weights: new Float64Array(nb).fill(1), units, binBp: 10 } };
}

const run = (data: MeasureData) => computeQuant({ spec, measures: [{ def: layer, data }], groups, assignments: {}, boundsBp: 400, seed: 1 }).cells[0];

describe('bootstrap intervals of a curve mean', () => {
  it('one read per bin: the interval sits below the value (bins uncovered in a resample count 0), deterministically', () => {
    const c = run(sparse(40, i => (i % 2 ? 0.2 : 0.1)));
    expect(c.value).toBeCloseTo(0.15, 12);
    expect(c.lo).not.toBeNull();
    expect(c.lo!).toBeLessThanOrEqual(c.hi!);
    // About 63% of bins stay covered in a resample, so resample means centre near 0.63 × 0.15.
    expect(c.hi!).toBeLessThan(c.value!);
    // The same seed gives the same interval.
    const again = run(sparse(40, i => (i % 2 ? 0.2 : 0.1)));
    expect([again.lo, again.hi]).toEqual([c.lo, c.hi]);
  });

  it('well-covered bins: the interval contains the value', () => {
    const units = new Map<string, BinnedUnit>();
    for (let r = 0; r < 200; r++) {
      const idx = Int32Array.from({ length: 40 }, (_, i) => i);
      units.set(`ds\u0001r${r}`, { idx, sig: Float64Array.from(idx, i => ((r + i) % 5 === 0 ? 1 : 0)), cov: new Float64Array(40).fill(1) });
    }
    const c = run({ binned: { weights: new Float64Array(40).fill(1), units, binBp: 10 } });
    expect(c.lo!).toBeLessThanOrEqual(c.value!);
    expect(c.hi!).toBeGreaterThanOrEqual(c.value!);
  });

  it('one read carries all the signal: the upper bound is above 0 and lo <= hi', () => {
    const units = new Map<string, BinnedUnit>();
    for (let r = 0; r < 30; r++) {
      const idx = Int32Array.from({ length: 20 }, (_, i) => i);
      units.set(`ds\u0001r${r}`, { idx, sig: Float64Array.from(idx, i => (r === 0 && i === 3 ? 1 : 0)), cov: new Float64Array(20).fill(1) });
    }
    const c = run({ binned: { weights: new Float64Array(20).fill(1), units, binBp: 10 } });
    expect(c.value!).toBeGreaterThan(0);
    expect(c.lo!).toBeLessThanOrEqual(c.hi!);
    expect(c.hi!).toBeGreaterThan(0);
  });
});
