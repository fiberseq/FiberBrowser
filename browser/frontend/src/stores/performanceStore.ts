import { create } from 'zustand';
import { fetchJson } from '../api/sharedFetch';
import { setReadRegionBudget } from '../api/loadedReadRegion';
import { setReadExpansionBudget } from '../api/readBinary';
import { setReadPrefetchMargin } from '../api/readOperations';
import { applyBrowserPerformanceMode, inferBrowserPerformanceProfile, type BrowserPerformanceTier, type PerformanceMode } from '../utils/performanceProfile';
import { setCanvasRenderScale } from '../utils/canvasUtils';
import { useBrowserStore } from './browserStore';
import { isSandboxPage } from '../utils/sandbox';
import { isPublicServerPage } from '../utils/publicServerFlag';

export interface PerformanceCustomOverrides {
  sample_target?: number;
  max_working_reads?: number;
  decode_workers?: number;
  workers?: number;
  numeric_threads?: number;
  bam_threads?: number;
  prefetch_multiplier?: number;
  cache_budget_mib?: number;
  client_cohort_mib?: number;
  all_reads_display_cap?: number;
  molecule_memory_mib?: number;
}

export interface PerformanceInfo {
  mode: PerformanceMode;
  effective: BrowserPerformanceTier;
  custom?: PerformanceCustomOverrides;
  hardware: { total_memory_bytes: number; cores: number };
  client_cohort_bytes: number;
  client_expansion_bytes: number;
  margin_fraction: number;
  max_working_reads: number;
  sample_target: number;
  workers: number;
  numeric_threads: number;
  decode_workers: number;
  bam_threads?: number;
  prefetch_multiplier: number;
  all_reads_display_cap?: number;
  molecule_memory_bytes?: number;
  cache_budget_mib?: number;
  caches: Record<string, { budget_bytes: number; retained_bytes: number; entries: number }>;
  shared_caches?: Array<{ group: string; budget_bytes: number; retained_bytes: number; entries: number }>;
}

/** Machine preferences are independent of sessions and undo snapshots. */
export function applyPerformanceInfo(info: PerformanceInfo, refresh = true): void {
  const profile = applyBrowserPerformanceMode(info.mode, info.effective);
  setReadPrefetchMargin(info.margin_fraction, info.prefetch_multiplier);
  setReadRegionBudget(info.client_cohort_bytes);
  setReadExpansionBudget(info.client_expansion_bytes);
  setCanvasRenderScale(profile.interactiveCanvasScale);
  const displayCap = typeof info.all_reads_display_cap === 'number' && info.all_reads_display_cap > 0
    ? info.all_reads_display_cap
    : profile.defaultAllReadsDisplayCap;
  useBrowserStore.setState(s => ({
    allReadsDisplayCap: displayCap,
    backgroundReadCap: profile.defaultBackgroundReadCap,
    maxRegionForReads: profile.defaultMaxRegionForReads,
    ...(info.effective === 'low' ? { readDisplayMode: 'sample' as const, loadAllReads: {}, cachedLayerTypes: {} } : {}),
    refreshGeneration: s.refreshGeneration + (refresh ? 1 : 0),
  }));
  usePerformanceStore.setState({ info, error: null });
}

interface PerformanceState {
  info: PerformanceInfo | null;
  busy: boolean;
  error: string | null;
  setMode: (mode: PerformanceMode, custom?: PerformanceCustomOverrides) => Promise<void>;
  releaseCaches: () => Promise<void>;
  refresh: () => Promise<void>;
}

export const usePerformanceStore = create<PerformanceState>((set) => ({
  info: null, busy: false, error: null,
  setMode: async (mode, custom) => {
    set({ busy: true, error: null });
    try {
      const payload: Record<string, unknown> = {
        mode,
        browser_tier: inferBrowserPerformanceProfile().tier,
      };
      if (mode === 'custom' && custom) payload.custom = custom;
      applyPerformanceInfo(await fetchJson<PerformanceInfo>('/api/app/performance', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      }));
    } catch (error) { set({ error: error instanceof Error ? error.message : String(error) }); }
    finally { set({ busy: false }); }
  },
  releaseCaches: async () => {
    set({ busy: true, error: null });
    try {
      const info = await fetchJson<PerformanceInfo>('/api/app/performance/release_caches', { method: 'POST' });
      set({ info, error: null });
    } catch (error) { set({ error: error instanceof Error ? error.message : String(error) }); }
    finally { set({ busy: false }); }
  },
  refresh: async () => {
    try {
      const info = await fetchJson<PerformanceInfo>('/api/app/performance');
      const previous = usePerformanceStore.getState().info;
      const customChanged = JSON.stringify(previous?.custom ?? {}) !== JSON.stringify(info.custom ?? {});
      if (previous && (previous.mode !== info.mode || previous.effective !== info.effective || customChanged)) applyPerformanceInfo(info);
      else set({ info });
    }
    catch (error) { set({ error: error instanceof Error ? error.message : String(error) }); }
  },
}));

export async function initializePerformanceMode(): Promise<void> {
  if (isSandboxPage() || isPublicServerPage()) return;
  try {
    let info = await fetchJson<PerformanceInfo>('/api/app/performance');
    if (info.mode === 'auto') {
      info = await fetchJson<PerformanceInfo>('/api/app/performance', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode: 'auto', browser_tier: inferBrowserPerformanceProfile().tier, persist: false }),
      });
    }
    applyPerformanceInfo(info, false);
  } catch { /* A shared server keeps its operator's limits. */ }
}
