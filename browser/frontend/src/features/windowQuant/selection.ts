/**
 * Quantify by selection (3.2 hub Quantify, comparison 'selection'): the groups are the combinations of the selected
 * classes, from the engine the Combinations tab and Cluster into combinations use (`patternGroups` over the folded
 * per-read states of /api/features/states).
 *
 * - **Reads grouped**: the reads callable for every selected class (the Combinations tab's denominator), so a share in
 *   a group equals the share derived from the Combinations rows; reads not callable for some class are the "Not
 *   covered" group (classSelectParams.notCovered 'separate') or left out ('exclude').
 * - **Grouping** (`spec.selectionGroupBy`): empty = the first selected class, carriers against non-carriers (the
 *   default); `['*']` = every combination of the selected classes; class keys (or short names) = those classes'
 *   combinations. The k cap is classSelectParams.maxK, as for Combinations.
 * - **Groups** are per dataset × state (`sel:<state>|<dataset>`: stable ids for the reference, kept cards and the
 *   golden). Membership goes through the engine's usual cluster match: a synthetic assignment per dataset
 *   (`sel:<dataset>` → read → state index), so computeQuant and cellReads work unchanged.
 * - **Measures**: one share per selected class (`sel:<class key>`, the same folded state: '1' carries it, '0' callable
 *   without it), registered as the "Selected classes" measure source; the default measures are the classes not
 *   grouped on.
 *
 * Pure functions here; the Python twin is browser/services/window_quant_selection.py (golden:
 * tests/fixtures/window_quant/selection_golden.json).
 */
import type { FeatureStates } from '../../api/features';
import { patternGroups } from '../../utils/featureClustering';
import { classColumns, comboLabel, foldStates, kCapMessage, type ClassColumn, type NotCovered } from '../classSelect/model';
import type { FeatureRef } from '../../stores/featureStore';
import type { Assignments, QuantGroupDef } from './engine';
import { unitKey, type MeasureData, type MeasureDef } from './measures';
import { shareSums, type UnitSums } from './windowMaths';

export const SELECTION_SOURCE = 'selection';
/** selectionGroupBy value for "every combination of the selected classes". */
export const SELECT_EVERY = '*';
export const NOT_COVERED_TITLE = 'Not covered';

export const selectionMeasureId = (classKey: string): string => `sel:${classKey}`;
export const isSelectionMeasure = (id: string): boolean => id.startsWith('sel:');
export const selectionPanelKey = (dataset: string): string => `sel:${dataset}`;

const VERB: Record<string, string> = { 'fp-class': 'bound', 'nfr': 'open', 'nfr-variant': 'open', 'nuc-geometry': 'carried', 'peaks-peak': 'open' };
/** "FP3 bound", "N1 V1 open", "G1 carried": a class's share measure. */
export const selectionMeasureLabel = (c: Pick<ClassColumn, 'short' | 'kind'>): string => `${c.short} ${VERB[c.kind] ?? 'present'}`;

export interface SelectionPlan {
  columns: ClassColumn[];
  /** Indices (into columns) of the classes the groups come from. */
  groupIdx: number[];
  mode: 'first' | 'every' | 'classes';
  blocker: string | null;
}

/** Which classes the groups come from, and why nothing can be grouped (no class, more than maxK). */
export function selectionPlan(columns: ClassColumn[], groupBy: readonly string[] | undefined, maxK: number): SelectionPlan {
  if (!columns.length) {
    return { columns, groupIdx: [], mode: 'first', blocker: 'Quantify by selection: no classes selected here. Right-click a class in the tracks above the reads (or a row in the hub) to select it.' };
  }
  const cap = kCapMessage(columns.length, maxK);
  const want = (groupBy ?? []).filter(Boolean);
  let groupIdx: number[];
  let mode: SelectionPlan['mode'];
  if (want.includes(SELECT_EVERY)) { groupIdx = columns.map((_, i) => i); mode = 'every'; } else {
    groupIdx = columns.map((c, i) => (want.includes(c.key) || want.includes(c.short) ? i : -1)).filter(i => i >= 0);
    mode = groupIdx.length ? 'classes' : 'first';
    if (!groupIdx.length) groupIdx = [0];
  }
  return { columns, groupIdx, mode, blocker: cap };
}

/** "G1 carriers vs non-carriers" / "every combination of G1 · FP3 · N1" / "combinations of G1 · FP3". */
export function selectionPlanText(plan: Pick<SelectionPlan, 'columns' | 'groupIdx' | 'mode'>): string {
  const names = plan.groupIdx.map(i => plan.columns[i]?.short).filter(Boolean);
  if (!names.length) return '';
  if (plan.mode === 'every') return `every combination of ${names.join(' · ')}`;
  if (names.length === 1) return `${names[0]} carriers vs non-carriers`;
  return `combinations of ${names.join(' · ')}`;
}

export interface SelectionGroups {
  groups: QuantGroupDef[];
  /** `sel:<dataset>` → read → state index (the engine's cluster match). */
  assignments: Assignments;
  /** The grouped states, in group order ('na' last when kept). */
  keys: string[];
  /** Per dataset: reads in each state key. */
  counts: Record<string, Record<string, number>>;
}

export interface SelectionDataset { id: string; label: string; color?: string }

/**
 * The groups of a plan over folded states (foldStates over the selected refs): reads callable for every class keep
 * their combination over the grouped classes; the rest are Not covered (kept or left out by `notCovered`).
 */
export function selectionGroups(folded: FeatureStates, plan: Pick<SelectionPlan, 'columns' | 'groupIdx' | 'mode'>, opts: {
  notCovered: NotCovered; datasets: SelectionDataset[];
}): SelectionGroups {
  const { columns, groupIdx } = plan;
  const shorts = columns.map(c => c.short);
  const reps = columns.map(c => c.refs[0]);
  const input = patternGroups(folded, reps, { notCovered: opts.notCovered, naLabel: NOT_COVERED_TITLE, shortNames: shorts });
  const collapse = (key: string) => groupIdx.map(i => key[i] ?? '.').join('');
  // State keys over the grouped classes, in patternGroups order (largest first), each once.
  let keys: string[] = [];
  for (const g of input.groups) if (g.key !== 'na') { const k = collapse(g.key); if (!keys.includes(k)) keys.push(k); }
  // Carriers before non-carriers when grouping on chosen classes ('1' > '0' > '.'); every combination keeps the
  // Combinations tab's order.
  if (plan.mode !== 'every') keys = [...keys].sort((a, b) => (a < b ? 1 : a > b ? -1 : 0));
  const hasNa = input.groups.some(g => g.key === 'na');
  if (hasNa) keys.push('na');
  const index = new Map(keys.map((k, i) => [k, i]));
  const idToKey = new Map(input.groups.map(g => [g.id, g.key === 'na' ? 'na' : collapse(g.key)]));
  const assignments: Assignments = {};
  const counts: Record<string, Record<string, number>> = {};
  for (const [ds, reads] of Object.entries(input.byDataset)) {
    const a: Record<string, number> = {};
    const c: Record<string, number> = {};
    for (const [read, id] of Object.entries(reads)) {
      const k = idToKey.get(id)!;
      a[read] = index.get(k)!;
      c[k] = (c[k] ?? 0) + 1;
    }
    assignments[selectionPanelKey(ds)] = a;
    counts[ds] = c;
  }
  const gShorts = groupIdx.map(i => shorts[i]);
  const present = opts.datasets.filter(d => folded.by_dataset[d.id]);
  const many = present.length > 1;
  // A state where a grouped class doesn't apply ('.': a footprint class of another dataset) is listed only in the
  // datasets that have it.
  const groups: QuantGroupDef[] = present.flatMap(d => keys.filter(k => !k.includes('.') || counts[d.id]?.[k]).map(k => {
    const label = k === 'na' ? NOT_COVERED_TITLE : comboLabel(k, gShorts) || `${gShorts.join(' · ')} not available here`;
    return { id: `sel:${k}|${d.id}`, title: many ? `${label} · ${d.label}` : label, color: d.color, dataset: d.id,
      match: [{ dataset: d.id, panelKey: selectionPanelKey(d.id), cluster: index.get(k)! }] };
  }));
  return { groups, assignments, keys, counts };
}

/** The share measure of each selected class (the folded state): one unit per read callable for the class. */
export function selectionShareData(folded: FeatureStates, columns: ClassColumn[], ids: readonly string[]): Record<string, MeasureData> {
  const out: Record<string, MeasureData> = {};
  columns.forEach((c, ci) => {
    const id = selectionMeasureId(c.key);
    if (!ids.includes(id)) return;
    const units = new Map<string, UnitSums>();
    const sampled: Record<string, { used: number }> = {};
    for (const [ds, reads] of Object.entries(folded.by_dataset)) {
      let n = 0;
      for (const [read, s] of Object.entries(reads)) {
        const ch = s[ci];
        if (ch !== '0' && ch !== '1') continue;
        units.set(unitKey(ds, read), shareSums(ch)!);
        n++;
      }
      if (n) sampled[ds] = { used: n };
    }
    out[id] = { units, sampled };
  });
  return out;
}

/** The selected classes' share measures (the picker's "Selected classes" group). */
export function selectionMeasureDefs(columns: ClassColumn[]): MeasureDef[] {
  return columns.map(c => {
    // The span is on one chromosome (the first ref's that has one): over hits it counts only at hits there.
    const chrom = c.refs.find(r => r.chrom)?.chrom;
    const on = c.refs.filter(r => !chrom || r.chrom === chrom);
    const starts = on.map(r => r.start).filter((x): x is number => typeof x === 'number');
    const ends = on.map(r => r.end).filter((x): x is number => typeof x === 'number');
    return { id: selectionMeasureId(c.key), label: selectionMeasureLabel(c), source: SELECTION_SOURCE, kind: 'share' as const, unit: 'share of reads',
      ...(c.colour ? { color: c.colour } : {}), enrichment: true, windowed: false,
      ...(starts.length && ends.length ? { span: [Math.min(...starts), Math.max(...ends)] as [number, number], ...(chrom ? { spanChrom: chrom } : {}) } : {}),
      available: true as const, note: 'the selected class\'s per-read state, as Combinations counts it' };
  });
}

/** The default measures of a selection comparison: the selected classes not grouped on (none: the caller's default). */
export function defaultSelectionMeasures(plan: Pick<SelectionPlan, 'columns' | 'groupIdx'>): string[] {
  return plan.columns.filter((_, i) => !plan.groupIdx.includes(i)).map(c => selectionMeasureId(c.key));
}

/** Fold the raw states over the selected refs (the classes as Combinations folds them). */
export function foldSelection(raw: FeatureStates, refs: FeatureRef[]): { columns: ClassColumn[]; folded: FeatureStates } {
  const columns = classColumns(refs);
  return { columns, folded: foldStates(raw, refs, columns) };
}
