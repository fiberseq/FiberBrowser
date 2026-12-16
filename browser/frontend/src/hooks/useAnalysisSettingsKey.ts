import { DEFAULT_MAX_TERMINAL_GAP, maxTerminalGapOf } from '../utils/readPolicyKey';
import { useMemo } from 'react';
import { useBrowserStore } from '../stores/browserStore';
import { DEFAULT_MIN_FOOTPRINTS, MIN_FOOTPRINTS_ALL_READS } from '../stores/uiSlice';
import type { LayerQualityFilter } from '../types';

/**
 * Settings that change the reads the server analyses: quality filters, legacy
 * layer inference, Min footprints (its threshold, and "All reads, including uncalled"
 * showing reads without footprint calls), and the refresh generation (bumped when the quality sync
 * lands on the server). An analysis request key that includes this hides its
 * old result at once and fetches again once the server has the new settings.
 */
export function analysisSettingsKey(
  refreshGeneration: number,
  legacyLayerInference: boolean,
  legacyNucMinSize: number,
  qualityFilters: LayerQualityFilter[],
  /** Min footprints (a threshold, or -1); a boolean is the older "uncalled shown" flag (true: -1, false: the default). */
  minFootprints: number | boolean = DEFAULT_MIN_FOOTPRINTS,
  /** The other read-set filters an analysis follows: Min footprint quality and Spanning reads only. */
  readFilters: { minFpQuality?: number; spanningOnly?: boolean; maxTerminalGap?: number } = {},
): string {
  const mf = typeof minFootprints === 'boolean' ? (minFootprints ? MIN_FOOTPRINTS_ALL_READS : DEFAULT_MIN_FOOTPRINTS) : Math.round(minFootprints);
  return JSON.stringify([
    refreshGeneration,
    legacyLayerInference,
    legacyNucMinSize,
    qualityFilters.filter(f => f.enabled && f.minValue > 0).map(f => [f.layer, f.qualityName, f.minValue]),
    // Older keys unchanged at the default (5).
    ...(mf === MIN_FOOTPRINTS_ALL_READS ? ['uncalled'] : mf !== DEFAULT_MIN_FOOTPRINTS ? [['minfp', mf]] : []),
    ...((readFilters.minFpQuality ?? 0) > 0 ? [['fpq', readFilters.minFpQuality]] : []),
    ...(readFilters.spanningOnly ? ['spanning'] : []),
    ...(readFilters.maxTerminalGap !== undefined && readFilters.maxTerminalGap !== DEFAULT_MAX_TERMINAL_GAP
      ? [['gap', readFilters.maxTerminalGap]] : []),
  ]);
}

export function useAnalysisSettingsKey(): string {
  const refreshGeneration = useBrowserStore(s => s.refreshGeneration);
  const legacyLayerInference = useBrowserStore(s => s.legacyLayerInference);
  const legacyNucMinSize = useBrowserStore(s => s.legacyNucMinSize);
  const qualityFilters = useBrowserStore(s => s.activeColormap.qualityFilters);
  const minFootprints = useBrowserStore(s => s.minFootprints);
  const minFpQuality = useBrowserStore(s => s.minFpQuality);
  const spanningOnly = useBrowserStore(s => s.spanningOnly);
  const maxTerminalGap = useBrowserStore(s => maxTerminalGapOf(s));
  return useMemo(
    () => analysisSettingsKey(refreshGeneration, legacyLayerInference, legacyNucMinSize, qualityFilters, minFootprints,
      { minFpQuality, spanningOnly, maxTerminalGap }),
    [refreshGeneration, legacyLayerInference, legacyNucMinSize, qualityFilters, minFootprints, minFpQuality, spanningOnly, maxTerminalGap],
  );
}
