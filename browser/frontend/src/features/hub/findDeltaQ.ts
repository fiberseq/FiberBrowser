/**
 * Δ and q in the Find tables (3.2, HUB_32 P5; mock 02): per dataset, each feature's difference in share from the
 * reference dataset (the first open one) and its BH q, from the Differential engine (/api/plots/differential,
 * services/differential_run.py: one test per feature, the same statistic as Compare › Differential), for the features
 * of one Find run (a Find classes run's classes, an NFR run's variants, a geometry set).
 *
 * - Computed only when two or more datasets are open; one request per non-reference dataset (A = that dataset,
 *   B = the reference), so Δ = share(dataset) − share(reference).
 * - Cached by run id, the datasets, the full feature definitions (bounds, refs) and the run's revision (`revision`:
 *   its membership/catalog revision and the analysis settings). A tab's first view and each new run compute it once;
 *   switching tabs or re-rendering reuses it. A new revision of a run (a changed membership tier, edited
 *   assignments, a reloaded catalog) computes again and drops the run's older answers: the class keys and run id stay
 *   the same while the memberships behind them change.
 *
 * The Find tables (Footprint classes, NFR cards, the geometry table) call `useFindDeltaQ(runId, features)` and draw
 * `cellsFor(key)`; `DeltaQCell` (findDeltaQCell.tsx) is the column's cell.
 */
import { useEffect, useMemo, useState } from 'react';
import { fetchJson } from '../../api/sharedFetch';
import { spanningView, stateRefBody } from '../../api/features';
import { explicitReadFilterQuery } from '../../utils/signalFilters';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { hiddenReadsByDataset } from './selectionParity';
import { useBrowserStore } from '../../stores/browserStore';
import { useConsensusViewStore } from '../../stores/consensusViewStore';
import { useAnalysisSettingsKey } from '../../hooks/useAnalysisSettingsKey';
import type { FeatureRef } from '../../stores/featureStore';
import { selectionRefs, type HubSelected } from './hubState';
import type { DiffRow } from '../plots/differentialData';

/** A feature of a Find run, as the Differential engine takes it (a footprint class: its refs in each dataset). */
export interface FindFeature { key: string; label?: string | null; kind?: string | null; chrom: string; start: number; end: number; refs: FeatureRef[] }

export interface DeltaQ { delta: number | null; deltaLo: number | null; deltaHi: number | null; q: number | null; fracA: number | null; fracB: number | null;
  nA: number; nB: number; testable: boolean; reason: string | null;
  /** The dataset this Δ is taken against when it is not the table's reference (perFeatureDatasets). */
  against?: string }

export interface FindDeltaQResult {
  /** The dataset Δ is taken against (the first open one). */
  reference: string;
  /** The other datasets, in order (each its own Δ and q column). */
  datasets: string[];
  /** feature key -> dataset -> Δ and q. */
  byFeature: Record<string, Record<string, DeltaQ>>;
}

export interface FindDeltaQOptions { test?: 'fisher' | 'chi2'; minReads?: number; densityMatch?: boolean; densityBins?: number;
  /** The run's membership/catalog revision (and anything else that changes its memberships on the server). */
  revision?: string | number | null;
  /** Each feature compares only the datasets its state ref reads (its hub hit's `datasets`), against the first of
   *  them in pool order (Variants Find: a dataset read by the graph carrier rule is never in a pair; Codex audit 63
   *  G5 #18). */
  perFeatureDatasets?: boolean }

/** A hub hit as a Find feature (its state refs: legacy refs for a Find classes family, its own for a geometry). */
export function findFeatureOfHit(h: HubSelected): FindFeature {
  return { key: `${h.setId}|${h.hitId}`, label: h.label ?? h.hitId, kind: h.typeId, chrom: h.chrom, start: h.start, end: h.end, refs: selectionRefs([h]) };
}

/** The displayed population one Δ/q computation reads, captured once for all its requests (Codex 321 r1 #9): every
 *  read filter explicit (Max gap included), the reads hidden with Hide read, and with Spanning on the view. */
export interface DeltaQPopulation { readQuery: string; hidden: Record<string, string[]>; view?: { chrom: string; start: number; end: number } }

export function deltaQPopulationNow(): DeltaQPopulation {
  return { readQuery: explicitReadFilterQuery(), hidden: hiddenReadsByDataset(useBrowserStore.getState()), ...spanningView() };
}

export function deltaQBody(features: FindFeature[], dataset: string, reference: string, labels: Record<string, string>, o: FindDeltaQOptions = {},
  population?: DeltaQPopulation, refsOf: (f: FindFeature) => unknown[] = f => f.refs.map(stateRefBody)) {
  const hidden = population ? Object.fromEntries(Object.entries(population.hidden).filter(([d, ids]) => (d === dataset || d === reference) && ids.length)) : {};
  return {
    ...(Object.keys(hidden).length ? { hidden_reads: hidden } : {}),
    ...(population?.view ? { view: population.view } : {}),
    features: features.map(f => ({ key: f.key, label: f.label ?? f.key, kind: f.kind ?? null, chrom: f.chrom, start: f.start, end: f.end, refs: refsOf(f) })),
    groups: { A: { label: labels[dataset] ?? dataset, datasets: [dataset] }, B: { label: labels[reference] ?? reference, datasets: [reference] } },
    test: o.test ?? 'fisher', density_match: o.densityMatch ?? false, density_bins: o.densityBins ?? 5, replicate_aware: false, min_reads: o.minReads ?? 5,
  };
}

const pick = (r: DiffRow): DeltaQ => ({ delta: r.delta, deltaLo: r.deltaLo, deltaHi: r.deltaHi, q: r.q, fracA: r.fracA, fracB: r.fracB, nA: r.nA, nB: r.nB,
  testable: r.testable, reason: r.reason });

const CACHE = new Map<string, { runId: string; revision: string; p: Promise<FindDeltaQResult> }>();
const MAX_CACHE = 24;

const revisionOf = (o: FindDeltaQOptions) => String(o.revision ?? '');

/** The request identity: run, revision, datasets, every feature's full definition (as sent), and the test settings. */
export const findDeltaQKey = (runId: string, features: FindFeature[], datasets: string[], o: FindDeltaQOptions = {}): string =>
  JSON.stringify([runId, revisionOf(o), datasets,
    features.map(f => [f.key, f.label ?? f.key, f.kind ?? null, f.chrom, f.start, f.end, f.refs.map(stateRefBody)]),
    o.test ?? 'fisher', o.minReads ?? 5, o.densityMatch ? o.densityBins ?? 5 : 0, Boolean(o.perFeatureDatasets)]);

/**
 * Δ and q of a run's features for these datasets (the first is the reference), cached by run id; null with fewer than
 * two datasets or no features. `post` is the request (tests pass their own).
 */
export function computeFindDeltaQ(runId: string, features: FindFeature[], datasets: string[], labels: Record<string, string> = {}, o: FindDeltaQOptions = {},
  post?: (body: unknown) => Promise<{ rows: DiffRow[] }>, population: DeltaQPopulation = deltaQPopulationNow(),
): Promise<FindDeltaQResult> | null {
  if (datasets.length < 2 || !features.length || !runId) return null;
  // (one population for every request of this computation: a filter changed mid-way reaches none of them)
  const send = post ?? (body => fetchJson(`/api/plots/differential${population.readQuery}`, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body) }) as Promise<{ rows: DiffRow[] }>);
  // (every feature's provider refs materialized once: each request of this computation, and its key, read the same
  // policy; Codex 321 r2 #15)
  const frozen = new Map(features.map(f => [f.key, f.refs.map(stateRefBody)] as const));
  const refsOf = (f: FindFeature) => frozen.get(f.key) ?? f.refs.map(stateRefBody);
  const key = JSON.stringify([findDeltaQKey(runId, features, datasets, o), population, [...frozen]]);
  const revision = revisionOf(o);
  const hit = CACHE.get(key);
  if (hit) return hit.p;
  // A new revision of this run supersedes its older answers (their memberships are gone).
  for (const [k, v] of CACHE) if (v.runId === runId && v.revision !== revision) CACHE.delete(k);
  const [reference, ...others] = datasets;
  const p = (async () => {
    const byFeature: Record<string, Record<string, DeltaQ>> = {};
    if (o.perFeatureDatasets) {
      // Pairs from each feature's own datasets (pool order): (dataset, its first) -> the features read by both.
      const pairs = new Map<string, { ds: string; ref: string; features: FindFeature[] }>();
      for (const f of features) {
        const reads = (f.refs[0] as { hubHit?: { datasets?: string[] } } | undefined)?.hubHit?.datasets;
        const kept = reads ? datasets.filter(d => reads.includes(d)) : datasets;
        if (kept.length < 2) continue;
        for (const ds of kept.slice(1)) {
          const k = `${ds}|${kept[0]}`;
          if (!pairs.has(k)) pairs.set(k, { ds, ref: kept[0], features: [] });
          pairs.get(k)!.features.push(f);
        }
      }
      for (const { ds, ref, features: fs } of pairs.values()) {
        const res = await send(deltaQBody(fs, ds, ref, labels, o, population, refsOf));
        for (const row of res.rows ?? []) (byFeature[row.key] ??= {})[ds] = { ...pick(row), ...(ref !== reference ? { against: ref } : {}) };
      }
      return { reference, datasets: others, byFeature };
    }
    for (const ds of others) {
      const res = await send(deltaQBody(features, ds, reference, labels, o, population, refsOf));
      for (const row of res.rows ?? []) (byFeature[row.key] ??= {})[ds] = pick(row);
    }
    return { reference, datasets: others, byFeature };
  })();
  CACHE.set(key, { runId, revision, p });
  p.catch(() => { if (CACHE.get(key)?.p === p) CACHE.delete(key); });
  if (CACHE.size > MAX_CACHE) CACHE.delete(CACHE.keys().next().value as string);
  return p;
}

/** For tests: forget the cache. */
export function clearFindDeltaQCache(): void { CACHE.clear(); }

export interface FindDeltaQState {
  /** Null until computed, and with fewer than two datasets open. */
  result: FindDeltaQResult | null;
  loading: boolean;
  error: string | null;
  /** Fewer than two datasets open: no Δ / q columns (the tables leave them out). */
  available: boolean;
  /** One feature's Δ and q per non-reference dataset. */
  cellsFor: (key: string) => Record<string, DeltaQ>;
}

/**
 * The Find tables' Δ and q (runId: the run whose features these are; a new run id computes again). `datasets`
 * defaults to the open datasets in panel order. The revision always carries the analysis settings and, for a Find
 * classes run shown in the class view, its catalog and manual-curation revisions (a reload after a changed membership
 * tier or edited assignments computes again); `o.revision` adds the caller's own.
 */
export function useFindDeltaQ(runId: string | null | undefined, features: FindFeature[], o: FindDeltaQOptions & { datasets?: string[]; enabled?: boolean } = {}): FindDeltaQState {
  const open = useBrowserStore(s => s.datasets);
  const ids = useMemo(() => o.datasets ?? open.map(d => d.id), [o.datasets, open]);
  const labels = useMemo(() => Object.fromEntries(open.map(d => [d.id, d.label || d.id])), [open]);
  const settingsKey = useAnalysisSettingsKey();
  const classRevision = useConsensusViewStore(s => (runId && s.jobId === runId ? `${s.curation?.revision ?? 0}:${s.catalogRevision}` : ''));
  // The displayed population (Hide read, every filter, the Spanning view): a change computes again (Codex 321 r1 #9).
  useReadActionsStore(st => st.excludedReadIds);
  const populationKey = useBrowserStore(() => JSON.stringify(deltaQPopulationNow()));
  const opts: FindDeltaQOptions = { ...o, revision: JSON.stringify([settingsKey, classRevision, o.revision ?? null, populationKey]) };
  const enabled = o.enabled !== false && ids.length >= 2 && features.length > 0 && Boolean(runId);
  const key = enabled ? findDeltaQKey(runId!, features, ids, opts) : '';
  const [state, setState] = useState<{ key: string; result: FindDeltaQResult | null; error: string | null }>({ key: '', result: null, error: null });
  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    const p = computeFindDeltaQ(runId!, features, ids, labels, opts);
    p?.then(result => { if (alive) setState({ key, result, error: null }); },
      e => { if (alive) setState({ key, result: null, error: String((e as Error).message ?? e).replace(/^API error \d+: /, '') }); });
    return () => { alive = false; };
  }, [key]);   // eslint-disable-line react-hooks/exhaustive-deps
  const current = state.key === key ? state : { result: null, error: null };
  return {
    result: enabled ? current.result : null, loading: enabled && state.key !== key, error: enabled ? current.error : null, available: ids.length >= 2,
    cellsFor: (k: string) => (enabled && current.result?.byFeature[k]) || {},
  };
}
