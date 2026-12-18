/**
 * Runs the cluster refill (clusterRefill.ts) for the main view's panels whenever clusters are hidden.
 * Mounted once (Browser). One /api/assign_to_clusters pass per dataset and (fit, view, read filters, settings).
 */
import { useEffect, useRef } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { assignToClusters } from '../../api/clustering';
import { readPolicyKeyOf } from '../../utils/readPolicyKey';
import { branchScopesPanel } from '../../utils/readScopes';
import { isMetaChrom } from '../metaLocus/metaChrom';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { DEFAULT_LABEL_SPACE, dominantLabelSpace } from '../../stores/sharedClusterOrder';
import { panelDisplayScope, scopeDigestOf, type DisplayScopeState, type HiddenReads, type PanelScope } from '../../utils/panelDisplayScope';
import { fitIdentity, hidesClusters, mergeRefill, refillBase, refillIsCurrent } from './clusterRefill';
import type { PeakMode } from '../../types';
import { shownQualityKey, useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';

/** The server's layer-quality settings for a pass (final 3.1.4 audit #11): their revision is part of the pass's
 * identity, and no pass starts until the server has confirmed the shown rules (as resolveFetchPolicy). */
export interface QualityGate { revision: number; ready: boolean }
type Confirmed = ReturnType<typeof useConfirmedQualityFilters.getState>;
export function qualityGate(s: BrowserState, c: Pick<Confirmed, 'key' | 'revision' | 'pending' | 'failed'> = useConfirmedQualityFilters.getState()): QualityGate {
  // A render page never syncs the settings (Browser: useQualityFilterSync off): nothing to wait for.
  if (typeof window !== 'undefined' && (window as unknown as { __FIBERBROWSER_RENDER_MODE?: unknown }).__FIBERBROWSER_RENDER_MODE) {
    return { revision: c.revision, ready: true };
  }
  const shown = shownQualityKey(s);
  const ready = c.pending === 0 && c.failed === null && (c.key === null ? shown === '[]' : c.key === shown);
  return { revision: c.revision, ready };
}

export interface RefillJob {
  datasetId: string;
  keys: string[];
  requestKey: string;
  /** The model's fit (label space) the pass assigns with. */
  modelSpace: string | null;
  /** The panel's displayed reads apart from focus (read filter, split, notebook filter, hidden reads). */
  scope: PanelScope;
}

/** The model's fit: the one recorded with it, else the space most clustered panels are in (as dynamic reassignment). */
export function refillModelSpace(s: BrowserState): string | null {
  const keys = s.panels.filter(p => p.contentType === 'dataset' && p.datasetId).map(p => p.stateKey ?? p.datasetId!);
  return s.clusterModelLabelSpace ?? dominantLabelSpace(s, keys) ?? null;
}

const NO_HIDDEN: HiddenReads = {};

/** The panel's refill scope: its displayed reads without focus (utils/panelDisplayScope, as every analysis). */
export function refillScope(s: BrowserState, key: string, hidden: HiddenReads = NO_HIDDEN): PanelScope {
  return panelDisplayScope(s as unknown as DisplayScopeState, hidden, key, { withFocus: false });
}

/** The refill pass's identity for a panel (state key), or null when the panel gets none (no hidden cluster, no
 * stored fit for this view, refill off, or a panel that keeps its fit as it is). Pure. */
export function refillRequestKey(s: BrowserState, key: string, hidden: HiddenReads = NO_HIDDEN,
  gate: QualityGate = qualityGate(s)): string | null {
  if (!s.clusterRefill || isMetaChrom(s.chrom)) return null;
  if (!hidesClusters(s.clusterFocus[key])) return null;
  // Eligibility follows the fit's own assignments (a pass that found no reads leaves the live map empty; audit #2).
  if (!Object.keys(refillBase(s.clusterRefillInfo?.[key], s.clusterAssignments[key]) ?? {}).length) return null;
  // A fit matched to an earlier fit's numbers: its model is not the other panels' (audit #1); only its own panels.
  if (s.clusterModelFitKeys && !s.clusterModelFitKeys.includes(key)) return null;
  // A fit that no longer describes the clusters (a merge, a split by features or SV alleles clears the model's
  // signature) would bring the clusters it numbered back: no pass.
  if (!s.clusterModelSignature) return null;
  const panel = s.panels.find(p => p.contentType === 'dataset' && p.datasetId && (p.stateKey ?? p.datasetId) === key);
  if (!panel?.datasetId) return null;
  // Panels with their own view, reference, strand, haplotype or read subset keep their fit as it is (as dynamic
  // reassignment does); so does a subcluster branch (its fit covers its whole scope).
  if (panel.viewportOverride || panel.genome || panel.strand || panel.readSubset || panel.liftHap) return null;
  const branch = s.activeClusterTreeNodeId ? s.clusterTreeNodes[s.activeClusterTreeNodeId] : null;
  if (branchScopesPanel(branch, key)) return null;
  const patterns = s.clusterPatterns ?? {};
  const centroids = s.clusterCentroids ?? {};
  const useCentroids = Object.keys(patterns).length === 0 && Object.keys(centroids).length > 0;
  if (!useCentroids && Object.keys(patterns).length === 0) return null;
  const peaks = (s.clusterPeakRegions ?? []) as Array<{ start: number; end: number; chrom?: string; genome?: string }>;
  // The fit's peaks on another reference or chromosome, or out of view: the fit says nothing about these reads.
  if (!peaks.length || peaks.some(p => p.genome)) return null;
  if (!peaks.some(p => (!p.chrom || p.chrom === s.chrom) && p.start < s.end && p.end > s.start)) return null;
  // Only a panel the model's fit numbered (its labels name the model's clusters; stores/sharedClusterOrder).
  const modelSpace = refillModelSpace(s);
  if ((s.clusterLabelSpace?.[key] ?? DEFAULT_LABEL_SPACE) !== (modelSpace ?? DEFAULT_LABEL_SPACE)) return null;
  const fit = `${useCentroids ? 'c' : 'p'}${fitIdentity(useCentroids ? centroids : patterns)}@${modelSpace ?? ''}`;
  return [panel.datasetId, key, s.chrom, s.start, s.end, fit, scopeDigestOf(refillScope(s, key, hidden)), readPolicyKeyOf(s), +!!s.spanningOnly,
    s.clusterRefillMaxDistance, s.dynamicOverlapMode, s.subnucleosomalThreshold, s.accessibilityThreshold,
    s.analysisSampleSeed ?? '',
    // The feature rules the pass reads features with (an edited rule is a new pass, as the headless figure's; #12)
    // and the server's quality-settings revision it ran under (#11).
    JSON.stringify(s.clusterFeatureRules ?? []), `q${gate.revision}`].join('|');
}

/** Why a panel with hidden clusters is not refilled, when the user should know (shown under the refill toggle). */
export function refillSkipReason(s: BrowserState, key: string): string | null {
  if (!s.clusterRefill || !hidesClusters(s.clusterFocus[key])) return null;
  if (s.clusterModelFitKeys && !s.clusterModelFitKeys.includes(key) && s.clusterModelSignature
    && Object.keys(refillBase(s.clusterRefillInfo?.[key], s.clusterAssignments[key]) ?? {}).length) {
    return 'not filled: its clusters were fitted by another fit (refit this panel to fill it)';
  }
  return null;
}

/** Give each panel the fit's assignments back (in the fit's label space) where a refill pass still holds them. */
export function restoreRefilledPanels(keys: string[]): void {
  const now = useBrowserStore.getState();
  const info = { ...now.clusterRefillInfo };
  for (const key of keys) {
    const i = info[key];
    if (i?.base && i.written === now.clusterAssignments[key]) {
      useBrowserStore.getState().setClusterAssignments(key, i.base,
        { mirror: false, ...(i.labelSpace ? { labelSpace: i.labelSpace } : {}) });
    }
    delete info[key];
  }
  useBrowserStore.setState({ clusterRefillInfo: info });
}

/** The passes to run now: one per dataset and identity, for its panels whose last pass was another. Pure. */
export function refillJobs(s: BrowserState, hidden: HiddenReads = NO_HIDDEN, gate: QualityGate = qualityGate(s)): RefillJob[] {
  // A settings write not yet confirmed: the server would answer under the old rules.
  if (!gate.ready) return [];
  const jobs = new Map<string, RefillJob>();
  for (const panel of s.panels) {
    const key = panel.stateKey ?? panel.datasetId;
    if (!key || panel.contentType !== 'dataset') continue;
    const requestKey = refillRequestKey(s, key, hidden, gate);
    if (!requestKey || refillIsCurrent(s.clusterRefillInfo[key], requestKey, s.clusterAssignments[key]) || jobs.has(requestKey)) continue;
    jobs.set(requestKey, { datasetId: panel.datasetId!, keys: [key], requestKey, modelSpace: refillModelSpace(s),
      scope: refillScope(s, key, hidden) });
  }
  return [...jobs.values()];
}

/** Panels whose last pass no longer applies (no cluster hidden now, or the panel left the pass's terms): their fit's
 * labels come back, unless something rewrote the assignments since. Pure. */
export function staleRefills(s: BrowserState, hidden: HiddenReads = NO_HIDDEN, gate: QualityGate = qualityGate(s)): string[] {
  return Object.keys(s.clusterRefillInfo ?? {}).filter(key => refillRequestKey(s, key, hidden, gate) == null);
}

/** Apply a refill pass's answer to the panels still at its identity (view, fit, scope, settings). */
export function applyRefillResult(job: RefillJob, res: { results?: Record<string, { assignments?: Record<string, number>; working_count?: number }> }): void {
  // An empty working set (every read filtered out) is a result too: no reads, no counts.
  const result = res.results?.[job.keys[0]] ?? { assignments: {}, working_count: 0 };
  const now = useBrowserStore.getState();
  // Applied only to the panels still at the view, fit, scope and settings it was computed for.
  const keys = job.keys.filter(k => refillRequestKey(now, k, useReadActionsStore.getState().excludedReadIds as HiddenReads) === job.requestKey);
  if (!keys.length) return;
  const info = { ...now.clusterRefillInfo };
  for (const k of keys) {
    const base = refillBase(now.clusterRefillInfo[k], now.clusterAssignments[k]);
    // The fit's label space, restored with `base` (an empty pass leaves no labels to keep it; audit #2): the earlier
    // pass's only while `base` is that pass's; else (a history restore, a new fit) the panel's own (final r2).
    const prior = now.clusterRefillInfo[k];
    const labelSpace = (prior?.written && prior.written === now.clusterAssignments[k] ? prior.labelSpace : undefined)
      ?? now.clusterLabelSpace?.[k];
    const { final, added, counts, total } = mergeRefill(base, result.assignments ?? {});
    // The working set's labels join the panel's live assignments, in the model's fit (live state only: the
    // saved fit, its tree node and a saved session keep the fit's own labels; `base` restores them).
    useBrowserStore.getState().setClusterAssignments(k, final,
      { mirror: false, ...(job.modelSpace ? { labelSpace: job.modelSpace } : {}) });
    info[k] = { requestKey: job.requestKey, total: result.working_count ?? total,
      counts, added: Object.keys(added).length, base, written: useBrowserStore.getState().clusterAssignments[k],
      ...(labelSpace ? { labelSpace } : {}) };
  }
  useBrowserStore.setState({ clusterRefillInfo: info });
}

/** After a fit lands, how long the view rests before the refill warm-up runs (ms; 0: no warm-up). The warm-up
 * sends the pass the first hide would send, unpublished (it changes no labels): the server keeps that pass's working
 * set, so the first hide's pass is a warm one. Once per fit (its model signature), at the view the fit landed in. */
export const REFILL_WARMUP_MS = 1500;

/** The passes the first hide of a cluster would run, for the panels that hide none now. Pure. */
export function warmRefillJobs(s: BrowserState, hidden: HiddenReads = NO_HIDDEN, gate: QualityGate = qualityGate(s)): RefillJob[] {
  if (!s.clusterRefill || !REFILL_WARMUP_MS) return [];
  const focus: Record<string, Set<number>> = { ...(s.clusterFocus as Record<string, Set<number>>) };
  const keys: string[] = [];
  for (const panel of s.panels) {
    const key = panel.stateKey ?? panel.datasetId;
    if (!key || panel.contentType !== 'dataset' || hidesClusters(focus[key])) continue;
    const label = Object.values(s.clusterAssignments[key] ?? {}).find(v => v >= 0);
    if (label == null) continue;
    focus[key] = new Set([label]);
    keys.push(key);
  }
  if (!keys.length) return [];
  // (the pass does not depend on which clusters are hidden: the request key holds no focus)
  return refillJobs({ ...s, clusterFocus: focus } as BrowserState, hidden, gate).filter(j => j.keys.every(k => keys.includes(k)));
}

/** Marks (``on``) or clears the panels of a refill pass in ``clusterRefillRunning``. */
export function markRefillRunning(keys: string[], on: boolean): void {
  const current = useBrowserStore.getState().clusterRefillRunning ?? {};
  if (on ? keys.every(k => k in current) : !keys.some(k => k in current)) return;
  const next = { ...current };
  for (const k of keys) {
    if (on) next[k] = {};
    else delete next[k];
  }
  useBrowserStore.setState({ clusterRefillRunning: next });
}

/** The /api/assign_to_clusters request of a refill pass (``publish: false``: a warm-up). */
export function sendRefillPass(s: BrowserState, job: RefillJob, signal: AbortSignal, publish = true) {
  const key = job.keys[0];
  const patterns = s.clusterPatterns ?? {};
  const useCentroids = Object.keys(patterns).length === 0;
  return assignToClusters(
    s.chrom, s.start, s.end,
    (s.clusterPeakRegions ?? []).map(p => ({ start: p.start, end: p.end, mode: (p.mode || 'accessibility') as PeakMode })),
    patterns, [job.datasetId], s.spanningOnly, s.subnucleosomalThreshold, s.accessibilityThreshold,
    {
      sampleSeed: s.analysisSampleSeed, clusterFeatureRules: s.clusterFeatureRules, signal,
      // One window: this panel's view and displayed reads apart from focus; labels in the model's fit.
      viewports: [{ dataset_id: job.datasetId, result_key: key, chrom: s.chrom, start: s.start, end: s.end,
        ...(job.scope.read_ids ? { read_ids: job.scope.read_ids } : {}),
        ...(job.scope.exclude_read_ids ? { exclude_read_ids: job.scope.exclude_read_ids } : {}) }],
      labelSpace: job.modelSpace,
      overlapMode: s.dynamicOverlapMode, metricCohort: s.clusterMetricCohort,
      maxDistance: s.clusterRefillMaxDistance,
      ...(publish ? {} : { publish: false }),
      ...(useCentroids ? { centroids: s.clusterCentroids, peakWidths: s.clusterPeakWidths } : {}),
    },
  );
}

export function useClusterRefill(): void {
  // Recomputed only when something a job depends on changes (never on reads or pans of other state).
  const hidden = useReadActionsStore(s => s.excludedReadIds) as HiddenReads;
  // The confirmed quality settings (another store): a confirmation re-renders, so the job keys follow it.
  const confirmed = useConfirmedQualityFilters(useShallow(c => ({ key: c.key, revision: c.revision, pending: c.pending, failed: c.failed })));
  const jobs = useBrowserStore(useShallow(s => refillJobs(s, hidden, qualityGate(s, confirmed)).map(j => `${j.requestKey}#${j.keys.join(',')}`)));
  const stale = useBrowserStore(useShallow(s => staleRefills(s, hidden, qualityGate(s, confirmed))));
  // One request per pass: a pass still wanted keeps running while other panels' passes start or finish.
  const running = useRef(new Map<string, AbortController>());
  const runningKeys = useRef(new Map<string, string[]>());
  const settle = (requestKey: string, controller: AbortController) => {
    if (running.current.get(requestKey) !== controller) return;
    running.current.delete(requestKey);
    markRefillRunning(runningKeys.current.get(requestKey) ?? [], false);
    runningKeys.current.delete(requestKey);
  };
  // Refill warm-ups (REFILL_WARMUP_MS): the pass the first hide would send, unpublished, by its request key; `done`
  // settles (never rejects) when it lands, fails or is aborted.
  const warmJobs = useBrowserStore(useShallow(s => warmRefillJobs(s, hidden, qualityGate(s, confirmed))
    .map(j => `${j.requestKey}\u0000${s.clusterModelSignature ?? ''}`)));
  const warming = useRef(new Map<string, { controller: AbortController; done: Promise<void> }>());
  const warmed = useRef(new Set<string>());
  const warmedFits = useRef(new Set<string>());
  useEffect(() => () => {
    for (const [requestKey, c] of running.current) { c.abort(); settle(requestKey, c); }
    running.current.clear();
    for (const w of warming.current.values()) w.controller.abort();
    warming.current.clear();
  }, []);
  useEffect(() => {
    // A warm-up no longer wanted (the view, fit or filters changed) stops, unless it is now a hide's pass.
    const wanted = new Set([...warmJobs.map(k => k.slice(0, k.lastIndexOf('\u0000'))), ...refillJobs(useBrowserStore.getState(), hidden).map(j => j.requestKey),
      ...running.current.keys()]);
    for (const [requestKey, w] of warming.current) {
      if (!wanted.has(requestKey)) { w.controller.abort(); warming.current.delete(requestKey); }
    }
    if (!warmJobs.length) return;
    const timer = setTimeout(() => {
      const s = useBrowserStore.getState();
      // Once per fit, at the view it landed in: a pan or zoom later warms nothing (each warm-up is a whole
      // working-set load beside the display's).
      const fit = s.clusterModelSignature;
      if (!fit || warmedFits.current.has(fit)) return;
      warmedFits.current.add(fit);
      for (const job of warmRefillJobs(s, hidden)) {
        if (warmed.current.has(job.requestKey) || warming.current.has(job.requestKey)) continue;
        warmed.current.add(job.requestKey);
        const controller = new AbortController();
        const done = sendRefillPass(s, job, controller.signal, false).then(() => undefined, () => undefined)
          .finally(() => { if (warming.current.get(job.requestKey)?.controller === controller) warming.current.delete(job.requestKey); });
        warming.current.set(job.requestKey, { controller, done });
      }
    }, REFILL_WARMUP_MS);
    return () => clearTimeout(timer);
  }, [warmJobs]);  // eslint-disable-line react-hooks/exhaustive-deps -- hidden reads are in the job keys
  useEffect(() => {
    if (!stale.length) return;
    restoreRefilledPanels(stale);
  }, [stale]);
  useEffect(() => {
    const s = useBrowserStore.getState();
    const wanted = refillJobs(s, hidden);
    const wantedKeys = new Set(wanted.map(j => j.requestKey));
    for (const [requestKey, controller] of running.current) {
      if (!wantedKeys.has(requestKey)) { controller.abort(); settle(requestKey, controller); }
    }
    for (const job of wanted) {
      if (running.current.has(job.requestKey)) continue;
      const controller = new AbortController();
      running.current.set(job.requestKey, controller);
      runningKeys.current.set(job.requestKey, job.keys);
      markRefillRunning(job.keys, true);
      const send = () => sendRefillPass(s, job, controller.signal);
      // A warm-up of this pass still running: this pass follows it (and finds its working set kept).
      const warm = warming.current.get(job.requestKey);
      const pass = warm
        ? warm.done.then(() => (controller.signal.aborted ? Promise.reject(new DOMException('aborted', 'AbortError')) : send()))
        : send();
      void pass.then(res => {
        settle(job.requestKey, controller);
        if (controller.signal.aborted) return;
        applyRefillResult(job, res);
      }).catch(error => {
        settle(job.requestKey, controller);
        if (!(error instanceof DOMException && error.name === 'AbortError')) console.error('Cluster refill failed:', error);
      });
    }
  }, [jobs]);  // eslint-disable-line react-hooks/exhaustive-deps -- hidden reads are in the job keys
}
