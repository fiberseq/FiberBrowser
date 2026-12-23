/**
 * Class selection (right-click on the class tracks above the reads): the pure model behind it.
 *
 * The selection itself is the browser store's `selectedFeatures` (the same list the main toolbar's Cluster, Sort and
 * Filter and the feature hub act on; saved with sessions and undo steps). This module turns that list into the
 * classes a user picked and computes on the per-read states `/api/features/states` returns ('1' has it, '0' spans it
 * without it, '.' not callable):
 *
 * - **classes (columns)**: a footprint class is per dataset; the same family in several datasets of one Find classes
 *   run is one class (one column), as the feature hub lists it. NFR variants and regularity geometries pool their
 *   datasets already;
 * - **combinations**: one per present/absent pattern over the k classes (`patternGroups`, the engine the toolbar's
 *   combinatorial Cluster uses), named "G1+ FP3− NFR2+"; reads not callable for some class go to "Not covered" (or are
 *   left out), never counted as absent;
 * - **quantification**: per dataset, each combination's count and share of the reads callable for every class there,
 *   each class's prevalence, and (for comparisons that involve regularity geometries) the shares standardised to the
 *   pooled m6A/kb distribution, by FiberHMM's rule for geometry shares (`fiberhmm.nuc.geometries.density_matched_shares`:
 *   pooled density quintiles, bins where a dataset has fewer than 5 reads left out for every dataset, pooled bin
 *   weights).
 */
import type { FeatureStates, FeatureStateInfo } from '../../api/features';
import { featureKey, featureKindDef, featureShortName, type FeatureRef } from '../../stores/featureStore';
import type { HubSelected } from '../hub/hubState';
import { hitSelectionEntry } from '../hub/hubState';
import type { FeatureSet } from '../hub/types';

// ---------------------------------------------------------------- parameters
export type NotCovered = 'separate' | 'exclude';
export type FpPartners = 'family' | 'dataset';
export type ClusterEngine = 'patterns' | 'planners';
export type DensityMatch = 'regularity' | 'always' | 'off';
export type FilterMode = 'all' | 'any' | 'none';

export interface ClassSelectParams {
  /** Most classes a combinatorial grouping takes: k classes make up to 2^k groups. */
  maxK: number;
  /** Reads not callable for a selected class: a separate "Not covered" group, or left out of the groups. */
  notCovered: NotCovered;
  /** A footprint class picked in one dataset's track: the same family in every dataset of the run, or that dataset only. */
  fpPartners: FpPartners;
  /** "Cluster into combinations": always the per-read pattern engine, or a panel's own grouping when one takes the
   * selection (the NFR panel's variant configurations), as the toolbar's Cluster does. */
  clusterEngine: ClusterEngine;
  /** Density-matched shares: when a regularity geometry is among the classes (the owner's rule), always, or never. */
  densityMatch: DensityMatch;
  /** Density quantile bins, and the fewest reads a dataset needs in a bin for the bin to count. */
  densityBins: number;
  densityMinPerBin: number;
  /** Pairwise association: the largest A–B distance paired (0: the selection's span). */
  pairMaxDistance: number;
  /** The Filter right-click and the bar's Filter button apply. */
  defaultFilter: FilterMode;
}

export const CLASS_SELECT_DEFAULTS: ClassSelectParams = {
  maxK: 6, notCovered: 'separate', fpPartners: 'family', clusterEngine: 'patterns', densityMatch: 'regularity',
  densityBins: 5, densityMinPerBin: 5, pairMaxDistance: 0, defaultFilter: 'all',
};

export const MAX_K_LIMIT = 8;

/** Parameters from a session (well formed; unknown values fall back to the defaults). */
export function normalizeParams(v: unknown): ClassSelectParams {
  const o = (v && typeof v === 'object' ? v : {}) as Record<string, unknown>;
  const int = (x: unknown, d: number, lo: number, hi: number) => (typeof x === 'number' && Number.isFinite(x) ? Math.min(hi, Math.max(lo, Math.round(x))) : d);
  const pick = <T extends string>(x: unknown, allowed: readonly T[], d: T): T => (allowed.includes(x as T) ? x as T : d);
  const D = CLASS_SELECT_DEFAULTS;
  return {
    maxK: int(o.maxK, D.maxK, 1, MAX_K_LIMIT),
    notCovered: pick(o.notCovered, ['separate', 'exclude'] as const, D.notCovered),
    fpPartners: pick(o.fpPartners, ['family', 'dataset'] as const, D.fpPartners),
    clusterEngine: pick(o.clusterEngine, ['patterns', 'planners'] as const, D.clusterEngine),
    densityMatch: pick(o.densityMatch, ['regularity', 'always', 'off'] as const, D.densityMatch),
    densityBins: int(o.densityBins, D.densityBins, 2, 20),
    densityMinPerBin: int(o.densityMinPerBin, D.densityMinPerBin, 1, 1000),
    pairMaxDistance: int(o.pairMaxDistance, D.pairMaxDistance, 0, 1_000_000),
    defaultFilter: pick(o.defaultFilter, ['all', 'any', 'none'] as const, D.defaultFilter),
  };
}

/** Why k classes are too many for a combinatorial grouping (null: they are not). */
export function kCapMessage(k: number, maxK: number): string | null {
  if (k <= maxK) return null;
  return `${k} classes selected: combinations take up to ${maxK} (k classes make up to 2^k = ${2 ** k} groups, `
    + `too many to read and too few reads per group). Remove some, or raise the limit in the selection options.`;
}

// ---------------------------------------------------------------- classes (columns)
/** A class's identity across datasets: a per-dataset kind (footprint class) without its dataset. */
export function classKey(r: FeatureRef): string {
  if (featureKindDef(r.kind)?.perDataset) return `${r.kind}|${r.source}|${r.id}|*${r.chrom ? `|${r.chrom}` : ''}`;
  return featureKey(r);
}

const KIND_PREFIX: Record<string, string> = { 'fp-class': 'FP' };

/** "FP3", "G1", "NFR2 V1": the name combination labels use. */
export function classShortName(r: FeatureRef): string {
  const prefix = KIND_PREFIX[r.kind];
  if (prefix) {
    const raw = (r.label || r.id).replace(/^class\s*/i, '').replace(/^#/, '').trim();
    return `${prefix}${raw}`;
  }
  return featureShortName(r);
}

export interface ClassColumn {
  key: string;
  /** "FP3" */
  short: string;
  /** "Class 3" (the label it has in its panel). */
  label: string;
  kind: string;
  typeId: string;
  colour?: string;
  /** Its refs (one per dataset for footprint classes). */
  refs: FeatureRef[];
}

/** The selected classes, in selection order (a class's refs together). */
export function classColumns(refs: FeatureRef[]): ClassColumn[] {
  const out: ClassColumn[] = [];
  const at = new Map<string, number>();
  for (const r of refs) {
    const key = classKey(r);
    const i = at.get(key);
    if (i != null) { out[i].refs.push(r); continue; }
    at.set(key, out.length);
    out.push({ key, short: classShortName(r), label: r.label || r.id, kind: r.kind, typeId: featureKindDef(r.kind)?.typeId ?? r.kind,
      ...(r.colour ? { colour: r.colour } : {}), refs: [r] });
  }
  // Two classes with one short name (two runs' "FP3"): number them so labels stay distinct.
  const seen = new Map<string, number>();
  for (const c of out) {
    const n = (seen.get(c.short) ?? 0) + 1;
    seen.set(c.short, n);
    if (n > 1) c.short = `${c.short}′${n > 2 ? n - 1 : ''}`;
  }
  return out;
}

/** "G1 · FP3 · NFR2" */
export function selectionText(columns: ClassColumn[]): string {
  return columns.map(c => c.short).join(' · ');
}

/** "G1+ FP3− NFR2+": one combination's name ('.' = the class does not apply in that dataset, left out). */
export function comboLabel(key: string, shorts: string[]): string {
  return [...key].map((c, i) => (c === '.' ? '' : `${shorts[i]}${c === '1' ? '+' : '−'}`)).filter(Boolean).join(' ');
}

// ---------------------------------------------------------------- folding refs into classes
/**
 * The states per class (column) rather than per ref: a read's state for a class is its own dataset's ref's state;
 * a class with no ref applying to the read's dataset is '.' there and listed as not available in that dataset.
 * The folded `features` carry the union of datasets and the summed counts.
 */
export function foldStates(states: FeatureStates, refs: FeatureRef[], columns: ClassColumn[]): FeatureStates {
  const index = new Map(refs.map((r, i) => [featureKey(r), i]));
  const colRefs = columns.map(c => c.refs.map(r => index.get(featureKey(r))).filter((i): i is number => i != null));
  const applies = (info: FeatureStateInfo | undefined, ref: FeatureRef, ds: string) =>
    (info && info.datasets.length ? info.datasets.includes(ds) : (ref.datasetId ?? ds) === ds);
  const features: FeatureStateInfo[] = columns.map((c, ci) => {
    const infos = colRefs[ci].map(i => states.features[i]).filter(Boolean);
    const sum = (field: 'members' | 'evaluated') => {
      const o: Record<string, number> = {};
      for (const info of infos) for (const [ds, n] of Object.entries(info[field] ?? {})) o[ds] = (o[ds] ?? 0) + n;
      return o;
    };
    const first = infos[0];
    return { kind: c.kind as FeatureRef['kind'], source: c.refs[0].source, id: c.refs[0].id, dataset_id: null, label: c.label,
      datasets: [...new Set(colRefs[ci].flatMap(i => (states.features[i]?.datasets?.length ? states.features[i].datasets
        : refs[i].datasetId ? [refs[i].datasetId!] : [])))],
      span: first?.span ?? null, members: sum('members'), evaluated: sum('evaluated') };
  });
  const by_dataset: FeatureStates['by_dataset'] = {};
  for (const [ds, reads] of Object.entries(states.by_dataset)) {
    const pick = colRefs.map(list => list.find(i => applies(states.features[i], refs[i], ds)));
    const out: Record<string, string> = {};
    for (const [name, s] of Object.entries(reads)) out[name] = pick.map(i => (i == null ? '.' : s[i] ?? '.')).join('');
    by_dataset[ds] = out;
  }
  return { features, by_dataset };
}

/** Per dataset: which classes apply there (a footprint class of another dataset does not). */
export function availability(folded: FeatureStates, datasets: string[]): Record<string, boolean[]> {
  return Object.fromEntries(datasets.map(ds => [ds, folded.features.map(f => !f.datasets.length || f.datasets.includes(ds))]));
}

// ---------------------------------------------------------------- read predicates
/** A read's verdict under a filter over the classes that apply in its dataset (null: not callable for them). */
export function passes(state: string, applies: boolean[], mode: FilterMode | { exact: string }): boolean | null {
  const idx = applies.map((a, i) => (a ? i : -1)).filter(i => i >= 0);
  if (!idx.length) return null;
  if (typeof mode === 'object') {
    if (idx.some(i => state[i] !== '0' && state[i] !== '1')) return null;
    return idx.every(i => state[i] === mode.exact[i]);
  }
  const called = idx.map(i => state[i]);
  if (mode === 'any') return called.some(c => c === '1') ? true : called.every(c => c === '0') ? false : null;
  if (mode === 'none') return called.some(c => c === '1') ? false : called.every(c => c === '0') ? true : null;
  // all: every class present; one known absence already fails
  if (called.some(c => c === '0')) return false;
  return called.every(c => c === '1') ? true : null;
}

// ---------------------------------------------------------------- quantification
export interface ComboRow {
  key: string;
  label: string;
  /** Per dataset: reads in it, share of the dataset's reads callable for every class there, density-matched share. */
  perDataset: Record<string, { count: number; fraction: number | null; matched?: number | null }>;
  total: number;
}

export interface DatasetSummary {
  /** Reads with a state for some class. */
  reads: number;
  /** Reads callable for every class available there (the denominator of the shares). */
  callable: number;
  /** Reads not callable for some class there, with the reads that have no state for any: Cluster's "Not covered"
   * group, read for read. */
  notCovered: number;
  /** Of `notCovered`: reads with no state for any class here (not in `reads`). */
  uncalled: number;
  available: boolean[];
  prevalence: Array<{ members: number; evaluated: number; fraction: number | null; matched?: number | null }>;
  /** Median m6A per kb of the callable reads (density matching on). */
  medianDensity?: number | null;
  /** Callable reads with a density, and the bins used, when shares are density matched. */
  densityReads?: number;
}

export interface ComboStats {
  columns: string[];
  datasets: string[];
  rows: ComboRow[];
  byDataset: Record<string, DatasetSummary>;
  /** Shares are density matched (and how). */
  matched: boolean;
  matchNote?: string;
  /** read -> combination key, per dataset (callable reads only), for filters and cluster parity. */
  keyOf: Record<string, Record<string, string>>;
}

const median = (xs: number[]): number | null => {
  if (!xs.length) return null;
  const s = [...xs].sort((a, b) => a - b);
  const m = s.length >> 1;
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
};

/** Pooled quantile edges (inner), as numpy.quantile's default linear interpolation gives them. */
export function quantileEdges(values: number[], bins: number): number[] {
  const s = [...values].sort((a, b) => a - b);
  const out: number[] = [];
  for (let k = 1; k < bins; k++) {
    const pos = (s.length - 1) * (k / bins);
    const lo = Math.floor(pos), hi = Math.ceil(pos);
    out.push(s[lo] + (s[hi] - s[lo]) * (pos - lo));
  }
  return out;
}

/** numpy.searchsorted(edges, v, side='right') */
const binOf = (edges: number[], v: number) => { let b = 0; while (b < edges.length && edges[b] <= v) b++; return b; };

/**
 * Shares standardised to the pooled density distribution (FiberHMM's density_matched_shares rule, applied to any
 * outcome): items of all datasets are cut into pooled density quantile bins; each dataset's within-bin share of the
 * outcome is weighted by the pooled bin size; bins where a dataset has fewer than `minPerBin` items are left out for
 * every dataset. `outcome(i)` is true when item i has the outcome.
 */
export function densityMatchedShare(items: Array<{ dataset: string; density: number }>, outcome: (i: number) => boolean,
  datasets: string[], bins = 5, minPerBin = 5): Record<string, number | null> {
  const idx = items.map((it, i) => i).filter(i => Number.isFinite(items[i].density) && datasets.includes(items[i].dataset));
  if (!idx.length) return Object.fromEntries(datasets.map(d => [d, null]));
  const edges = quantileEdges(idx.map(i => items[i].density), bins);
  const b = idx.map(i => binOf(edges, items[i].density));
  const num: Record<string, number> = Object.fromEntries(datasets.map(d => [d, 0]));
  let w = 0;
  for (let k = 0; k < bins; k++) {
    const inb = idx.filter((_, j) => b[j] === k);
    const per = Object.fromEntries(datasets.map(d => [d, inb.filter(i => items[i].dataset === d)]));
    if (datasets.some(d => per[d].length < minPerBin)) continue;
    for (const d of datasets) num[d] += inb.length * per[d].filter(outcome).length / per[d].length;
    w += inb.length;
  }
  return Object.fromEntries(datasets.map(d => [d, w ? num[d] / w : null]));
}

/** Whether a comparison of these classes is density matched under the parameter. */
export function wantsDensityMatch(columns: Pick<ClassColumn, 'kind'>[], mode: DensityMatch, nDatasets: number): boolean {
  if (mode === 'off' || nDatasets < 2) return false;
  return mode === 'always' || columns.some(c => c.kind === 'nuc-geometry');
}

/**
 * Each dataset's reads in each combination, over the reads callable for every class available in that dataset, and
 * each class's prevalence; with `density` (dataset -> read -> m6A/kb), the shares also density matched.
 */
export function comboStats(folded: FeatureStates, shorts: string[], datasets: string[],
  density?: Record<string, Record<string, number | null | undefined>> | null,
  opts: { bins?: number; minPerBin?: number } = {}): ComboStats {
  const avail = availability(folded, datasets);
  const counts = new Map<string, Record<string, number>>();
  const keyOf: Record<string, Record<string, string>> = {};
  const byDataset: Record<string, DatasetSummary> = {};
  const items: Array<{ dataset: string; density: number; key: string; state: string }> = [];
  for (const ds of datasets) {
    const reads = folded.by_dataset[ds] ?? {};
    const applies = avail[ds];
    let callable = 0, notCovered = 0, uncalled = 0, n = 0;
    const dens: number[] = [];
    keyOf[ds] = {};
    for (const [name, s] of Object.entries(reads)) {
      // no state for any class here: not one of the dataset's reads for the shares, but in Cluster's Not covered group
      if (!applies.some((a, i) => a && s[i] !== '.')) { if (applies.some(Boolean)) { uncalled++; notCovered++; } continue; }
      n++;
      if (applies.some((a, i) => a && s[i] === '.')) { notCovered++; continue; }
      callable++;
      const key = [...s].map((c, i) => (applies[i] ? c : '.')).join('');
      keyOf[ds][name] = key;
      const row = counts.get(key) ?? {};
      row[ds] = (row[ds] ?? 0) + 1;
      counts.set(key, row);
      const d = density?.[ds]?.[name];
      if (d != null && Number.isFinite(d)) { dens.push(d); items.push({ dataset: ds, density: d, key, state: s }); }
    }
    const f = folded.features;
    byDataset[ds] = {
      reads: n, callable, notCovered, uncalled, available: applies,
      prevalence: f.map((info, i) => {
        if (!applies[i]) return { members: 0, evaluated: 0, fraction: null };
        const members = info.members?.[ds] ?? 0, evaluated = info.evaluated?.[ds] ?? 0;
        return { members, evaluated, fraction: evaluated ? members / evaluated : null };
      }),
      ...(density ? { medianDensity: median(dens), densityReads: dens.length } : {}),
    };
  }
  const total = (k: string) => Object.values(counts.get(k) ?? {}).reduce((a, b) => a + b, 0);
  const keys = [...counts.keys()].sort((a, b) => total(b) - total(a) || (a < b ? -1 : a > b ? 1 : 0));
  // Matching compares datasets where a combination means the same thing: those where every class is available.
  const usable = datasets.filter(ds => avail[ds].every(Boolean) && items.some(it => it.dataset === ds));
  const matched = Boolean(density) && usable.length > 1;
  const rows: ComboRow[] = keys.map(key => {
    const perDataset: ComboRow['perDataset'] = {};
    for (const ds of datasets) {
      const c = counts.get(key)?.[ds] ?? 0;
      const denom = byDataset[ds].callable;
      perDataset[ds] = { count: c, fraction: denom ? c / denom : null };
    }
    return { key, label: comboLabel(key, shorts), perDataset, total: total(key) };
  });
  let matchNote: string | undefined;
  if (matched) {
    for (const row of rows) {
      const m = densityMatchedShare(items, i => items[i].key === row.key, usable, opts.bins ?? 5, opts.minPerBin ?? 5);
      for (const ds of usable) row.perDataset[ds].matched = m[ds];
    }
    folded.features.forEach((_, ci) => {
      const m = densityMatchedShare(items, i => items[i].state[ci] === '1', usable, opts.bins ?? 5, opts.minPerBin ?? 5);
      for (const ds of usable) if (byDataset[ds].available[ci]) byDataset[ds].prevalence[ci].matched = m[ds];
    });
    matchNote = `m6A/kb matched: ${opts.bins ?? 5} pooled density bins, a bin counts when every dataset has at least `
      + `${opts.minPerBin ?? 5} callable reads in it (FiberHMM's rule for regularity geometry shares)`
      + `${usable.length < datasets.length ? `; ${datasets.length - usable.length} dataset(s) without every class or without densities are not matched` : ''}.`;
  }
  return { columns: shorts, datasets, rows, byDataset, matched, ...(matchNote ? { matchNote } : {}), keyOf };
}

// ---------------------------------------------------------------- the hub: selection entries and pairwise runs
/**
 * The hub selection entry of a class: its own (a regularity geometry carries one), else the provider hit whose legacy
 * refs hold one of its refs (a Find classes family, an NFR variant). Null: no hub set lists it in this view.
 */
export function hubEntryFor(column: ClassColumn, sets: FeatureSet[]): HubSelected | null {
  const own = column.refs.find(r => r.hubHit)?.hubHit;
  if (own) return own;
  const keys = new Set(column.refs.map(featureKey));
  for (const set of sets) {
    if (set.source.kind !== 'inline') continue;
    for (const hit of set.source.hits) {
      if (hit.legacyRefs?.some(r => keys.has(featureKey(r)))) return hitSelectionEntry(set, hit);
    }
  }
  return null;
}

export interface PairRun {
  /** Type ids of A and B (equal: a run within one type). */
  a: string;
  b: string;
  aColumns: number[];
  bColumns: number[];
}

/**
 * One M1 run per unordered pair of feature types among the classes (a type with itself when it has two or more):
 * FiberHMM's co-occurrence keeps one overlap rule per set (overlapping pairs of the same kind are not tested), so each
 * set carries one type.
 */
export function pairRuns(columns: Pick<ClassColumn, 'typeId'>[]): PairRun[] {
  const types = [...new Set(columns.map(c => c.typeId))];
  const of = (t: string) => columns.map((c, i) => (c.typeId === t ? i : -1)).filter(i => i >= 0);
  const out: PairRun[] = [];
  types.forEach((t, i) => {
    if (of(t).length >= 2) out.push({ a: t, b: t, aColumns: of(t), bColumns: of(t) });
    for (const u of types.slice(i + 1)) out.push({ a: t, b: u, aColumns: of(t), bColumns: of(u) });
  });
  return out;
}

/** Every unordered pair of classes, for the matrix (i < j). */
export function classPairs(k: number): Array<[number, number]> {
  const out: Array<[number, number]> = [];
  for (let i = 0; i < k; i++) for (let j = i + 1; j < k; j++) out.push([i, j]);
  return out;
}

/** The largest distance between two classes' anchors, plus one (what a pairwise run must pair). */
export function selectionSpan(columns: ClassColumn[]): number {
  const anchors = columns.flatMap(c => c.refs.filter(r => r.start != null && r.end != null).map(r => Math.floor((r.start! + r.end!) / 2)));
  if (anchors.length < 2) return 1;
  return Math.max(...anchors) - Math.min(...anchors) + 1;
}

// ---------------------------------------------------------------- the menu
export type ClassMenuAction =
  | 'cs:add' | 'cs:remove' | 'cs:only'
  | 'cs:filter-all' | 'cs:filter-any' | 'cs:filter-none'
  | 'cs:cluster' | 'cs:sort' | 'cs:hub' | 'cs:quantify' | 'cs:clear';

export interface ClassMenuItem { kind: 'item'; action: ClassMenuAction; label: string; icon: string; title?: string; disabled?: boolean }
export type ClassMenuEntry = ClassMenuItem | { kind: 'separator' } | { kind: 'heading'; label: string };

/** The class actions a right-click on a class offers (the track's own items; its common items follow). */
export function classMenuEntries(opts: { clicked: string; inSelection: boolean; selection: string[]; maxK: number; defaultFilter: FilterMode }): ClassMenuEntry[] {
  const k = opts.selection.length;
  const sel = k ? opts.selection.join(' · ') : 'nothing';
  const cap = kCapMessage(k, opts.maxK);
  const filterLabel = { all: 'with all of them', any: 'with any of them', none: 'with none of them' } as const;
  const filters: FilterMode[] = [opts.defaultFilter, ...(['all', 'any', 'none'] as FilterMode[]).filter(m => m !== opts.defaultFilter)];
  return [
    { kind: 'heading', label: `Selected: ${sel}` },
    opts.inSelection
      ? { kind: 'item', action: 'cs:remove', label: `Remove ${opts.clicked} from the selection`, icon: 'x' }
      : { kind: 'item', action: 'cs:add', label: `Add ${opts.clicked} to the selection`, icon: 'pin' },
    { kind: 'item', action: 'cs:only', label: `Select only ${opts.clicked}`, icon: 'target' },
    { kind: 'separator' },
    ...filters.map(m => ({ kind: 'item' as const, action: `cs:filter-${m}` as ClassMenuAction, label: `Filter reads ${filterLabel[m]}`,
      icon: 'filter', disabled: !k, title: m === 'none' ? 'Hide the reads that have any selected class (the read menu shows them again)'
        : `Keep the reads ${filterLabel[m]} (reads not callable for them are not kept)` })),
    { kind: 'item', action: 'cs:cluster', label: k ? `Cluster into combinations (up to ${2 ** Math.min(k, opts.maxK)} groups)` : 'Cluster into combinations',
      icon: 'split', disabled: !k || Boolean(cap), title: cap ?? 'One group per present/absent combination of the selected classes; reads not covered by one of them go to their own group' },
    { kind: 'item', action: 'cs:sort', label: 'Sort reads by combination', icon: 'reads', disabled: !k },
    { kind: 'separator' },
    { kind: 'item', action: 'cs:quantify', label: 'Quantify combinations in the feature hub', icon: 'stats', disabled: !k,
      title: 'Per dataset: each combination\'s reads and share, each class\'s prevalence, pairwise association' },
    { kind: 'item', action: 'cs:hub', label: 'Show in the feature hub', icon: 'layers', disabled: !k, title: 'Open the feature hub: its selection is this one (shared with the class tracks and the toolbar)' },
    { kind: 'item', action: 'cs:clear', label: 'Clear the selection', icon: 'x', disabled: !k },
  ];
}
