/**
 * Quantify on graph bounds (3.2 graph-panel interactions): the server builds carrier groups and per-read units
 * (services/graph_panel/carriers.py); the browser's engine (computeQuant) and its Python twin
 * (services/window_quant.compute_quant) compute the table from them. Both are held to
 * tests/fixtures/window_quant/graph_golden.json, which this test writes with FIBERBROWSER_WRITE_QUANT_GOLDEN=1;
 * tests/test_graph_carriers.py checks the twin (and the server's grouping) against the same file.
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { computeQuant, quantTsv, type QuantGroupDef } from './engine';
import { normalizeQuantSpec } from './spec';
import type { MeasureDef } from './measures';
import type { UnitSums } from './windowMaths';

const ROOT = path.resolve(__dirname, '../../../../..');
const INPUT = path.join(ROOT, 'tests/fixtures/window_quant/graph_input.json');
const GOLDEN = path.join(ROOT, 'tests/fixtures/window_quant/graph_golden.json');

interface Case { name: string; spec: Record<string, unknown>; defs: Array<Omit<MeasureDef, 'available'>>; units: Record<string, Record<string, number[]>>;
  groups: QuantGroupDef[]; assignments: Record<string, Record<string, number>>; boundsBp: number }

const clean = (v: unknown): unknown => JSON.parse(JSON.stringify(v, (_k, x) => (typeof x === 'number' && !Number.isFinite(x) ? null : x)));

export function graphQuantResult(c: Pick<Case, 'spec' | 'defs' | 'units' | 'groups' | 'assignments' | 'boundsBp'>) {
  const spec = normalizeQuantSpec(c.spec);
  const measures = c.defs.map(def => ({ def: { ...def, available: true as const },
    data: { units: new Map(Object.entries(c.units[def.id] ?? {}).map(([k, v]) => [k, v as unknown as UnitSums])) } }));
  return computeQuant({ spec, measures, groups: c.groups, assignments: c.assignments, boundsBp: c.boundsBp, seed: spec.bootSeed ?? spec.seed });
}

describe('Quantify on graph bounds: the browser engine and its Python twin share a golden', () => {
  const input = JSON.parse(fs.readFileSync(INPUT, 'utf8')) as { cases: Case[] };

  it('computes every carrier case and matches the golden (or writes it)', () => {
    const out: Record<string, unknown> = {};
    for (const c of input.cases) {
      const result = graphQuantResult(c);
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

  it('covers every graph comparison, a homozygous feature with carriers only, Wilson and the bootstrap', () => {
    const comps = new Set(input.cases.map(c => (c as unknown as { comparison: string }).comparison));
    for (const k of ['carriers-datasets', 'carriers', 'haplotype-datasets', 'datasets']) expect(comps.has(k)).toBe(true);
    const hom = input.cases.find(c => c.name === 'homozygous_carriers_only')!;
    expect(hom.groups.every(g => g.id.endsWith(':carrier'))).toBe(true);
    const r = graphQuantResult(hom);
    expect(r.groups.map(g => g.id)).toEqual(["gc:A:carrier"]);
    expect(r.cells.filter(x => x.measure === 'graph:opening').every(x => x.method === 'wilson')).toBe(true);
  });
});
