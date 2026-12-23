/**
 * Variants › Compare on native SV bounds (3.2.1 V6): the server builds carrier groups and per-read units
 * (services/variant_quant.py: an insertion's carriers on their own inserted bases, a deletion's groups on the shared
 * sequence at its junction or flanks); the browser's engine (computeQuant) and its Python twin
 * (services/window_quant.compute_quant) compute the table from them. Both are held to
 * tests/fixtures/window_quant/variant_golden.json, which this test writes with FIBERBROWSER_WRITE_QUANT_GOLDEN=1;
 * tests/test_variants_compare.py checks the twin (and that the input is what the server gives) against the same files.
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { quantTsv } from './engine';
import { graphQuantResult } from '../graphPanel/carriers/GraphQuantCard';
import { normalizeQuantSpec } from './spec';

const ROOT = path.resolve(__dirname, '../../../../..');
const INPUT = path.join(ROOT, 'tests/fixtures/window_quant/variant_input.json');
const GOLDEN = path.join(ROOT, 'tests/fixtures/window_quant/variant_golden.json');

const clean = (v: unknown): unknown => JSON.parse(JSON.stringify(v, (_k, x) => (typeof x === 'number' && !Number.isFinite(x) ? null : x)));

describe('Compare on native SV bounds: the browser engine and its Python twin share a golden', () => {
  const input = JSON.parse(fs.readFileSync(INPUT, 'utf8')) as { cases: Array<Record<string, any>> };

  it('computes every case as the docked card does and matches the golden (or writes it)', () => {
    const out: Record<string, unknown> = {};
    for (const c of input.cases) {
      // The card's computation (graphQuantResult: the mean on these bounds; no test without a comparison).
      const result = graphQuantResult({ measures: c.defs, data: Object.fromEntries(Object.entries(c.units).map(([k, u]) => [k, { units: u as Record<string, number[]> }])),
        groups: c.groups, assignments: c.assignments, boundsBp: c.boundsBp, noComparison: c.noComparison }, normalizeQuantSpec(c.spec));
      out[c.name] = clean({ result, tsv: quantTsv(result, []) });
    }
    if (process.env.FIBERBROWSER_WRITE_QUANT_GOLDEN) {
      fs.writeFileSync(GOLDEN, JSON.stringify(out, null, 1));
      return;
    }
    const golden = JSON.parse(fs.readFileSync(GOLDEN, 'utf8')) as Record<string, unknown>;
    expect(Object.keys(out).sort()).toEqual(Object.keys(golden).sort());
    for (const name of Object.keys(golden)) expect(out[name], name).toEqual(golden[name]);
  }, 60_000);

  it('covers an insertion on its interior and junction (Wilson and the bootstrap), pooled carriers and a deletion', () => {
    const names = input.cases.map(c => c.name);
    expect(names).toEqual(expect.arrayContaining(['insertion_interior_carriers_datasets', 'insertion_junction_bootstrap', 'insertion_site_pooled',
      'deletion_junction_carriers_datasets', 'deletion_flanks_datasets']));
    const ins = input.cases.find(c => c.name === 'insertion_interior_carriers_datasets')!;
    expect(ins.groups.map((g: { id: string }) => g.id)).toEqual(['gc:sv:carrier', 'gc:sv:non-carrier']);
  });
});
