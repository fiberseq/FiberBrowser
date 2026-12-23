/**
 * Quantify a window, live: the spec and window from the store, the view and groups as the Plots "current view" reads
 * them (usePlotTargets), the measures from the registry, each source's per-read units loaded once per request key
 * (spec changes that don't change the reads, such as enrichment or the comparison, only recompute), then the engine.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { getClusterLabel } from '../../components/tracks/ReadTrack';
import { usePlotTargets } from '../plots/usePlotTargets';
import type { EnrichmentBaseline } from '../../utils/plotSetYScale';
import { baselineFor, buildGroups, cellReads, computeQuant, mergeWindowResults, type QuantGroupDef, type QuantResult } from './engine';
import { hubProviders, onHubProvidersChanged } from '../hub/hubState';
import { listMeasures, measureSources, onMeasureSourcesChanged, unitParts, type MeasureContext, type MeasureData, type MeasureDef } from './measures';
import { activeLayerMeasureIds, layerMeasureId, panelScopesKey } from './sources';
import { useSplitPanelStore } from '../../stores/splitPanelStore';
import { defaultMetaprofileTogglesKey } from '../../utils/defaultMetaprofile';
import { useAxisAnchor } from './AxisControls';
import { effectiveWindows, familySpanIn, specForWindow, windowInfo, windowsMulti } from './windows';
import type { NamedWindow } from './spec';
import { onProfileReadPool, profileReadPoolVersion } from '../../utils/profileReadPool';
import { effectiveBounds, isMetaChrom, type QuantSpec, type QuantWindow } from './spec';
import { useSelectionGroups, type SelectionGroupsState } from './selectionSource';
import { defaultSelectionMeasures, isSelectionMeasure } from './selection';
import { hitsBoundsBp, loadOverHits, measuredHits, selectionHits, type SelectionHits } from './hits';
import type { FeatureRef } from '../../stores/featureStore';
import { FAMILY_SOURCES, hiddenReadsKey, quantReadFilters, readFiltersKey, UNFILTERED_SOURCE_WORDS, type QuantReadFilters } from './readBasis';
import { useReadActionsStore } from '../../stores/readActionsStore';

export interface WindowQuantState {
  ctx: MeasureContext | null;
  /** The registry's measures, grouped by source. */
  catalog: Array<{ source: string; label: string; measures: MeasureDef[] }>;
  /** The measures quantified (picked, or the active layers), available ones only. */
  measures: MeasureDef[];
  groups: QuantGroupDef[];
  bounds: ReturnType<typeof effectiveBounds> | null;
  result: QuantResult | null;
  sampled: Record<string, { used: number }>;
  /** The read filters the reads were loaded with (the read track's), and the reads they leave per dataset (layer and
   *  size-band sources), for the card's read-basis line. */
  readFilters: QuantReadFilters;
  basisSampled: Record<string, { used: number }>;
  /** Picked sources whose reads come from their own run (families, regularity): the read filters don't reach them. */
  unfilteredSources: string[];
  loading: boolean;
  error: string | null;
  /** Why nothing can be computed (no groups, no measure). */
  blocker: string | null;
  requestKey: string;
  /** Live-lifted datasets in scope, left out (usePlotTargets): the card says so. */
  liftedLeftOut: string[];
  readSource: 'panel' | 'fetch' | null;
  binBp: number | null;
  /** The spec as computed (clusters fall back to datasets where nothing is clustered). */
  spec: QuantSpec;
  /** The axis anchor (relative windows and labels), when one resolves here. */
  anchor: import('./axisFrame').ResolvedAnchor | null;
  frame: import('./axisFrame').AxisFrame;
  /** The windows computed (several: one result entry per window × measure); empty: the single bounds. */
  windows: import('./engine').WindowInfo[];
  /** Quantify by selection: the plan (classes grouped on), its groups and why not (null otherwise). */
  selection: SelectionGroupsState | null;
  /** Bounds 'hits': the selected hits quantified (read from the selection now), whether they are all in view, and the
   *  fetch progress (hits loaded of total) while they load. */
  hits: (SelectionHits & { inView: boolean | null }) | null;
  hitProgress: { done: number; total: number } | null;
  /** The reads behind a cell (per dataset): members for a share, the reads covering the bounds otherwise. */
  readsFor: (measure: string, group: string) => Record<string, string[]>;
}

const LOADS = new Map<string, { data: Record<string, MeasureData>; byWindow?: Record<string, Record<string, MeasureData>>; inView?: boolean }>();
const NO_WINDOWS: NamedWindow[] = [];
const NO_EXTRAS: Record<string, unknown> = {};
const NO_REFS: FeatureRef[] = [];

export function useWindowQuant(o0: { enabled: boolean; spec: QuantSpec; window: QuantWindow | null; extras?: Record<string, unknown>;
  /** The layers the plots above show (the cluster Profiles tab's channels); absent: the default metaprofile's. */
  activeLayers?: string[] }): WindowQuantState {
  const targets = usePlotTargets();
  // Clusters asked for where nothing is clustered: compare the datasets instead (the header says "per dataset").
  const clusterless = !targets.clusters && (o0.spec.comparison === 'clusters' || o0.spec.comparison === 'clusters-datasets');
  const effSpec = useMemo(() => (clusterless ? { ...o0.spec, comparison: 'datasets' as const } : o0.spec), [o0.spec, clusterless]);
  const o = { ...o0, spec: effSpec };
  const { enabled, spec, window } = o;
  const assignments = useBrowserStore(s => s.clusterAssignments);
  const yBaseline = useBrowserStore(s => (s as unknown as { clusterViewSettings?: { yScale?: { baseline?: EnrichmentBaseline } } }).clusterViewSettings?.yScale?.baseline ?? 'region');
  const hubTick = useBrowserStore(s => s.featureHub);
  // The read track's filters: Quantify loads the reads the panel shows (a change reloads them).
  const filtersKey = useBrowserStore(s => readFiltersKey(quantReadFilters(s)));
  // And the other inputs of the reads: signal filters, hidden reads, the analysis settings (refresh generation).
  const signalKey = useBrowserStore(s => JSON.stringify(s.signalFilters ?? null));
  const refreshGeneration = useBrowserStore(s => s.refreshGeneration);
  const excluded = useReadActionsStore(s => s.excludedReadIds);
  // The panels' saved read filters and strands: a fresh sample takes each panel's membership (Codex r8 H4).
  const filteredIds = useBrowserStore(s => s.filteredReadIds);
  const splitReads = useSplitPanelStore(s => s.reads);
  const panelStrands = useBrowserStore(s => JSON.stringify(((s.panels ?? []) as Array<{ stateKey?: string; datasetId?: string; strand?: string | null }>)
    .map(p => [p.stateKey ?? p.datasetId, p.strand ?? null])));
  const readFilters = useMemo(() => quantReadFilters(useBrowserStore.getState()), [filtersKey]);   // eslint-disable-line react-hooks/exhaustive-deps
  // The panels' profile pools (the curves' reads): a new pool for this view reloads the layers.
  const [poolTick, setPoolTick] = useState(profileReadPoolVersion());
  useEffect(() => onProfileReadPool(() => setPoolTick(profileReadPoolVersion())), []);
  useBrowserStore(s => s.activeReadIds);   // the panels' drawn reads are in the family signature (Codex r4 H6)
  // "Active layers" follows the layer switches live (the default metaprofile's toggles), or the plots' own channels.
  const togglesKey = useBrowserStore(s => defaultMetaprofileTogglesKey(s));
  const activeKey = o.activeLayers ? o.activeLayers.join(',') : `default:${togglesKey}`;
  // The hub's sets come from stores of their own (a Find classes run, NFR runs): re-list when any provider changes.
  const [providerTick, setProviderTick] = useState(0);
  useEffect(() => {
    const bump = () => setProviderTick(t => t + 1);
    let subs: Array<() => void> = [];
    const attach = () => { subs.forEach(u => u()); subs = hubProviders().map(p => p.subscribe?.(bump) ?? (() => {})); };
    attach();
    const off = onHubProvidersChanged(() => { attach(); bump(); });
    const offSources = onMeasureSourcesChanged(bump);
    return () => { subs.forEach(u => u()); off(); offSources(); };
  }, []);
  const extras = o.extras ?? NO_EXTRAS;
  const bySelection = spec.comparison === 'selection';
  const sel = useSelectionGroups(enabled && bySelection, spec.selectionGroupBy, targets.allReads.panels);
  // The selection's groups' synthetic assignments (sel:<dataset>) next to the clusters'.
  const allAssignments = useMemo(() => (bySelection ? { ...(assignments as Record<string, Record<string, number>>), ...sel.assignments } : assignments as Record<string, Record<string, number>>),
    [bySelection, assignments, sel.assignments]);

  const view = targets.allReads;
  // Bounds 'hits': the one selection's features with a span, read at compute time (hits.ts).
  const refs = useBrowserStore(s => (spec.bounds === 'hits' ? (s as unknown as { selectedFeatures?: FeatureRef[] }).selectedFeatures ?? NO_REFS : NO_REFS));
  const hitSel = useMemo(() => (spec.bounds === 'hits' ? selectionHits(refs, spec.hitCap) : null), [spec.bounds, refs, spec.hitCap]);
  const [hitProgress, setHitProgress] = useState<{ done: number; total: number } | null>(null);
  const { anchor, frame } = useAxisAnchor(view.end > view.start ? view : null);
  const bounds = useMemo(() => (view.end > view.start ? effectiveBounds(spec, window, view, anchor) : null), [spec.bounds, window, view.chrom, view.start, view.end, anchor]);   // eslint-disable-line react-hooks/exhaustive-deps

  const ctx = useMemo<MeasureContext | null>(() => (bounds ? {
    state: useBrowserStore.getState(), view: { chrom: view.chrom, start: view.start, end: view.end, genome: view.genome }, bounds: { from: bounds.from, to: bounds.to },
    allReads: targets.allReads, clusters: targets.clusters, extras, ...(hitSel ? { hits: hitSel.hits } : {}),
  } : null), [bounds, targets.allReads, targets.clusters, extras, hubTick, providerTick, assignments, activeKey, hitSel, filteredIds, panelStrands, splitReads]);   // eslint-disable-line react-hooks/exhaustive-deps

  const catalog = useMemo(() => (ctx ? listMeasures(ctx).map(({ source, measures }) => ({ source: source.id, label: source.label, measures })) : []), [ctx]);
  const measures = useMemo(() => {
    if (!ctx) return [];
    const selDefault = bySelection && sel.plan ? defaultSelectionMeasures(sel.plan) : [];
    const ids = spec.measures.length ? spec.measures
      : selDefault.length ? selDefault
      : o.activeLayers ? o.activeLayers.map(k => layerMeasureId(k === 'footprint' ? 'nuc' : k === 'mod' ? 'm6a' : k))
        .filter(id => catalog.some(c => c.measures.some(m => m.id === id))) : activeLayerMeasureIds(ctx);
    const all = new Map(catalog.flatMap(c => c.measures).map(m => [m.id, m]));
    // A family outside the active window still counts: it has a window of its own (or one that covers it).
    return ids.map(id => all.get(id)).filter((m): m is MeasureDef => !!m && (m.available === true || (spec.bounds === 'window' && !!m.available.outsideBounds)));
  }, [ctx, catalog, spec.measures, activeKey, bySelection, sel.plan]);   // eslint-disable-line react-hooks/exhaustive-deps

  // Several windows ("one for each feature"): named windows and families' own windows (windows.ts); none: the bounds.
  const named = useBrowserStore(s => s.windowQuant?.windows ?? NO_WINDOWS);
  const wins = useMemo(() => (ctx ? effectiveWindows({ named, measureIds: measures.map(m => m.id), spec, familySpan: familySpanIn(ctx.state, ctx.view) }) : []),
    [ctx, named, measures, spec]);
  // One plain window (every measure, mean) reads as before: the single bounds. Several windows, a family's own window,
  // a statistic other than the mean or assigned measures: one result entry per window × measure.
  const multi = windowsMulti(wins, named);
  const winBounds = useMemo(() => (multi ? wins.map(w => ({ w, b: effectiveBounds({ bounds: 'window' }, w.span, view, anchor) })).filter(x => !x.b.windowMissing) : []),
    [multi, wins, view.chrom, view.start, view.end, anchor]);   // eslint-disable-line react-hooks/exhaustive-deps

  const groups = useMemo(() => buildGroups(spec.comparison, {
    panels: targets.allReads.panels, clusterPanels: targets.clusters?.panels ?? [], visible: targets.clusters?.visible ?? [],
    clusterLabel: c => getClusterLabel(c, true), selection: sel.groups,
  }), [spec.comparison, targets.allReads, targets.clusters, sel.groups]);

  const blocker = !bounds ? 'No view to quantify.'
    : bySelection && sel.blocker ? sel.blocker
      : bySelection && sel.loading ? 'Reading each read\'s state at the selected classes…'
        // On a meta-locus a layer's units are read-site observations, which the classes' per-read states don't key.
        : bySelection && isMetaChrom(view.chrom) && measures.some(m => !isSelectionMeasure(m.id))
          ? 'Quantify by selection on a meta-locus: only the selected classes\' shares can be grouped by selection (layer measures count read-site observations). Pick a selected class\'s share, or compare datasets or pools.'
    : spec.comparison === 'pools' && !isMetaChrom(view.chrom) ? 'Meta-locus pools: open a meta-locus (a BED file pooled into one locus) first.'
      : spec.bounds === 'sites' && !isMetaChrom(view.chrom) ? 'Sites: open a meta-locus (a BED file pooled into one locus); each read–site pair is then one observation.'
        : spec.bounds === 'hits' && isMetaChrom(view.chrom) ? 'Selected hits are genome loci: on a meta-locus each read–site pair is already one unit, so quantify the meta-locus sites.'
        : hitSel && !hitSel.hits.length ? 'Selected hits: select features with a span (right-click a class track, or pick hits in the Feature hub) to quantify over them.'
        : !groups.length ? (spec.comparison === 'datasets' || spec.comparison === 'pools' ? 'No dataset panel shows this view.' : 'No clusters here: cluster the reads, or compare datasets.')
          : !measures.length ? 'Pick a measure (none of the picked ones is available here).' : null;

  // Curve-unit layers keep every bin of the view only when the flank or dataset baseline needs them.
  const viewBins = spec.bounds !== 'hits' && spec.value === 'enrichment' && ['flank', 'dataset'].includes(baselineFor({ kind: 'fraction', windowed: true }, spec, yBaseline));
  const usedSources = new Set(catalog.filter(c => c.measures.some(x => measures.includes(x))).map(c => c.source));
  const sigs = ctx ? measureSources().filter(s => usedSources.has(s.id)).map(s => s.signature?.(ctx) ?? '').join('|') : '';
  const loadKey = JSON.stringify({ v: [view.genome, view.chrom, view.start, view.end], b: bounds ? [bounds.from, bounds.to] : null, m: measures.map(m => m.id),
    w: winBounds.map(x => [x.w.id, x.b.from, x.b.to, x.w.measures]),
    p: view.panels.map(p => `${p.key}:${p.datasetId}`), cap: spec.readCap, seed: spec.seed, ff: spec.flankFraction, band: measures.some(m => m.id === 'size:band') ? [spec.sizeFrom, spec.sizeTo] : null, lu: spec.layerUnits, rs: spec.readSource, fr: spec.familyReads, vb: viewBins, pool: poolTick, sigs, rf: filtersKey, sf: signalKey, rg: refreshGeneration,
    hr: excluded ? hiddenReadsKey(view.panels.map(p => p.key)) : '', ps: panelScopesKey(filteredIds, panelStrands, view.panels.map(p => p.key), splitReads),
    // Quantify by selection: the groups' identity (the states' refs, membership revision and read settings).
    ...(bySelection ? { sel: sel.signature } : {}),
    ...(hitSel ? { h: hitSel.hits.map(x => [x.chrom, x.from, x.to]), hu: spec.hitUnion } : {}) });
  const [loaded, setLoaded] = useState<{ key: string; data: Record<string, MeasureData> | null; byWindow?: Record<string, Record<string, MeasureData>>; inView?: boolean; error: string | null }>({ key: '', data: null, error: null });

  useEffect(() => {
    if (!enabled || blocker || !ctx) return;
    const hit = LOADS.get(loadKey);
    if (hit) { setLoaded({ key: loadKey, data: hit.data, byWindow: hit.byWindow, inView: hit.inView, error: null }); return; }
    const ac = new AbortController();
    const t = setTimeout(async () => {
      try {
        const srcOf = new Map(catalog.flatMap(c => c.measures.map(x => [x.id, c.source] as const)));
        const allDefs = new Map(catalog.flatMap(c => c.measures).map(m => [m.id, m]));
        const loadFor = async (defs: MeasureDef[], b: { from: number; to: number }, patch?: { view?: { chrom: string; start: number; end: number }; readSource?: 'fetch' }) => {
          const bySource = new Map<string, MeasureDef[]>();
          for (const m of defs) {
            const src = srcOf.get(m.id);
            if (src) bySource.set(src, [...(bySource.get(src) ?? []), m]);
          }
          const got = await Promise.all([...bySource].map(([id, ms]) => measureSources().find(x => x.id === id)!.load(ms, {
            ...ctx, bounds: b, ...(patch?.view ? { view: { ...ctx.view, ...patch.view } } : {}), readCap: spec.readCap, seed: spec.seed, flankFraction: spec.flankFraction, sizeBand: [spec.sizeFrom, spec.sizeTo], layerUnits: spec.layerUnits, readSource: patch?.readSource ?? spec.readSource, familyReads: spec.familyReads, readFilters, viewBins, signal: ac.signal })));
          return Object.assign({}, ...got) as Record<string, MeasureData>;
        };
        if (hitSel) {
          // Selected hits: every source once per hit (the hit as its bounds), merged into read-hit units (hits.ts).
          const { data, inView } = await loadOverHits({ hits: hitSel.hits, view: ctx.view, defs: measures.filter(m => m.available === true), union: spec.hitUnion,
            load: (defs, p) => loadFor(defs, p.bounds, p), signal: ac.signal, onProgress: (done, total) => { if (!ac.signal.aborted) setHitProgress(total > 1 ? { done, total } : null); } });
          if (ac.signal.aborted) return;
          setHitProgress(null);
          LOADS.set(loadKey, { data, inView });
          if (LOADS.size > 12) LOADS.delete(LOADS.keys().next().value as string);
          setLoaded({ key: loadKey, data, inView, error: null });
          return;
        }
        let byWindow: Record<string, Record<string, MeasureData>> | undefined;
        let parts: Array<Record<string, MeasureData>> = [];
        if (winBounds.length) {
          byWindow = {};
          for (const { w, b } of winBounds) {
            const defs = w.measures.map(id => measures.find(m => m.id === id) ?? allDefs.get(id)).filter((m): m is MeasureDef => !!m);
            byWindow[w.id] = await loadFor(defs, b);
            if (ac.signal.aborted) return;
          }
          parts = Object.values(byWindow);
        } else parts = [await loadFor(measures.filter(m => m.available === true), bounds!)];
        if (ac.signal.aborted) return;
        const data = Object.assign({}, ...parts) as Record<string, MeasureData>;
        LOADS.set(loadKey, { data, byWindow });
        if (LOADS.size > 12) LOADS.delete(LOADS.keys().next().value as string);
        setLoaded({ key: loadKey, data, byWindow, error: null });
      } catch (e) {
        if (!ac.signal.aborted) { setHitProgress(null); setLoaded({ key: loadKey, data: null, error: e instanceof Error ? e.message : String(e) }); }
      }
    }, 120);
    return () => { clearTimeout(t); ac.abort(); };
  }, [enabled, loadKey, blocker]);   // eslint-disable-line react-hooks/exhaustive-deps

  const weights = useRef(new Map<string, Uint8Array>());
  const data = loaded.key === loadKey ? loaded.data : null;
  const byWindow = loaded.key === loadKey ? loaded.byWindow : undefined;
  const result = useMemo(() => {
    if (!data || !bounds || blocker) return null;
    if (weights.current.size > 200_000) weights.current = new Map();
    const run = (sp: QuantSpec, defs: MeasureDef[], d: Record<string, MeasureData>, b: { from: number; to: number }) => computeQuant({ spec: sp, measures: defs.map(def => ({ def, data: d[def.id] ?? {} })),
      groups, assignments: allAssignments, boundsBp: b.to - b.from, seed: spec.bootSeed ?? spec.seed, yScaleBaseline: yBaseline, weights: weights.current });
    if (byWindow && winBounds.length) {
      return mergeWindowResults(winBounds.map(({ w, b }) => {
        const defs = w.measures.map(id => measures.find(m => m.id === id) ?? catalog.flatMap(c => c.measures).find(m => m.id === id)).filter((m): m is MeasureDef => !!m);
        return { window: windowInfo(w, b), result: run(specForWindow(spec, w), defs, byWindow[w.id] ?? {}, b) };
      }), spec.adjust);
    }
    if (hitSel) {
      // Read-hit units over every hit; the area statistic uses the hits' mean length.
      return computeQuant({ spec, measures: measures.filter(m => m.available === true).map(def => ({ def, data: data[def.id] ?? {} })), groups,
        assignments: allAssignments, boundsBp: hitsBoundsBp(measuredHits(hitSel.hits, spec.hitUnion)), seed: spec.bootSeed ?? spec.seed, yScaleBaseline: yBaseline,
        weights: weights.current, hits: hitSel.hits.map(h => ({ id: h.id, label: h.label, chrom: h.chrom, from: h.from, to: h.to })) });
    }
    return run(spec, measures.filter(m => m.available === true), data, bounds);
  }, [data, byWindow, winBounds, spec, measures, groups, allAssignments, bounds, blocker, yBaseline, catalog, hitSel]);

  const readSource = useMemo(() => { const v = Object.values(data ?? {}); return v.some(d => d.readSource === 'panel') ? 'panel' as const : v.some(d => d.readSource === 'fetch') ? 'fetch' as const : null; }, [data]);
  const binBp = useMemo(() => Object.values(data ?? {}).find(d => d.binned)?.binned?.binBp ?? null, [data]);
  const sampled = useMemo(() => {
    const out: Record<string, { used: number }> = {};
    for (const d of Object.values(data ?? {})) for (const [ds, s] of Object.entries(d.sampled ?? {})) out[ds] = { used: Math.max(out[ds]?.used ?? 0, s.used) };
    return out;
  }, [data]);

  // Family shares over the current reads follow the read track's filters (owner decision 6): not "their own run".
  const ownRun = (id: string) => id in UNFILTERED_SOURCE_WORDS && !(spec.familyReads !== 'run' && FAMILY_SOURCES.has(id));
  const unfilteredSources = [...usedSources].filter(ownRun).sort();
  const basisSampled = useMemo(() => {
    const srcOf = new Map(catalog.flatMap(c => c.measures.map(x => [x.id, c.source] as const)));
    const out: Record<string, { used: number }> = {};
    for (const [id, d] of Object.entries(data ?? {})) {
      if (ownRun(srcOf.get(id) ?? '')) continue;
      for (const [ds, s] of Object.entries(d.sampled ?? {})) out[ds] = { used: Math.max(out[ds]?.used ?? 0, s.used) };
    }
    return out;
  }, [data, catalog, spec.familyReads]);   // eslint-disable-line react-hooks/exhaustive-deps

  const readsFor = (measure: string, group: string): Record<string, string[]> => {
    const g = groups.find(x => x.id === group);
    // A multi-window entry is `<window>::<measure>`: that window's data.
    const sep = measure.indexOf('::');
    const wid = sep >= 0 ? measure.slice(0, sep) : null, mid = sep >= 0 ? measure.slice(sep + 2) : measure;
    const m = measures.find(x => x.id === mid) ?? catalog.flatMap(c => c.measures).find(x => x.id === mid);
    const d = wid && byWindow ? byWindow[wid]?.[mid] : data?.[mid];
    return g && m ? cellReads(d, m.kind, g, allAssignments) : {};
  };

  const hits = hitSel ? { ...hitSel, inView: loaded.key === loadKey ? loaded.inView ?? null : null } : null;
  return { selection: bySelection ? sel : null, hits, hitProgress: enabled && loaded.key !== loadKey ? hitProgress : null, readsFor, windows: winBounds.map(({ w, b }) => windowInfo(w, b)), anchor, frame, spec, readSource, binBp, ctx, catalog, measures, groups, bounds, result, sampled, readFilters, basisSampled, unfilteredSources, loading: enabled && !blocker && loaded.key !== loadKey, error: loaded.key === loadKey ? loaded.error : null,
    blocker, requestKey: loadKey, liftedLeftOut: targets.liftedLeftOut };
}
