import { useSplitPanelStore } from '../stores/splitPanelStore';
import { useEffect } from 'react';
import { useBrowserStore } from '../stores/browserStore';
import { useCoaccStore } from '../stores/coaccStore';
import { useDafcStore } from '../stores/dafcStore';
import { usePanelLauncherStore } from '../stores/panelLauncherStore';
import { collectFrontendState } from '../api/session';
import { fetchApiResponse } from '../api/sharedFetch';
import { AUTO_SAVE_WATCHED_KEYS } from './useAutoSave';
import { extensionKeys } from '../stores/storeExtensions';
import { useReadActionsStore } from '../stores/readActionsStore';
import { collectPanelReadScopes } from '../features/checkpoints/capture';
import {
  clientWindowId,
  getWorkspaceGeneration,
  isRestoringCheckpoint,
} from '../features/checkpoints/workspaceGeneration';
import { sessionRestoresInFlight } from '../utils/sessionRestore';
import { usePerformanceStore } from '../stores/performanceStore';
import { activeDynamicAdded } from '../features/clusterRefill/clusterRefill';

const PUSH_DEBOUNCE_MS = 1500;
/**
 * A change to any of these pushes the view again. Every frontend field the headless figure engine reads
 * (browser/services/figure) must be here, in AUTO_SAVE_WATCHED_KEYS or a store extension's keys, or `figure()` draws
 * a stale view after that setting changes (useLiveFigureState.parity.test.ts checks it).
 */
export const LIVE_FIGURE_WATCHED_KEYS = [
  ...AUTO_SAVE_WATCHED_KEYS,
  'chrom', 'start', 'end', 'datasets', 'orthogonalTracks', 'slotOrder',
  'enabledCigarTypes', 'svDisplayEnabled', 'svMinLen', 'svMinSupport', 'svMinVaf', 'svConflictOptions', 'svSplits', 'clusterGroupLabels', 'readRowHeight', 'fillReadHeight', 'showCoverageHistogram',
  'isReversed', 'collapsedRows', 'uiScale', 'darkMode', 'fullViewPanelId', 'readScrollOffsets',
  // Read filters and gap settings the figure engine applies (Min footprints, quality, duplicates, QC-fail).
  'minFootprints', 'minFpQuality', 'showDuplicateReads', 'showQcFailReads', 'hideShortEndFootprints',
  'fillSmallGaps', 'fillGapSize', 'hideTerminalGaps', 'terminalGapThreshold',
  'legacyLayerInference', 'legacyNucMinSize', 'trackFilters', 'dynamicClustering', 'peakModes', 'loadAllReads', 'selectedDatasets',
  // The cluster refill the figure runs while clusters are hidden (services/figure/tracks/reads.py cluster_refill_state).
  'clusterRefill', 'clusterRefillMaxDistance', 'clusterRefillInfo', 'clusterModelSignature', 'clusterModelFitKeys', 'clusterDynamicAdded', 'dynamicOverlapMode', 'subnucleosomalThreshold', 'accessibilityThreshold',
  'showRelativeCoords', 'relativeTSS', 'showAnalysisDetails',
  // The panel scope headless numbers read (services/panel_scope.py: which panels and view a Quantify of the current
  // view compares) and the y-scale baseline its enrichment follows.
  'currentGenome', 'fastaPath', 'navigationMode', 'lastMovedPanels', 'clusterViewSettings',
  // A notebook's read filter (set_read_filter): the panels draw only its reads (Codex round 3 #16).
  'jupyterReadFilter',
] as const;
const WATCHED_KEYS = LIVE_FIGURE_WATCHED_KEYS;

/** Fields the figure engine reads that live in other stores, each with its own subscription below. */
export const LIVE_FIGURE_OTHER_STORE_KEYS = ['excludedReadIds', 'pinnedReadIds', 'splitPanelReads', 'browserPerformanceTier'] as const;

/**
 * Fields the figure engine reads that a session does not keep in its frontend state (the annotation tracks' name
 * filters are saved on the server's track list; the details toggle is a chrome preference; per-panel navigation
 * history is not saved): the live push adds them,
 * so `figure()` of the current view draws them as the tab does.
 */
export const LIVE_ONLY_FIGURE_KEYS = ['trackFilters', 'showAnalysisDetails', 'lastMovedPanels', 'jupyterReadFilter', 'clusterDynamicAdded', 'clusterRefillInfo'] as const;

export function liveOnlyFigureFields(state: Record<string, unknown>): Record<string, unknown> {
  return Object.fromEntries(LIVE_ONLY_FIGURE_KEYS.map(key => {
    if (key === 'clusterDynamicAdded') {
      const rawDyn = state.clusterDynamicAdded as Record<string, Record<string, number>> | undefined;
      const rawAssign = state.clusterAssignments as Record<string, Record<string, number>> | undefined;
      const clean: Record<string, Record<string, number>> = {};
      for (const [sk, dyn] of Object.entries(rawDyn ?? {})) {
        const valid = activeDynamicAdded(rawAssign?.[sk], dyn);
        if (valid && Object.keys(valid).length > 0) clean[sk] = valid;
      }
      return [key, clean];
    }
    if (key === 'clusterRefillInfo') {
      // Send lightweight refill ownership flags so live figures can recompute focused refills
      // on dynamically populated panels whose immutable fitted base is empty (Round 20 M4).
      const rawInfo = state.clusterRefillInfo as Record<string, { written?: Record<string, number> }> | undefined;
      const rawAssign = state.clusterAssignments as Record<string, Record<string, number>> | undefined;
      const owned: Record<string, boolean> = {};
      for (const [sk, info] of Object.entries(rawInfo ?? {})) {
        if (info?.written && info.written === rawAssign?.[sk]) owned[sk] = true;
      }
      return [key, owned];
    }
    return [key, state[key]];
  }));
}

/** Track-area size without the analysis strip, which figure renders leave out. */
function trackAreaSize(): { width: number; height: number } | null {
  const container = document.querySelector('[data-export-container]') as HTMLElement | null;
  if (!container) return null;
  const rect = container.getBoundingClientRect();
  const strip = container.querySelector('[data-testid="analysis-strip"], [data-testid="analysis-strip-collapsed"]');
  const stripHeight = strip ? strip.getBoundingClientRect().height : 0;
  return { width: Math.round(rect.width), height: Math.round(rect.height - stripHeight) };
}

/**
 * Keeps the server's copy of what this browser shows, so the API can render
 * "the current view" (/api/render/figure) exactly as it looks here: same
 * panels, clusters, colors, layers and track size. With several tabs open,
 * the one the user is looking at wins: hidden tabs don't push, and a tab
 * pushes again when it becomes visible.
 */
export function useLiveFigureState() {
  useEffect(() => {
    if (typeof window === 'undefined' || window.__FIBERBROWSER_RENDER_MODE) return;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let inFlight = false;
    let pending = false;
    const push = () => {
      const state = useBrowserStore.getState();
      if (state.publicMode || state.datasets.length === 0 || isRestoringCheckpoint() || sessionRestoresInFlight() > 0) return;
      if (document.visibilityState === 'hidden') return;
      if (inFlight) { pending = true; return; } // keep uploads in order
      inFlight = true;
      const gen = getWorkspaceGeneration();
      const body = {
        viewport: { chrom: state.chrom, start: state.start, end: state.end },
        frontend_state: { ...collectFrontendState(), ...liveOnlyFigureFields(state as unknown as Record<string, unknown>) },
        layout: trackAreaSize(),
        ...(gen !== null ? { workspace_generation: gen } : {}),
        window_id: clientWindowId(),
        panel_read_scopes: collectPanelReadScopes(state),
      };
      fetchApiResponse('/api/render/live_state', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }).catch(() => { /* best effort; the next change retries */ })
        .finally(() => {
          inFlight = false;
          if (pending) { pending = false; schedule(); }
        });
    };
    const schedule = () => {
      if (timer) clearTimeout(timer);
      timer = setTimeout(push, PUSH_DEBOUNCE_MS);
    };
    const unsubBrowser = useBrowserStore.subscribe((state, prev) => {
      const s = state as unknown as Record<string, unknown>;
      const p = prev as unknown as Record<string, unknown>;
      if (WATCHED_KEYS.some(key => s[key] !== p[key])
        || extensionKeys().some(key => (s as unknown as Record<string, unknown>)[key] !== (p as unknown as Record<string, unknown>)[key])) schedule();
    });
    // Contact-map and co-accessibility settings live in their own stores.
    const unsubDafc = useDafcStore.subscribe(schedule);
    const unsubCoacc = useCoaccStore.subscribe(schedule);
    // The strip comes and goes with Analysis panels: Strip/Sidebar rail (the track area's height changes).
    const unsubLauncher = usePanelLauncherStore.subscribe((state, prev) => { if (state.mode !== prev.mode) schedule(); });
    // Reads hidden with "Exclude selected" or pinned (serialized with the session as excludedReadIds / pinnedReadIds).
    const unsubExcluded = useReadActionsStore.subscribe((state, prev) => {
      if (state.excludedReadIds !== prev.excludedReadIds || state.pinnedReadIds !== prev.pinnedReadIds) schedule();
    });
    // A split panel's frozen membership (serialized as splitPanelReads): Quantify's fresh sample and headless
    // reclustering read it (Codex r8 H2).
    const unsubSplit = useSplitPanelStore.subscribe((state, prev) => { if (state.reads !== prev.reads) schedule(); });
    const unsubPerf = usePerformanceStore.subscribe(schedule);
    const onVisible = () => { if (document.visibilityState === 'visible') schedule(); };
    window.addEventListener('resize', schedule);
    window.addEventListener('focus', schedule);
    document.addEventListener('visibilitychange', onVisible);
    schedule();
    return () => {
      if (timer) clearTimeout(timer);
      unsubBrowser();
      unsubDafc();
      unsubCoacc();
      unsubLauncher();
      unsubExcluded();
      unsubSplit();
      unsubPerf();
      window.removeEventListener('resize', schedule);
      window.removeEventListener('focus', schedule);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, []);
}
