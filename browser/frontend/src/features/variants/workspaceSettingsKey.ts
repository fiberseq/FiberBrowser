/**
 * The workspace read settings the server composes rows with, as it confirmed them (quality filters, legacy-layer
 * inference and its nucleosome minimum, the read-end footprint cutoff): the graph panel's readSettingsKey. 3.1.5 lets
 * another window change them (hooks/readSettingsJoin.ts): a Variants request identity that carries this key asks
 * again when they change, instead of keeping counts of the old rows (3.1.5 merge-up, Codex 321 #3).
 */
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { useConfirmedReadSettings } from '../../hooks/useReadSettingsSync';

/** Matches backend ``quality_filters_require_full_projection``: true when an active quality filter
 *  can remove primary footprints and drop whole reads (making displayed read survival viewport-sensitive
 *  even when Spanning reads only is off). */
function filterCanDropReads(layer: unknown, qualityName: unknown, minValue: unknown): boolean {
  const minVal = Number(minValue) || 0;
  if (minVal <= 0) return false;
  const l = String(layer || '*');
  const q = String(qualityName || '');
  if (l === 'nuc' || l === 'footprint') return true;
  return l === '*' && (q === '' || q === 'nq');
}

export function qualityFiltersCanDropReads(s?: Pick<BrowserState, 'activeColormap'>): boolean {
  const confirmedKey = useConfirmedQualityFilters.getState().key;
  if (confirmedKey !== null) {
    try {
      const parsed = JSON.parse(confirmedKey) as Array<{ layer?: string; quality_name?: string; min_value?: number }>;
      if (Array.isArray(parsed)) {
        return parsed.some(f => filterCanDropReads(f?.layer, f?.quality_name, f?.min_value));
      }
    } catch { /* fall through to store */ }
  }
  const filters = (s ?? useBrowserStore.getState()).activeColormap?.qualityFilters ?? [];
  return filters.some(f => f.enabled !== false && filterCanDropReads(f.layer, f.qualityName, f.minValue));
}

export function useQualityFiltersCanDropReads(): boolean {
  const confirmedKey = useConfirmedQualityFilters(s => s.key);
  const storeFilters = useBrowserStore(s => s.activeColormap?.qualityFilters);
  if (confirmedKey !== null) {
    try {
      const parsed = JSON.parse(confirmedKey) as Array<{ layer?: string; quality_name?: string; min_value?: number }>;
      if (Array.isArray(parsed)) {
        return parsed.some(f => filterCanDropReads(f?.layer, f?.quality_name, f?.min_value));
      }
    } catch { /* fall through to store */ }
  }
  return (storeFilters ?? []).some(f => f.enabled !== false && filterCanDropReads(f.layer, f.qualityName, f.minValue));
}

/** Imperative snapshot of confirmed workspace read settings (quality filters, legacy inference, read-end cutoff). */
export function workspaceSettingsKeyNow(): string {
  const q = useConfirmedQualityFilters.getState();
  const s = useConfirmedReadSettings.getState();
  return JSON.stringify([JSON.stringify([s.legacy, s.readEnd, s.revision]), JSON.stringify([q.key, q.revision])]);
}

export function useWorkspaceSettingsKey(): string {
  const quality = useConfirmedQualityFilters(s => JSON.stringify([s.key, s.revision]));
  const settings = useConfirmedReadSettings(s => JSON.stringify([s.legacy, s.readEnd, s.revision]));
  return JSON.stringify([settings, quality]);
}
