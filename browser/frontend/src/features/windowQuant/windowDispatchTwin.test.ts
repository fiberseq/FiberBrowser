/**
 * Saved named windows: which windows a Quantify run computes over and whether it runs per window (effectiveWindows +
 * windowsMulti). The headless twin (services/window_quant.py effective_windows / windows_multi, used by
 * meta_locus_numbers.quantify to replay a session) is held to the same fixture by tests/test_window_quant_twin.py.
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { normalizeNamedWindows } from './spec';
import { effectiveWindows, windowsMulti } from './windows';

const FIX = path.resolve(__dirname, '../../../../../tests/fixtures/window_quant/window_dispatch.json');
const fixture = JSON.parse(fs.readFileSync(FIX, 'utf8')) as { cases: Array<{ name: string; bounds: 'window' | 'region' | 'sites' | 'hits'; measureIds: string[]; windows: unknown[]; expect: { windows: Array<{ id: string; measures: string[]; stat: string }>; multi: boolean } }> };

describe('saved windows: the browser and the headless replay dispatch alike', () => {
  for (const c of fixture.cases) {
    it(c.name, () => {
      const named = normalizeNamedWindows(c.windows);
      const wins = effectiveWindows({ named, measureIds: c.measureIds, spec: { bounds: c.bounds, familyWindows: 'own' }, familySpan: () => null });
      expect(wins.map(w => ({ id: w.id, measures: w.measures, stat: w.stat }))).toEqual(c.expect.windows);
      expect(windowsMulti(wins, named)).toBe(c.expect.multi);
    });
  }
});
