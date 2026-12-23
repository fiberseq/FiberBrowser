/**
 * Quantify by selection (HUB_32 P5): the groups come from the class combinations (patternGroups), over the reads
 * callable for every selected class, so a card's share equals the share derived from the Combinations rows.
 */
import fs from 'node:fs';
import path from 'node:path';
import { beforeAll, describe, expect, it } from 'vitest';
import type { FeatureStates } from '../../api/features';
import type { FeatureRef } from '../../stores/featureStore';
import { registerGeometryFeatures } from '../nucleosomes/geoHub';
import { classColumns, comboStats, foldStates } from '../classSelect/model';
import { buildGroups, cellReads, computeQuant } from './engine';
import { normalizeQuantSpec } from './spec';
import {
  defaultSelectionMeasures, selectionGroups, selectionMeasureDefs, selectionMeasureLabel, selectionPlan, selectionPlanText, selectionShareData, SELECT_EVERY,
} from './selection';

const ROOT = path.resolve(__dirname, '../../../../..');
const combos = JSON.parse(fs.readFileSync(path.join(ROOT, 'tests/fixtures/class_combinations/input.json'), 'utf8')).combinations as
  Array<{ name: string; refs: FeatureRef[]; states: FeatureStates; datasets: string[] }>;
const CASE = combos.find(c => c.name === 'fp_two_datasets_geometry_matched')!;

beforeAll(() => { registerGeometryFeatures(); });

function setup(groupBy: string[] = [], notCovered: 'separate' | 'exclude' = 'separate') {
  const columns = classColumns(CASE.refs);
  const folded = foldStates(CASE.states, CASE.refs, columns);
  const plan = selectionPlan(columns, groupBy, 6);
  const sg = selectionGroups(folded, plan, { notCovered, datasets: CASE.datasets.map(id => ({ id, label: id })) });
  return { columns, folded, plan, sg };
}

describe('the plan', () => {
  it('defaults to the first class; every combination; chosen classes by key or short name; the k cap', () => {
    const columns = classColumns(CASE.refs);
    expect(columns.map(c => c.short)).toEqual(['FP003', 'FP011', 'G1']);
    const first = selectionPlan(columns, undefined, 6);
    expect([first.groupIdx, first.mode, first.blocker]).toEqual([[0], 'first', null]);
    expect(selectionPlanText(first)).toBe('FP003 carriers vs non-carriers');
    expect(selectionPlan(columns, [SELECT_EVERY], 6).groupIdx).toEqual([0, 1, 2]);
    expect(selectionPlanText(selectionPlan(columns, [SELECT_EVERY], 6))).toBe('every combination of FP003 · FP011 · G1');
    expect(selectionPlan(columns, ['G1'], 6).groupIdx).toEqual([2]);
    expect(selectionPlan(columns, [columns[1].key, 'G1'], 6)).toMatchObject({ groupIdx: [1, 2], mode: 'classes' });
    expect(selectionPlan(columns, ['nope'], 6)).toMatchObject({ groupIdx: [0], mode: 'first' });
    expect(selectionPlan(columns, [], 2).blocker).toMatch(/combinations take up to 2/);
    expect(selectionPlan([], [], 6).blocker).toMatch(/no classes selected/);
    expect(defaultSelectionMeasures(first)).toEqual([`sel:${columns[1].key}`, `sel:${columns[2].key}`]);
    expect(selectionMeasureLabel(columns[0])).toBe('FP003 bound');
    expect(selectionMeasureLabel(columns[2])).toBe('G1 carried');
  });
});

describe('groups and the Combinations rows', () => {
  it('carriers vs non-carriers per dataset, Not covered last; ids are the state keys', () => {
    const { sg } = setup();
    expect(sg.groups.map(g => g.id)).toEqual(['sel:1|dsA', 'sel:0|dsA', 'sel:na|dsA', 'sel:1|dsB', 'sel:0|dsB', 'sel:na|dsB']);
    expect(sg.groups.map(g => g.title).slice(0, 3)).toEqual(['FP003+ · dsA', 'FP003− · dsA', 'Not covered · dsA']);
    // buildGroups hands the selection's groups through (the engine's one entry point).
    expect(buildGroups('selection', { panels: [], clusterPanels: [], visible: [], clusterLabel: String, selection: sg.groups })).toBe(sg.groups);
    expect(buildGroups('selection', { panels: [], clusterPanels: [], visible: [], clusterLabel: String })).toEqual([]);
  });

  it('a share in a group equals the Combinations rows (count with both / count with the grouped class), to 1e-12', () => {
    const { columns, folded, plan, sg } = setup();
    const stats = comboStats(folded, columns.map(c => c.short), CASE.datasets);
    const ids = defaultSelectionMeasures(plan);
    const data = selectionShareData(folded, columns, ids);
    const defs = new Map(selectionMeasureDefs(columns).map(d => [d.id, d]));
    const result = computeQuant({ spec: normalizeQuantSpec({ comparison: 'selection' }), measures: ids.map(id => ({ def: defs.get(id)!, data: data[id] })),
      groups: sg.groups, assignments: sg.assignments, boundsBp: 0, seed: 1 });
    for (const ds of CASE.datasets) {
      for (const state of ['1', '0']) {
        const rows = stats.rows.filter(r => r.key[0] === state);
        const n = rows.reduce((a, r) => a + r.perDataset[ds].count, 0);
        for (const [ci, id] of [[1, ids[0]], [2, ids[1]]] as const) {
          const k = rows.filter(r => r.key[ci] === '1').reduce((a, r) => a + r.perDataset[ds].count, 0);
          const cell = result.cells.find(c => c.group === `sel:${state}|${ds}` && c.measure === id)!;
          expect([cell.n, cell.k]).toEqual([n, k]);
          expect(Math.abs(cell.value! - k / n)).toBeLessThan(1e-12);
        }
      }
      // The groups hold the callable reads (Combinations' denominator) and Not covered.
      expect((sg.counts[ds]['1'] ?? 0) + (sg.counts[ds]['0'] ?? 0)).toBe(stats.byDataset[ds].callable);
      expect(sg.counts[ds].na).toBe(stats.byDataset[ds].notCovered - stats.byDataset[ds].uncalled);
    }
    // Cell → reads: a share's members in that group, read names as the states key them.
    const reads = cellReads(data[ids[0]], 'share', sg.groups[0], sg.assignments);
    expect(reads.dsA.length).toBe(result.cells.find(c => c.group === 'sel:1|dsA' && c.measure === ids[0])!.k);
  });

  it('every combination: one group per Combinations row, the same counts', () => {
    const { columns, folded, sg } = setup([SELECT_EVERY]);
    const stats = comboStats(folded, columns.map(c => c.short), CASE.datasets);
    for (const row of stats.rows) for (const ds of CASE.datasets) expect(sg.counts[ds][row.key] ?? 0).toBe(row.perDataset[ds].count);
    expect(sg.keys.slice(0, -1)).toEqual(stats.rows.map(r => r.key));
  });

  it('notCovered "exclude" leaves those reads out of every group', () => {
    const { sg } = setup([], 'exclude');
    expect(sg.groups.some(g => g.id.startsWith('sel:na'))).toBe(false);
    expect(Object.values(sg.counts).every(c => !('na' in c))).toBe(true);
  });
});

describe('the spec', () => {
  it('keeps comparison selection and its grouping; an older spec loads without one', () => {
    expect(normalizeQuantSpec({ comparison: 'selection', selectionGroupBy: ['G1', '', 3, 'G1'] })).toMatchObject({ comparison: 'selection', selectionGroupBy: ['G1'] });
    expect(normalizeQuantSpec({ comparison: 'clusters' }).selectionGroupBy).toBeUndefined();
    expect(normalizeQuantSpec({ comparison: 'selection', selectionGroupBy: [] }).selectionGroupBy).toBeUndefined();
  });
});
