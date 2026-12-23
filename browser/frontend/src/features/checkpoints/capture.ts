/**
 * Checkpoint capture coordinator (Checkpoints Phase 1).
 *
 * Waits for confirmed read settings and pending cluster refills, collects a detached
 * frontend snapshot via `collectFrontendState()`, and captures per-panel displayed-read
 * scopes (`panel_read_scopes`) preserving exact rendered read ordering and the distinction
 * between unrestricted (`included_ids: null`) and explicitly empty (`included_ids: []`) scopes.
 */
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { useSplitPanelStore } from '../../stores/splitPanelStore';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { useConfirmedReadSettings } from '../../hooks/useReadSettingsSync';
import { hasPendingReadSettingsWrites } from '../../hooks/readSettingsJoin';
import { collectFrontendState } from '../../api/session';
import { panelDisplayScope, splitMembership, type DisplayScopeState, type HiddenReads } from '../../utils/panelDisplayScope';
import { effectiveSignalFilters } from '../../utils/signalFilters';
import { maxTerminalGapOf } from '../../utils/readPolicyKey';
import { refillPendingKeys, waitForRefill } from '../clusterRefill/awaitRefill';
import { qualityGate } from '../clusterRefill/useClusterRefill';
import { useWorkspaceStore } from '../plots/workspace';
import { currentReferenceClaim, type ServerReference } from '../../utils/referenceContract';
import { getWorkspaceGeneration } from './workspaceGeneration';
import { waitForPanelsSettled } from './panelSettle';

export interface NormalizedReadPolicy {
  min_footprints: number;
  min_fp_quality: number;
  hide_uncalled: boolean;
  hide_terminal_gaps: boolean;
  terminal_gap_threshold: number;
  max_terminal_gap: number;
  hide_short_end_footprints: boolean;
  show_duplicate_reads: boolean;
  show_qc_fail_reads: boolean;
  spanning_only: boolean;
  legacy_layer_inference: boolean;
  legacy_nuc_min_size: number;
  quality_filters: Array<{ layer: string; quality_name: string; min_value: number }>;
  signal_filters: unknown;
  cluster_refill: boolean;
  cluster_refill_max_distance: number;
}

export interface SavedPanelReadScope {
  panel_id: string;
  state_key: string;
  dataset_id: string;
  source_digest?: string;
  genome?: string | null;
  chrom: string;
  start: number;
  end: number;
  strand?: string | null;
  lift_hap?: string | null;
  read_policy: NormalizedReadPolicy;
  /** `null` = unrestricted; `[]` = explicitly empty scope. */
  included_ids: string[] | null;
  excluded_ids: string[];
  split_membership: string[] | null;
  /** Exact ordered displayed read IDs (`activeReadIds[stateKey]`), or `null` if not yet rendered. */
  displayed_ids: string[] | null;
  sample_seed: string;
  display_mode: 'sample' | 'all';
  downsample_count: number | null;
  all_reads_display_cap: number;
}

export interface CapturedCheckpointState {
  workspace_generation: number | null;
  reference_claim: ServerReference;
  viewport: { chrom: string; start: number; end: number };
  frontend_state: Record<string, unknown>;
  panel_read_scopes: Record<string, SavedPanelReadScope>;
  /** Visible non-collapsed dataset panels whose displayed_ids were still unsettled at capture time (R10-H09). */
  unsettled_panels?: string[];
}

export function buildNormalizedReadPolicy(s: BrowserState): NormalizedReadPolicy {
  const activeQf = (s.activeColormap?.qualityFilters ?? [])
    .filter(f => f && f.enabled && f.minValue > 0)
    .map(f => ({
      layer: String(f.layer ?? '*'),
      quality_name: String(f.qualityName ?? 'nq'),
      min_value: Number(f.minValue),
    }));
  return {
    min_footprints: Number(s.minFootprints),
    min_fp_quality: Number(s.minFpQuality),
    hide_uncalled: Number(s.minFootprints) >= 0,
    hide_terminal_gaps: Boolean(s.hideTerminalGaps),
    terminal_gap_threshold: Number(s.terminalGapThreshold),
    max_terminal_gap: Number(maxTerminalGapOf(s)),
    hide_short_end_footprints: Boolean(s.hideShortEndFootprints),
    show_duplicate_reads: Boolean(s.showDuplicateReads),
    show_qc_fail_reads: Boolean(s.showQcFailReads),
    spanning_only: Boolean(s.spanningOnly),
    legacy_layer_inference: Boolean(s.legacyLayerInference),
    legacy_nuc_min_size: Number(s.legacyNucMinSize),
    quality_filters: activeQf,
    signal_filters: effectiveSignalFilters(s),
    cluster_refill: Boolean(s.clusterRefill),
    cluster_refill_max_distance: Number(s.clusterRefillMaxDistance),
  };
}

/**
 * Collect exact per-panel read scopes and displayed read IDs from the current store state.
 */
export function collectPanelReadScopes(
  s: BrowserState = useBrowserStore.getState(),
  hidden: HiddenReads = useReadActionsStore.getState().excludedReadIds as HiddenReads,
): Record<string, SavedPanelReadScope> {
  const scopes: Record<string, SavedPanelReadScope> = {};
  const policy = buildNormalizedReadPolicy(s);
  const splitReadsMap = useSplitPanelStore.getState().reads;

  for (const panel of s.panels) {
    if (panel.contentType !== 'dataset' || !panel.datasetId) continue;
    const stateKey = panel.stateKey ?? panel.datasetId;
    const viewport = panel.viewportOverride
      ? {
          chrom: panel.viewportOverride.chrom,
          start: Math.floor(panel.viewportOverride.start),
          end: Math.ceil(panel.viewportOverride.end),
        }
      : { chrom: s.chrom, start: s.start, end: s.end };

    const scope = panelDisplayScope(s as unknown as DisplayScopeState, hidden, stateKey, {
      viewport,
      datasetId: panel.datasetId,
      withFocus: true,
    });
    const splitSet = splitMembership(panel, stateKey, viewport, splitReadsMap[stateKey]);
    const activeIds = s.activeReadIds?.[stateKey];
    const trackStatus = s.readTrackStatus?.[stateKey] as {
      loading?: boolean;
      stale?: boolean;
      fetchFailed?: boolean;
      chrom?: string;
      start?: number;
      end?: number;
    } | undefined;
    const statusInvalid = Boolean(
      trackStatus && (
        trackStatus.loading
        || trackStatus.stale
        || trackStatus.fetchFailed
        || trackStatus.chrom !== viewport.chrom
        || trackStatus.start !== viewport.start
        || trackStatus.end !== viewport.end
      ),
    );
    const displayedIds = (!statusInvalid && Array.isArray(activeIds)) ? [...activeIds] : null;
    const ds = s.datasets.find(d => d.id === panel.datasetId);
    const poolDigest = (ds as unknown as { read_pool?: { membership_digest?: string } } | undefined)?.read_pool?.membership_digest;

    scopes[stateKey] = {
      panel_id: panel.id,
      state_key: stateKey,
      dataset_id: panel.datasetId,
      ...(poolDigest ? { source_digest: `pool:${poolDigest}` } : {}),
      genome: panel.genome ?? s.currentGenome ?? null,
      chrom: viewport.chrom,
      start: viewport.start,
      end: viewport.end,
      strand: panel.strand ?? null,
      lift_hap: panel.liftHap ?? null,
      read_policy: policy,
      included_ids: scope.read_ids !== undefined ? [...scope.read_ids] : null,
      excluded_ids: scope.exclude_read_ids ? [...scope.exclude_read_ids] : [],
      split_membership: splitSet !== null ? [...splitSet].sort() : null,
      displayed_ids: displayedIds,
      sample_seed: String(s.analysisSampleSeed ?? ''),
      display_mode: s.readDisplayMode === 'all' ? 'all' : 'sample',
      downsample_count: s.downsampleCount ?? null,
      all_reads_display_cap: Number(s.allReadsDisplayCap ?? 2000),
    };
  }
  return scopes;
}

async function waitForQualityReady(timeoutMs: number): Promise<void> {
  const isReady = () => (
    qualityGate(useBrowserStore.getState(), useConfirmedQualityFilters.getState()).ready
    && useConfirmedReadSettings.getState().pending === 0
    && !hasPendingReadSettingsWrites()
  );
  if (isReady()) return;
  await new Promise<void>((resolve, reject) => {
    const started = Date.now();
    let done = false;
    const finish = (err?: Error) => {
      if (done) return;
      done = true;
      clearInterval(timer);
      unsubQ();
      unsubR();
      if (err) reject(err);
      else resolve();
    };
    const check = () => {
      if (isReady()) finish();
      else if (Date.now() - started >= timeoutMs) {
        finish(new Error('Timed out waiting for read-settings confirmation before checkpoint capture.'));
      }
    };
    const timer = setInterval(check, 50);
    const unsubQ = useConfirmedQualityFilters.subscribe(check);
    const unsubR = useConfirmedReadSettings.subscribe(check);
  });
}

async function waitForVisiblePanelsSettledForCapture(timeoutMs: number): Promise<void> {
  const st = useBrowserStore.getState();
  const visibleKeys = st.panels
    .filter(p => p.contentType === 'dataset' && p.datasetId && !p.collapsed && (!st.fullViewPanelId || p.id === st.fullViewPanelId))
    .map(p => p.stateKey ?? p.datasetId!);
  if (visibleKeys.length === 0) return;
  const settled = await waitForPanelsSettled(visibleKeys, timeoutMs, {
    requireMountedInStore: true,
  });
  if (!settled) {
    throw Object.assign(
      new Error('Timed out waiting for visible panels to finish loading reads before checkpoint capture.'),
      { code: 'unsettled_panel_scope', category: 'integrity' },
    );
  }
}

function captureSignature(s: BrowserState): string {
  return JSON.stringify({
    chrom: s.chrom,
    start: s.start,
    end: s.end,
    datasets: s.datasets.map(d => d.id),
    panels: s.panels.map(p => `${p.id}:${p.datasetId ?? ''}:${p.collapsed ? 1 : 0}`),
    lastRestore: (s as unknown as { _lastRestoreTime?: number })._lastRestoreTime ?? 0,
  });
}

/**
 * Wait for pending refills and confirmed read settings, then capture an immutable detached
 * frontend snapshot + exact per-panel displayed read scopes for checkpoint creation.
 */
export async function collectCheckpointState(options: {
  waitForPending?: boolean;
  timeoutMs?: number;
} = {}): Promise<CapturedCheckpointState> {
  const { waitForPending = true, timeoutMs = 60_000 } = options;

  // Bind initiating generation and reference claim BEFORE awaiting refills/panels
  // so a mid-capture workspace replacement or genome switch is always detected.
  const genAtStart = getWorkspaceGeneration();
  const refAtStart = currentReferenceClaim();
  const refKeyStart = JSON.stringify(refAtStart);

  if (waitForPending) {
    await waitForQualityReady(Math.min(timeoutMs, 15_000));
    const s0 = useBrowserStore.getState();
    const hidden0 = useReadActionsStore.getState().excludedReadIds as HiddenReads;
    const keys = s0.panels
      .filter(p => p.contentType === 'dataset' && p.datasetId)
      .map(p => p.stateKey ?? p.datasetId!);
    const pending = refillPendingKeys(s0, keys, hidden0);
    if (pending.length > 0) {
      const outcome = await waitForRefill(
        pending,
        () => getWorkspaceGeneration() !== genAtStart,
        timeoutMs,
      );
      if (outcome === 'failed') {
        throw new Error('Cluster refill failed while preparing checkpoint capture.');
      }
      if (outcome === 'timeout') {
        throw new Error('Timed out waiting for cluster refill to finish before checkpoint capture.');
      }
      if (outcome === 'stopped') {
        throw new Error('Workspace changed while waiting for cluster refill during checkpoint capture.');
      }
    }
    await waitForVisiblePanelsSettledForCapture(Math.min(timeoutMs, 30_000));
  }

  if (genAtStart !== null && getWorkspaceGeneration() !== genAtStart) {
    throw new Error('Workspace changed while preparing checkpoint capture; retry capture.');
  }
  if (JSON.stringify(currentReferenceClaim()) !== refKeyStart) {
    throw new Error('Reference genome changed while preparing checkpoint capture; retry capture.');
  }

  const beforeSig = captureSignature(useBrowserStore.getState());
  const state = useBrowserStore.getState();
  const hidden = useReadActionsStore.getState().excludedReadIds as HiddenReads;
  const rawFrontend = collectFrontendState();

  // Detached immutable copy; never embed undo history or recursive collections.
  const frontend = JSON.parse(JSON.stringify(rawFrontend)) as Record<string, unknown>;
  delete frontend.historySnapshots;
  delete frontend.historyPointer;
  delete frontend.checkpoints;
  delete frontend.publicMode;

  const wsStore = useWorkspaceStore.getState();
  frontend.workspaceView = { view: wsStore.view, plotsTab: wsStore.plotsTab };

  const panelScopes = collectPanelReadScopes(state, hidden);
  const visibleUnsettled = state.panels
    .filter(p => p.contentType === 'dataset' && p.datasetId && !p.collapsed && (!state.fullViewPanelId || p.id === state.fullViewPanelId))
    .map(p => p.stateKey ?? p.datasetId!)
    .filter(key => !Array.isArray(panelScopes[key]?.displayed_ids));
  if (waitForPending && visibleUnsettled.length > 0) {
    throw Object.assign(
      new Error(`Visible panel(s) did not report settled displayed reads before capture: ${visibleUnsettled.join(', ')}.`),
      { code: 'unsettled_panel_scope', category: 'integrity', details: { panels: visibleUnsettled } },
    );
  }
  const afterSig = captureSignature(useBrowserStore.getState());
  if (afterSig !== beforeSig || JSON.stringify(currentReferenceClaim()) !== refKeyStart) {
    throw new Error('Workspace state changed during checkpoint serialization; retry capture.');
  }

  return {
    workspace_generation: genAtStart ?? getWorkspaceGeneration(),
    reference_claim: refAtStart,
    viewport: { chrom: state.chrom, start: state.start, end: state.end },
    frontend_state: frontend,
    panel_read_scopes: panelScopes,
    unsettled_panels: visibleUnsettled,
  };
}
