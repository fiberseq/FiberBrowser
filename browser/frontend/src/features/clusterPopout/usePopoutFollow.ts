/**
 * Follow-mode cluster pop-out synchronization hook (3.2).
 *
 * Mounted once in Browser.tsx alongside `useClusterRefill()`.
 * Whenever a Follow-mode pop-out is viewing a region overlapping its fitted region that extends
 * beyond its already-materialized windows (e.g., panning or zooming out), this hook reuses the
 * cluster refill assignment path (`/api/assign_to_clusters`, unpublished, through the shared
 * activity tracker) over the source dataset, takes in newly assigned reads for the pop-out's
 * cluster IDs (always retaining starting reads), and refreshes the private materialized BAM.
 *
 * Outside the fitted region: does nothing (keeps frozen molecules; PopoutAwayBanner shows
 * "Outside the fitted region · Go back").
 * Freeze mode: never runs.
 */
import { useEffect, useRef } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { assignToClusters } from '../../api/clustering';
import { refreshReadPoolApi } from '../../api/clusterPopout';
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { trackActivity } from '../../stores/activityStore';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { readPolicyKeyOf } from '../../utils/readPolicyKey';
import { panelDisplayScope, scopeDigestOf, type DisplayScopeState, type HiddenReads } from '../../utils/panelDisplayScope';
import type { Dataset, PeakMode, ReadPoolOrigin } from '../../types';
import { qualityGate, type QualityGate } from '../clusterRefill/useClusterRefill';
import { DEFAULT_CLUSTER_REFILL_MAX_DISTANCE, mergeRefill, refillBase } from '../clusterRefill/clusterRefill';
import { applyRefreshedPopoutDataset } from './popOutAction';
import { popoutOutsideFittedRegion, viewCoveredByPoolWindows } from './membership';

export const FOLLOW_DEBOUNCE_MS = 300;

export interface FollowRefreshJob {
  datasetId: string;
  sourceDatasetId: string;
  requestKey: string;
  view: ReadPoolOrigin;
  clusterIds: number[];
  fitModel: Record<string, unknown>;
  sourceScope: { read_ids?: string[]; exclude_read_ids?: string[] };
  sourceStrand?: 'CT' | 'GA' | null;
  sourceBaseAssignments: Record<string, number>;
  sourceFitId: string | null;
}

/** Pure planner: returns Follow-mode pop-out refresh jobs needed for the current view/policy. */
export function followRefreshJobs(
  s: BrowserState,
  hidden: HiddenReads,
  gate: QualityGate = qualityGate(s),
): FollowRefreshJob[] {
  if (!gate.ready) return [];
  const jobs: FollowRefreshJob[] = [];
  const byId = new Map<string, Dataset>(s.datasets.map(d => [d.id, d]));

  for (const ds of s.datasets) {
    const pool = ds.read_pool;
    if (!pool || pool.mode !== 'follow' || pool.follow_status === 'paused') continue;
    const panel = s.panels.find(p => p.contentType === 'dataset' && p.datasetId === ds.id && !p.collapsed);
    if (!panel) continue;
    const view: ReadPoolOrigin = panel.viewportOverride
      ? {
          chrom: panel.viewportOverride.chrom,
          start: Math.floor(panel.viewportOverride.start),
          end: Math.ceil(panel.viewportOverride.end),
        }
      : {
          chrom: s.chrom,
          start: Math.floor(s.start),
          end: Math.ceil(s.end),
        };
    if (!view.chrom || view.end <= view.start) continue;
    // Outside the fitted region: keep frozen molecules only; never refill.
    if (popoutOutsideFittedRegion(pool, view)) continue;
    // Already materialized over this window: nothing new to pull in.
    if (viewCoveredByPoolWindows(pool, view)) continue;

    const source = byId.get(pool.source_dataset_id);
    if (!source) continue;
    if (source.source_identity && pool.source_identity && source.source_identity !== pool.source_identity) continue;
    const fitModel = pool.fit_model;
    if (!fitModel || typeof fitModel !== 'object') continue;
    // If this pool was bound to a frontend model_signature that was later invalidated (e.g. merged/replaced),
    // do not refill with stale patterns (H7).
    const boundSig = fitModel.model_signature as string | null | undefined;
    const sourcePanel = s.panels.find(p => p.id === pool.source_panel_id)
      ?? s.panels.find(p => p.contentType === 'dataset' && p.datasetId === source.id);
    const sourceKey = sourcePanel ? (sourcePanel.stateKey ?? sourcePanel.datasetId ?? source.id) : source.id;
    const sourceSpace = s.clusterLabelSpace?.[sourceKey];
    if (boundSig && sourceSpace === s.clusterModelLabelSpace && s.clusterModelSignature !== boundSig) continue;
    const patterns = (fitModel.patterns ?? {}) as Record<string, number[]>;
    const centroids = (fitModel.centroids ?? {}) as Record<string, number[]>;
    const peaks = (fitModel.peak_regions ?? []) as Array<{ start: number; end: number; mode?: string }>;
    if (!peaks.length || (!Object.keys(patterns).length && !Object.keys(centroids).length)) continue;

    const sourceScope = panelDisplayScope(s as unknown as DisplayScopeState, hidden, sourceKey, {
      viewport: view,
      withFocus: false,
      datasetId: source.id,
    });
    const sourceStrand = pool.strand ?? sourcePanel?.strand ?? null;
    const sourceBaseAssignments = refillBase(s.clusterRefillInfo?.[sourceKey], s.clusterAssignments[sourceKey]);
    const requestKey = [
      ds.id,
      pool.generation,
      source.id,
      view.chrom,
      view.start,
      view.end,
      scopeDigestOf(sourceScope),
      sourceStrand ?? '',
      readPolicyKeyOf(s),
      +!!s.spanningOnly,
      `q${gate.revision}`,
    ].join('|');

    jobs.push({
      datasetId: ds.id,
      sourceDatasetId: source.id,
      requestKey,
      view,
      clusterIds: pool.cluster_ids,
      fitModel,
      sourceScope,
      sourceStrand,
      sourceBaseAssignments,
      sourceFitId: pool.fit_id ?? null,
    });
  }
  return jobs;
}

async function runFollowJob(job: FollowRefreshJob, signal: AbortSignal): Promise<void> {
  const s = useBrowserStore.getState();
  const patterns = (job.fitModel.patterns ?? {}) as Record<string, number[]>;
  const centroids = (job.fitModel.centroids ?? {}) as Record<string, number[]>;
  const useCentroids = Object.keys(patterns).length === 0 && Object.keys(centroids).length > 0;
  const peaks = ((job.fitModel.peak_regions ?? []) as Array<{ start: number; end: number; mode?: string }>).map(p => ({
    start: p.start,
    end: p.end,
    mode: (p.mode || 'accessibility') as PeakMode,
  }));
  const subnuc = Number(job.fitModel.subnucleosomal_threshold ?? s.subnucleosomalThreshold ?? 80);
  const acc = Number(job.fitModel.accessibility_threshold ?? s.accessibilityThreshold ?? 0.5);
  const overlapMode = (job.fitModel.overlap_mode as 'conservative' | 'aggressive' | undefined) ?? s.dynamicOverlapMode;
  const maxDistance = Number(job.fitModel.max_distance ?? s.clusterRefillMaxDistance ?? DEFAULT_CLUSTER_REFILL_MAX_DISTANCE);
  const featureRules = (job.fitModel.feature_rules ?? s.clusterFeatureRules) as BrowserState['clusterFeatureRules'];
  const metricCohort = (job.fitModel.metric_cohort ?? s.clusterMetricCohort) as BrowserState['clusterMetricCohort'];
  const peakWidths = (job.fitModel.peak_widths ?? s.clusterPeakWidths) as number[] | undefined;

  const assigned = await trackActivity(
    'Updating cluster dataset…',
    () => assignToClusters(
      job.view.chrom,
      job.view.start,
      job.view.end,
      peaks,
      patterns,
      [job.sourceDatasetId],
      s.spanningOnly,
      subnuc,
      acc,
      {
        sampleSeed: s.analysisSampleSeed,
        clusterFeatureRules: featureRules,
        signal,
        viewports: [{
          dataset_id: job.sourceDatasetId,
          result_key: job.sourceDatasetId,
          chrom: job.view.chrom,
          start: job.view.start,
          end: job.view.end,
          ...(job.sourceScope.read_ids ? { read_ids: job.sourceScope.read_ids } : {}),
          ...(job.sourceScope.exclude_read_ids ? { exclude_read_ids: job.sourceScope.exclude_read_ids } : {}),
          ...(job.sourceStrand ? { strand: job.sourceStrand } : {}),
        }],
        overlapMode,
        metricCohort,
        maxDistance,
        publish: false,
        ...(useCentroids ? { centroids, peakWidths } : {}),
      },
    ),
    { scope: [job.datasetId] },
  );
  if (signal.aborted) return;

  const rawMap = assigned.results?.[job.sourceDatasetId]?.assignments ?? {};
  // Fitted source labels stay authoritative over refill labels (same merge rule as clusterRefill).
  const merged = mergeRefill(job.sourceBaseAssignments, rawMap);
  const wanted = new Set(job.clusterIds);
  const addedMembers = Object.entries(merged.final)
    .filter(([, cid]) => wanted.has(cid))
    .map(([rid]) => rid);

  const refreshed = await refreshReadPoolApi(
    job.datasetId,
    {
      chrom: job.view.chrom,
      start: job.view.start,
      end: job.view.end,
      added_members: addedMembers,
      ...(job.sourceScope.read_ids ? { read_ids: job.sourceScope.read_ids } : {}),
      ...(job.sourceScope.exclude_read_ids ? { exclude_read_ids: job.sourceScope.exclude_read_ids } : {}),
      ...(job.sourceStrand ? { strand: job.sourceStrand } : {}),
    },
    { signal },
  );
  if (signal.aborted) return;
  if (refreshed.success && refreshed.dataset) {
    if (refreshed.changed) {
      applyRefreshedPopoutDataset(refreshed.dataset);
    } else {
      // Update windows/paused status without busting loaded reads unnecessarily.
      useBrowserStore.setState(st => ({
        datasets: st.datasets.map(d => (d.id === job.datasetId ? refreshed.dataset : d)),
      }));
    }
  }
}

export function usePopoutFollow(): void {
  const hidden = useReadActionsStore(s => s.excludedReadIds) as HiddenReads;
  const confirmed = useConfirmedQualityFilters(useShallow(c => ({
    key: c.key, revision: c.revision, pending: c.pending, failed: c.failed,
  })));
  const jobKeys = useBrowserStore(useShallow(s =>
    followRefreshJobs(s, hidden, qualityGate(s, confirmed)).map(j => j.requestKey),
  ));
  const datasetIdentityKey = useBrowserStore(s =>
    s.datasets.map(d => `${d.id}:${d.source_identity ?? ''}:${d.read_pool?.follow_status ?? ''}`).join('|'),
  );

  // Immediately reflect paused status in UI when a Follow pop-out's source closes or changes identity (L1).
  useEffect(() => {
    const s = useBrowserStore.getState();
    const byId = new Map(s.datasets.map(d => [d.id, d]));
    let dirty = false;
    const nextDatasets = s.datasets.map(ds => {
      const pool = ds.read_pool;
      if (!pool || pool.mode !== 'follow' || pool.follow_status === 'paused') return ds;
      const src = byId.get(pool.source_dataset_id);
      if (!src) {
        dirty = true;
        return { ...ds, read_pool: { ...pool, follow_status: 'paused' as const, follow_pause_reason: 'Source dataset is closed; keeping frozen molecules.' } };
      }
      if (src.source_identity && pool.source_identity && src.source_identity !== pool.source_identity) {
        dirty = true;
        return { ...ds, read_pool: { ...pool, follow_status: 'paused' as const, follow_pause_reason: 'Source dataset changed; keeping frozen molecules.' } };
      }
      return ds;
    });
    if (dirty) useBrowserStore.setState({ datasets: nextDatasets });
  }, [datasetIdentityKey]);

  const running = useRef(new Map<string, AbortController>());
  const completed = useRef(new Set<string>());

  useEffect(() => () => {
    for (const c of running.current.values()) c.abort();
    running.current.clear();
  }, []);

  useEffect(() => {
    const s = useBrowserStore.getState();
    const wanted = followRefreshJobs(s, hidden, qualityGate(s, confirmed));
    const wantedKeys = new Set(wanted.map(j => j.requestKey));
    for (const [key, ctrl] of running.current) {
      if (!wantedKeys.has(key)) {
        ctrl.abort();
        running.current.delete(key);
      }
    }
    const pending = wanted.filter(j => !running.current.has(j.requestKey) && !completed.current.has(j.requestKey));
    if (!pending.length) return;

    const timer = window.setTimeout(() => {
      for (const job of pending) {
        if (running.current.has(job.requestKey) || completed.current.has(job.requestKey)) continue;
        const controller = new AbortController();
        running.current.set(job.requestKey, controller);
        void runFollowJob(job, controller.signal)
          .then(() => {
            if (!controller.signal.aborted) completed.current.add(job.requestKey);
          })
          .catch(error => {
            if (!(error instanceof DOMException && error.name === 'AbortError')) {
              console.error('Cluster pop-out follow refresh failed:', error);
            }
          })
          .finally(() => {
            if (running.current.get(job.requestKey) === controller) {
              running.current.delete(job.requestKey);
            }
          });
      }
    }, FOLLOW_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobKeys]);
}
