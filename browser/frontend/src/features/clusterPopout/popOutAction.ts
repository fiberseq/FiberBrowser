/**
 * Orchestrates cluster pop-out execution (3.2):
 * 1. Waits for any active refill pass on the source panel(s) under the shared activity tracker.
 * 2. Resolves linked/unlinked source panels and scoped memberships.
 * 3. Calls POST /api/datasets/pop_out_clusters (atomic server-side materialization).
 * 4. Inserts newly created first-class dataset panels beside their source with `popOutOf`,
 *    minimizes source panel(s) by default via `setPanelCollapsed` (firing the minimized-bar
 *    animation & notice), selects only the newly created panels so the source is excluded
 *    from the next joint fit, and records ONE undo step.
 */
import {
  freezeReadPoolApi,
  getReadPoolApi,
  popOutClustersApi,
  type PopOutSourceSpecPayload,
} from '../../api/clusterPopout';
import { trackActivity } from '../../stores/activityStore';
import { useBrowserStore } from '../../stores/browserStore';
import { seedHistoryBaseline, serializeDataset, type SerializedDataset } from '../../stores/historySlice';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { generatePanelId } from '../../stores/utils';
import { withoutGraphMembership } from '../../stores/graphMembership';
import { inComparisonGroup } from '../../utils/panelNavigation';
import { clearProfileReadPool } from '../../utils/profileReadPool';
import { activeDatasetIdsInBrowser, refreshPopoutTree } from '../popoutTree/popoutTreeActions';
import { usePopoutTreeStore } from '../popoutTree/popoutTreeStore';
import { useMetaLocusStore } from '../metaLocus/metaLocusStore';
import type { Dataset, PanelConfig } from '../../types';
import type { HiddenReads } from '../../utils/panelDisplayScope';
import { getClusterColor } from '../../components/tracks/read-track/constants';
import { waitForRefill } from '../clusterRefill/awaitRefill';
import {
  ensurePopoutRefillForKey,
  popoutRefillJob,
  qualityGate,
} from '../clusterRefill/useClusterRefill';
import {
  activeClusterRefinement,
  waitForActiveClusterRefinement,
} from '../../utils/progressiveAnalysis';
import { CANONICAL_CLUSTER_METHODS, matchRefinedLabels } from '../../utils/clusterLabelMatch';
import { runUiCluster } from '../../utils/clusterRunner';
import {
  buildPopoutDatasetName,
  captureFitModelSnapshot,
  MAX_POPOUT_DATASETS,
  resolvePanelClusterMembership,
  resolvePopoutSourcePanels,
  selectPanelMembers,
  type PopOutCombine,
  type PopOutMembership,
  type PopOutMode,
} from './membership';

export interface ExecutePopoutOptions {
  /** Invoked from a specific panel (colour bar / read context menu); null = ClusterPanel / Overview / command palette. */
  invokedPanelId?: string | null;
  /** Explicit source panel IDs (overrides invokedPanelId resolution when provided). */
  sourcePanelIds?: string[];
  /** Cluster IDs to pop out (either uniform across sources or per sourcePanelId). */
  clusterIds: number[] | Record<string, number[]>;
  combine?: PopOutCombine;
  mode?: PopOutMode;
  membership?: PopOutMembership;
  /** Default true (owner rule): minimize source panel(s) into the minimized-panels bar. */
  minimizeSource?: boolean;
  includeUnassigned?: boolean;
}

export interface ExecutePopoutResult {
  datasets: Dataset[];
  panelIds: string[];
}

function createPopoutPanel(source: PanelConfig | undefined, dataset: Dataset, sourceDatasetId: string): PanelConfig {
  const id = generatePanelId();
  const baseSubTracks = source?.subTracks?.length
    ? source.subTracks.map(t => ({ ...t }))
    : [{ type: 'reads' as const, visible: true }];
  const base: Partial<PanelConfig> = source ? withoutGraphMembership(source) : {};
  return {
    ...base,
    id,
    contentType: 'dataset',
    datasetId: dataset.id,
    stateKey: dataset.id,
    subTracks: baseSubTracks,
    collapsed: false,
    popOutOf: sourceDatasetId,
    linkGroup: null,
    layoutRow: source?.layoutRow ?? 0,
    layoutColumn: undefined,
    heightFraction: undefined,
    widthFraction: undefined,
    ...(source && inComparisonGroup(source) ? { ownLocus: true } : {}),
    readSubset: undefined,
    collapsedBySplitGroup: undefined,
    collapsedByContactRegionGroup: undefined,
    collapsedByHaplotypeGroup: undefined,
    regionLabel: undefined,
    contactRegionGroupId: undefined,
    contactRegionRole: undefined,
    genomeRegionGroupId: undefined,
    haplotypeGroup: undefined,
    haplotypeSide: undefined,
    title: undefined,
    titleDetail: undefined,
  };
}

export async function executeClusterPopout(opts: ExecutePopoutOptions): Promise<ExecutePopoutResult> {
  const combine: PopOutCombine = opts.combine ?? 'union';
  const mode: PopOutMode = opts.mode ?? 'follow';
  const membership: PopOutMembership = opts.membership ?? 'current';
  const minimizeSource = opts.minimizeSource ?? true;

  const initial = useBrowserStore.getState();
  const sourcePanels = opts.sourcePanelIds?.length
    ? initial.panels.filter(p => opts.sourcePanelIds!.includes(p.id) && p.contentType === 'dataset' && p.datasetId)
    : resolvePopoutSourcePanels(initial, opts.invokedPanelId);

  if (!sourcePanels.length) {
    throw new Error('No clustered dataset panel available to pop out.');
  }

  // 1. Never materialize a pop-out from a preview-only fit:
  //    - If full refinement is currently running, wait for it with visible progress.
  //      If refinement is cancelled (e.g. user changed settings/filters), abort cleanly without auto-restarting.
  //      If canonical k-means labels swapped during refinement, remap the selected cluster IDs identically to carryPreviewClusterState.
  //    - If refinement had already stopped leaving only a preview fit, finish full clustering first.
  const sourceStateKeys = sourcePanels.map(p => p.stateKey ?? p.datasetId!);
  const runningRefinement = activeClusterRefinement();
  let clusterRemapByKey: Map<string, Map<number, number>> | null = null;
  let sharedClusterRemap: Map<number, number> | null = null;
  if (runningRefinement && sourceStateKeys.some(k => runningRefinement.keys.includes(k))) {
    const preRefineAssignments: Record<string, Record<string, number>> = {};
    for (const k of sourceStateKeys) {
      if (initial.clusterAssignments[k]) preRefineAssignments[k] = { ...initial.clusterAssignments[k] };
    }
    const refineOutcome = await trackActivity('Finishing full clustering over all reads…', () =>
      waitForActiveClusterRefinement(),
    );
    if (refineOutcome === 'cancelled') {
      throw new Error('Full clustering was stopped before finishing. Finish clustering for all reads and try popping out again.');
    }
    const afterRef = useBrowserStore.getState();
    if (CANONICAL_CLUSTER_METHODS.has(afterRef.clusterMethod)) {
      const postRefineAssignments: Record<string, Record<string, number>> = {};
      for (const k of sourceStateKeys) {
        if (afterRef.clusterAssignments[k]) postRefineAssignments[k] = afterRef.clusterAssignments[k];
      }
      const inverseMap = (refToPrev: Map<number, number>) => {
        const toRefit = new Map<number, number>();
        for (const [r, p] of refToPrev) if (r !== p) toRefit.set(p, r);
        return toRefit;
      };
      const pooledKeys = sourceStateKeys.filter(k => preRefineAssignments[k] && postRefineAssignments[k]);
      if (pooledKeys.length > 0) {
        sharedClusterRemap = inverseMap(matchRefinedLabels(
          Object.fromEntries(pooledKeys.map(k => [k, preRefineAssignments[k]])),
          Object.fromEntries(pooledKeys.map(k => [k, postRefineAssignments[k]])),
        ));
        clusterRemapByKey = new Map();
        for (const k of pooledKeys) {
          clusterRemapByKey.set(k, inverseMap(matchRefinedLabels(
            { [k]: preRefineAssignments[k] },
            { [k]: postRefineAssignments[k] },
          )));
        }
      }
    }
  }

  const afterRefineWait = useBrowserStore.getState();
  const previewKeys = sourceStateKeys.filter(
    k => afterRefineWait.clusterPreparationSamples?.[k]?.method === 'displayed_reads_v1',
  );
  if (previewKeys.length > 0) {
    const displayedCount = previewKeys.reduce(
      (n, k) => n + (afterRefineWait.clusterPreparationSamples?.[k]?.selected_names ?? Object.keys(afterRefineWait.clusterAssignments[k] ?? {}).length),
      0,
    );
    const ranFull = await trackActivity('Finishing full clustering over all reads…', () =>
      runUiCluster({ skipPreview: true, fullPopulation: true }),
    );
    const afterFullRun = useBrowserStore.getState();
    const stillPreview = sourceStateKeys.some(
      k => afterFullRun.clusterPreparationSamples?.[k]?.method === 'displayed_reads_v1',
    );
    if (!ranFull || stillPreview) {
      throw new Error(
        `Cannot pop out from the preview (${displayedCount.toLocaleString()} displayed reads) — finish clustering for all reads first.`,
      );
    }
  }

  // 2. Wait for any active refill pass on the source panels before capturing membership; fail explicitly on timeout (M2).
  const currentBeforeRefill = useBrowserStore.getState();
  const pendingRefill = sourceStateKeys.filter(k => k in (currentBeforeRefill.clusterRefillRunning ?? {}));
  if (pendingRefill.length > 0 && membership === 'current') {
    const landed = await trackActivity('Preparing cluster reads…', () => waitForRefill(pendingRefill, () => false, 30_000));
    if (landed !== 'landed') {
      throw new Error('Timed out waiting for cluster refill to finish; retry once refill completes.');
    }
  }

  // 3. Ensure full working-set refill over ALL reads is complete when membership === 'current' and the fit is sampled
  //    (even when no cluster is currently hidden in the source panel). Never silently fall back to fit-only on failure.
  if (membership === 'current') {
    const stNow = useBrowserStore.getState();
    const hidNow = useReadActionsStore.getState().excludedReadIds as HiddenReads;
    const panelsNow = opts.sourcePanelIds?.length
      ? stNow.panels.filter(p => opts.sourcePanelIds!.includes(p.id) && p.contentType === 'dataset' && p.datasetId)
      : resolvePopoutSourcePanels(stNow, opts.invokedPanelId);
    const keysNeedingRefill: string[] = [];
    for (const p of panelsNow) {
      const infoPre = resolvePanelClusterMembership(stNow, hidNow, p);
      if (!infoPre || infoPre.unsupportedReason) continue;
      if (infoPre.isSampledWithoutRefill && popoutRefillJob(stNow, infoPre.stateKey, hidNow) !== null) {
        keysNeedingRefill.push(infoPre.stateKey);
      }
    }
    if (keysNeedingRefill.length > 0) {
      const failedKeys: string[] = [];
      await trackActivity('Filling cluster membership from all reads…', async () => {
        for (const key of keysNeedingRefill) {
          const entry = await ensurePopoutRefillForKey(key);
          if (!entry) failedKeys.push(key);
        }
      });
      if (failedKeys.length > 0) {
        throw new Error(
          'Fill from all reads failed — could not resolve full cluster membership. Try again or choose Fit reads only.',
        );
      }
    }
  }

  const state = useBrowserStore.getState();
  const hidden = useReadActionsStore.getState().excludedReadIds as HiddenReads;
  const finalSourcePanels = opts.sourcePanelIds?.length
    ? state.panels.filter(p => opts.sourcePanelIds!.includes(p.id) && p.contentType === 'dataset' && p.datasetId)
    : resolvePopoutSourcePanels(state, opts.invokedPanelId);
  const existingLabels = new Set(state.datasets.map(d => d.label || d.id));
  const payloadSources: PopOutSourceSpecPayload[] = [];
  const sourcePanelByDataset = new Map<string, PanelConfig>();

  let totalPlanned = 0;
  for (const panel of finalSourcePanels) {
    const info = resolvePanelClusterMembership(state, hidden, panel);
    if (!info) continue;
    if (info.unsupportedReason) throw new Error(info.unsupportedReason);
    // Re-check preview status right before submission (guards against a new preview committed during refill wait).
    if (info.isPreviewFit) {
      throw new Error(
        `Cannot pop out ${info.dataset.label} from a preview-only fit (${info.previewDisplayedCount.toLocaleString()} displayed reads) — finish clustering for all reads first.`,
      );
    }
    const rawCidsInput = Array.isArray(opts.clusterIds) ? opts.clusterIds : (opts.clusterIds[panel.id] ?? []);
    const remap = (state.clusterOrderScope ?? 'shared') === 'shared'
      ? sharedClusterRemap
      : (clusterRemapByKey?.get(info.stateKey) ?? sharedClusterRemap);
    const remappedCids = rawCidsInput.map(raw => {
      const c = Number(raw);
      return c >= 0 && remap ? (remap.get(c) ?? c) : c;
    });
    const allPickedCids = [...new Set(remappedCids)].sort((a, b) => a - b);
    if (!allPickedCids.length) continue;

    // Bind only a validated fit model matching this panel's label space (H7).
    const panelFitModel = captureFitModelSnapshot(state, info.stateKey);
    // If a sampled panel could not run client refill (e.g., independent viewport), route through server refill
    // when a validated fit model exists and quality filters are synced; otherwise fail explicitly instead of
    // silently popping out a sampled fit-only subset under membership === 'current'.
    const mustServerRefill = Boolean(membership === 'current' && info.isSampledWithoutRefill);
    if (mustServerRefill) {
      if (!qualityGate(state).ready) {
        throw new Error('Quality filter settings are still syncing — retry popping out in a moment.');
      }
      if (!panelFitModel) {
        throw new Error(
          `Cannot resolve full working-set membership for ${info.dataset.label} — cluster again or choose Fit reads only.`,
        );
      }
    }

    // For linked multi-panel pop-outs, restrict each panel to picked clusters that have reads after refill
    // (or keep all picked clusters when server refill will resolve membership).
    const cids = mustServerRefill
      ? allPickedCids
      : finalSourcePanels.length > 1
        ? allPickedCids.filter(cid => selectPanelMembers(info, [cid], membership).members.length > 0)
        : allPickedCids;
    if (!cids.length) continue;

    const groups = combine === 'separate' ? cids.map(c => [c]) : [cids];
    totalPlanned += groups.length;
    if (totalPlanned > MAX_POPOUT_DATASETS) {
      throw new Error(`Pop-out would create ${totalPlanned} datasets; limit is ${MAX_POPOUT_DATASETS} at a time.`);
    }

    const groupLabels = state.clusterGroupLabels?.[info.stateKey] ?? {};
    const stringLabels: Record<string, string> = {};
    for (const [k, v] of Object.entries(groupLabels)) stringLabels[String(k)] = v;

    const labels = groups.map(g => buildPopoutDatasetName(info.dataset, g, groupLabels, existingLabels));
    const colors = groups.map(g => getClusterColor(g[0]));
    if (!mustServerRefill) {
      for (const g of groups) {
        const sel = selectPanelMembers(info, g, membership);
        if (!sel.members.length) {
          throw new Error(`No eligible reads in ${info.dataset.label} for the selected cluster(s).`);
        }
      }
    }

    // Reuse already-computed client refill assignments directly rather than triggering a redundant
    // full-BAM server reassignment pass; only ask the server to resolve refill when client refill
    // could not run locally (e.g. independent panel viewport).
    const useServerRefill = Boolean(mustServerRefill);
    const labelSpace = state.clusterLabelSpace?.[info.stateKey] ?? state.clusterModelLabelSpace ?? null;
    // Explicit linkage key for linked-twin pairing (M2): empty string marks unlinked panels so they never falsely pair.
    const twinPairKey = panel.linkGroup ? `${panel.linkGroup}::${labelSpace ?? 'default'}` : '';
    const activeMetaName = info.origin.chrom.startsWith('meta:')
      ? (useMetaLocusStore.getState().status?.name ?? null)
      : null;
    payloadSources.push({
      source_dataset_id: info.dataset.id,
      source_panel_id: panel.id,
      source_label: info.dataset.label,
      cluster_ids: cids,
      combine,
      mode,
      membership,
      include_unassigned: Boolean(opts.includeUnassigned),
      origin: info.origin,
      ...(useServerRefill
        ? { resolve_refill: true, fit_assignments: info.fitAssignments }
        : { assignments: info.currentAssignments, fit_assignments: info.fitAssignments }),
      ...(info.scope.read_ids ? { read_ids: info.scope.read_ids } : {}),
      ...(info.scope.exclude_read_ids ? { exclude_read_ids: info.scope.exclude_read_ids } : {}),
      ...(panel.strand ? { strand: panel.strand } : {}),
      label_space: labelSpace,
      fit_model: panelFitModel,
      ...(Object.keys(stringLabels).length ? { cluster_labels: stringLabels } : {}),
      ...(activeMetaName ? { meta_locus_name: activeMetaName } : {}),
      twin_pair_key: twinPairKey,
      labels,
      colors,
    });
    sourcePanelByDataset.set(info.dataset.id, panel);
  }

  if (!payloadSources.length) {
    throw new Error('Select at least one cluster with reads to pop out.');
  }

  const res = await trackActivity('Creating cluster dataset…', () =>
    popOutClustersApi({ sources: payloadSources, max_created: MAX_POPOUT_DATASETS }),
  );
  if (!res.success || !res.datasets?.length) {
    throw new Error('Server did not return any pop-out datasets.');
  }

  // Commit datasets, panels, selection, and optional source minimization in ONE undo step.
  const storeNow = useBrowserStore.getState();
  seedHistoryBaseline(storeNow, 'Before popping out cluster', 'layout');

  const newPanelsBySourceId = new Map<string, PanelConfig[]>();
  const createdPanelIds: string[] = [];
  const createdSerialized: SerializedDataset[] = [];

  const poolsById = new Map((res.pools ?? []).map(p => [p.dataset_id, p]));
  res.datasets.forEach((ds) => {
    const srcId = ds.read_pool?.source_dataset_id ?? payloadSources[0].source_dataset_id;
    const srcPanel = sourcePanels.find(p => p.id === ds.read_pool?.source_panel_id) ?? sourcePanelByDataset.get(srcId);
    const childPanel = createPopoutPanel(srcPanel, ds, srcId);
    createdPanelIds.push(childPanel.id);
    const anchorKey = srcPanel?.id ?? '';
    const list = newPanelsBySourceId.get(anchorKey) ?? [];
    list.push(childPanel);
    newPanelsBySourceId.set(anchorKey, list);

    // Use the server's authoritative post-filter membership & provenance for Undo/Redo (M3).
    const poolSummary = poolsById.get(ds.id);
    const ser = serializeDataset(ds);
    if (ds.read_pool && poolSummary?.members?.length) {
      ser.read_pool_payload = {
        members: poolSummary.members,
        starting_members: poolSummary.starting_members ?? poolSummary.members,
        fit_members: poolSummary.fit_members ?? [],
        windows: poolSummary.windows ?? ds.read_pool.windows ?? [ds.read_pool.origin],
        ...(poolSummary.admissions ? { admissions: poolSummary.admissions } : {}),
        ...(poolSummary.source_policy ? { source_policy: poolSummary.source_policy } : {}),
        ...(poolSummary.source_fingerprints ? { source_fingerprints: poolSummary.source_fingerprints } : {}),
      };
    }
    createdSerialized.push(ser);
  });

  useBrowserStore.setState(s => {
    const existingIds = new Set(s.datasets.map(d => d.id));
    const datasets = [...s.datasets, ...res.datasets.filter(d => !existingIds.has(d.id))];
    let panels = [...s.panels];
    for (const [anchorId, children] of newPanelsBySourceId.entries()) {
      const idx = anchorId ? panels.findIndex(p => p.id === anchorId) : -1;
      if (idx >= 0) {
        panels = [...panels.slice(0, idx + 1), ...children, ...panels.slice(idx + 1)];
      } else {
        panels = [...panels, ...children];
      }
    }
    return {
      datasets,
      panels,
      // Explicitly target ONLY the newly created pop-outs so the source is excluded from the next joint fit
      // (even if the user opted to keep the source panel open).
      selectedDatasets: new Set(createdPanelIds),
      ...(s.activeClusterTreeNodeId ? { activeClusterTreeNodeId: null } : {}),
    };
  });

  // Minimize source panel(s) via setPanelCollapsed (without separate history snapshots) so the
  // minimized-bar animation, pulse, and "<source> minimized — Restore" notice fire naturally.
  if (minimizeSource) {
    for (const srcPanel of sourcePanels) {
      useBrowserStore.getState().setPanelCollapsed(srcPanel.id, true, { history: false });
    }
  }

  const label = res.datasets.length === 1
    ? `Pop out ${res.datasets[0].label}`
    : `Pop out ${res.datasets.length} cluster datasets`;
  useBrowserStore.getState().pushSnapshot(label, {
    kind: 'layout',
    createdDatasets: createdSerialized,
  });

  // Record actual visible dataset set before & after pop-out (respecting minimizeSource=false; M11) & sync tree.
  const prevIds = sourcePanels.map(p => p.datasetId!).filter(Boolean);
  const prevLbl = prevIds.map(id => initial.datasets.find(d => d.id === id)?.label ?? id).join(' + ') || 'Source';
  const afterVisible = activeDatasetIdsInBrowser();
  const nextIds = afterVisible.ids.length > 0 ? afterVisible.ids : res.datasets.map(d => d.id);
  const nextLbl = afterVisible.ids.length > 0 ? afterVisible.label : res.datasets.map(d => d.label).join(' + ');
  usePopoutTreeStore.getState().recordNavigation(prevIds, prevLbl, nextIds, nextLbl);
  void refreshPopoutTree({ quiet: true });

  return { datasets: res.datasets, panelIds: createdPanelIds };
}

/** Sync pop-out datasets created via Python/Jupyter (`sync_popout_panels`) into the live browser layout. */
export function syncPopoutPanelsFromServer(datasets: Dataset[], minimizeSource = true): void {
  if (!datasets.length) return;
  const s = useBrowserStore.getState();
  const existingIds = new Set(s.datasets.map(d => d.id));
  const added = datasets.filter(d => !existingIds.has(d.id));
  if (!added.length) return;

  const newPanels: PanelConfig[] = [];
  const sourcePanelIdsToMinimize = new Set<string>();
  const newPanelsBySource = new Map<string, PanelConfig[]>();

  for (const ds of added) {
    const srcId = ds.read_pool?.source_dataset_id ?? '';
    const srcPanel = s.panels.find(p => p.id === ds.read_pool?.source_panel_id)
      ?? s.panels.find(p => p.contentType === 'dataset' && p.datasetId === srcId && !p.collapsed)
      ?? s.panels.find(p => p.contentType === 'dataset' && p.datasetId === srcId);
    const child = createPopoutPanel(srcPanel, ds, srcId);
    newPanels.push(child);
    const key = srcPanel?.id ?? '';
    const list = newPanelsBySource.get(key) ?? [];
    list.push(child);
    newPanelsBySource.set(key, list);
    if (srcPanel && minimizeSource) sourcePanelIdsToMinimize.add(srcPanel.id);
  }

  useBrowserStore.setState(st => {
    let panels = [...st.panels];
    for (const [anchorId, children] of newPanelsBySource.entries()) {
      const idx = anchorId ? panels.findIndex(p => p.id === anchorId) : -1;
      if (idx >= 0) panels = [...panels.slice(0, idx + 1), ...children, ...panels.slice(idx + 1)];
      else panels = [...panels, ...children];
    }
    return {
      datasets: [...st.datasets, ...added],
      panels,
      selectedDatasets: new Set(newPanels.map(p => p.id)),
    };
  });

  if (minimizeSource) {
    for (const pid of sourcePanelIdsToMinimize) {
      useBrowserStore.getState().setPanelCollapsed(pid, true, { history: false });
    }
  }
  void refreshPopoutTree({ quiet: true });
}

/** Freeze a Follow-mode pop-out dataset to its exact current molecules. */
export async function freezePopoutDataset(datasetId: string): Promise<void> {
  const res = await freezeReadPoolApi(datasetId);
  if (!res.success || !res.dataset) return;
  useBrowserStore.setState(s => ({
    datasets: s.datasets.map(d => (d.id === datasetId ? res.dataset : d)),
  }));
  void refreshPopoutTree({ quiet: true });
}

/** Capture read_pool_payload before closing a pop-out dataset so Undo can restore it cleanly. */
export async function capturePopoutForUndo(dataset: Dataset): Promise<SerializedDataset> {
  const ser = serializeDataset(dataset);
  if (!dataset.read_pool) return ser;
  try {
    const detail = await getReadPoolApi(dataset.id, true, { quiet: true });
    if (detail.success && detail.members?.length) {
      ser.read_pool = detail.read_pool;
      ser.read_pool_payload = {
        members: detail.members,
        starting_members: detail.starting_members ?? detail.members,
        fit_members: detail.fit_members ?? [],
        windows: detail.windows ?? detail.read_pool.windows ?? [detail.read_pool.origin],
        ...(detail.admissions ? { admissions: detail.admissions } : {}),
        ...(detail.source_policy ? { source_policy: detail.source_policy } : {}),
        ...(detail.source_fingerprints ? { source_fingerprints: detail.source_fingerprints } : {}),
      };
    }
  } catch {
    // Best-effort; undo will report clearly if payload unavailable.
  }
  return ser;
}

/** Apply an updated pop-out dataset (after Follow refresh) and invalidate local profile/read caches. */
export function applyRefreshedPopoutDataset(updated: Dataset): void {
  clearProfileReadPool(updated.id);
  useBrowserStore.setState(s => ({
    datasets: s.datasets.map(d => (d.id === updated.id ? updated : d)),
  }));
  useBrowserStore.getState().triggerRefresh();
  void refreshPopoutTree({ quiet: true });
}
