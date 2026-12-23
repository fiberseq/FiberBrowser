/**
 * Combinations and the class table: the browser's engines and their Python twins (browser/services/class_combinations.py
 * and class_table.py, used by BrowserClient.get_combinations, get_classes and export_classes_tsv) give the same numbers.
 * Both compute from tests/fixtures/class_combinations/input.json (synthetic per-read states, densities and recaller
 * catalogs) and are checked against tests/fixtures/class_combinations/golden.json, which this test writes with
 * FIBERBROWSER_WRITE_COMBO_GOLDEN=1. tests/test_class_combinations_twin.py holds the Python side to the same file.
 */
import fs from 'node:fs';
import path from 'node:path';
import { beforeAll, describe, expect, it } from 'vitest';
import type { FeatureStates } from '../../api/features';
import type { ConsensusCatalog } from '../../api/consensusWorkflow';
import type { FeatureRef } from '../../stores/featureStore';
import { registerGeometryFeatures } from '../nucleosomes/geoHub';
import { registerNfr } from '../../lab/nfr/register';
import { classLabel } from '../../utils/classIdentity';
import { discrepancyFlags, formatRecallerTableTsv, pooledPrevalence, recallerChannels, recallerClassRows } from '../../utils/recallerTable';
import { classColumns, comboLabel, comboStats, densityMatchedShare, foldStates, kCapMessage, quantileEdges, wantsDensityMatch, type DensityMatch } from './model';

const ROOT = path.resolve(__dirname, '../../../../..');
const INPUT = path.join(ROOT, 'tests/fixtures/class_combinations/input.json');
const GOLDEN = path.join(ROOT, 'tests/fixtures/class_combinations/golden.json');

interface ComboCase {
  name: string; refs: FeatureRef[]; states: FeatureStates; density: Record<string, Record<string, number | null>> | null;
  datasets: string[]; opts: { bins?: number; minPerBin?: number }; densityMatch: DensityMatch;
}
interface TableCase { name: string; catalog: ConsensusCatalog; labels: Record<string, string>; notes: string[] }
const input = JSON.parse(fs.readFileSync(INPUT, 'utf8')) as { combinations: ComboCase[]; tables: TableCase[] };

/** JSON round trip: what the Python side reads (undefined fields dropped). */
const clean = <T>(v: T): T => JSON.parse(JSON.stringify(v)) as T;

function combo(c: ComboCase) {
  const columns = classColumns(c.refs);
  const folded = foldStates(c.states, c.refs, columns);
  const densityOn = wantsDensityMatch(columns, c.densityMatch, c.datasets.length);
  const stats = comboStats(folded, columns.map(col => col.short), c.datasets, densityOn && c.datasets.length > 1 ? c.density : null, c.opts);
  return clean({ columns: columns.map(({ refs, ...rest }) => ({ ...rest, refs: refs.length })), folded, densityOn, stats });
}

function table(c: TableCase) {
  const channels = recallerChannels(c.catalog, c.labels);
  const rows = recallerClassRows(c.catalog);
  return clean({
    channels, rows,
    names: rows.map(r => classLabel(r.family)),
    flags: rows.map(r => discrepancyFlags(r, channels)),
    pooled: rows.map(r => Object.fromEntries(r.datasets.map(ds => [ds, pooledPrevalence(r, channels.filter(ch => ch.datasetId === ds).map(ch => ch.key), 'molecules')]))),
    pooledEqual: rows.map(r => pooledPrevalence(r, channels.map(ch => ch.key), 'equal')),
    tsv: formatRecallerTableTsv(rows, channels, r => classLabel(r.family), c.notes),
  });
}

/** Small pure pieces, pinned on their own. */
function pieces() {
  const values = [3.5, 1, 9, 2.25, 7, 7, 4.125, 11, 0.5, 6];
  const items = values.map((d, i) => ({ dataset: i % 2 ? 'dsA' : 'dsB', density: d }));
  return clean({
    quantileEdges: [quantileEdges(values, 5), quantileEdges(values, 3), quantileEdges([4], 4)],
    densityMatchedShare: [densityMatchedShare(items, i => i % 3 === 0, ['dsA', 'dsB'], 2, 2), densityMatchedShare(items, () => true, ['dsA', 'dsB'], 5, 5),
      densityMatchedShare([], () => true, ['dsA'], 5, 5)],
    comboLabel: [comboLabel('1.0', ['FP3', 'G1', 'N1 V2']), comboLabel('01', ['FP3', 'FP3′'])],
    kCap: [kCapMessage(6, 6), kCapMessage(7, 6)],
    classLabel: ['class_025', 'cr_25', 'F0004', 'class A', 7, '', 'Class   B'].map(v => classLabel(v)),
  });
}

describe('Combinations and the class table: the browser engines and their Python twins share a golden', () => {
  beforeAll(() => { registerGeometryFeatures(); registerNfr(); });

  it('computes every case and matches the golden (or writes it)', () => {
    const out = {
      combinations: Object.fromEntries(input.combinations.map(c => [c.name, combo(c)])),
      tables: Object.fromEntries(input.tables.map(c => [c.name, table(c)])),
      pieces: pieces(),
    };
    if (process.env.FIBERBROWSER_WRITE_COMBO_GOLDEN) {
      fs.writeFileSync(GOLDEN, JSON.stringify(out, null, 1) + '\n');
      return;
    }
    const golden = JSON.parse(fs.readFileSync(GOLDEN, 'utf8')) as typeof out;
    expect(Object.keys(out.combinations).sort()).toEqual(Object.keys(golden.combinations).sort());
    for (const name of Object.keys(golden.combinations)) expect(out.combinations[name], name).toEqual(golden.combinations[name]);
    for (const name of Object.keys(golden.tables)) expect(out.tables[name], name).toEqual(golden.tables[name]);
    expect(out.pieces).toEqual(golden.pieces);
  });

  it('covers density matching on, off, forced and failed, an unavailable class, numbered short names and every flag kind', () => {
    const golden = JSON.parse(fs.readFileSync(GOLDEN, 'utf8'));
    const combos = Object.values(golden.combinations) as Array<{ stats: { matched: boolean; byDataset: Record<string, { available: boolean[] }> }; columns: Array<{ short: string }> }>;
    expect(combos.some(c => c.stats.matched)).toBe(true);
    expect(combos.some(c => !c.stats.matched)).toBe(true);
    expect(combos.some(c => Object.values(c.stats.byDataset).some(d => d.available.includes(false)))).toBe(true);
    expect(combos.some(c => c.columns.some(col => col.short.includes('′')))).toBe(true);
    const kinds = new Set((Object.values(golden.tables) as Array<{ flags: Array<Array<{ kind: string }>> }>).flatMap(t => t.flags.flat().map(f => f.kind)));
    for (const k of ['one_strand', 'strand_gap', 'assay_gap', 'unresolved']) expect(kinds.has(k), k).toBe(true);
    // The kinds' own short names (registered above), not the fallbacks.
    expect(golden.combinations.nfr_variant_and_class_one_dataset.columns[0].short).toBe('N1 V2');
    expect(golden.combinations.empty_density_map.columns[0].short).toBe('L3');
  });
});
