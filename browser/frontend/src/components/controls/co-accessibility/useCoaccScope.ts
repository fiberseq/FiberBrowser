import { clusterWindows } from '../../../utils/clusterTargets';
import { useSplitPanelStore } from '../../../stores/splitPanelStore';
import { useMemo } from 'react';
import { useBrowserStore } from '../../../stores/browserStore';
import { useReadActionsStore } from '../../../stores/readActionsStore';
import { useFocusedReadIds } from '../../../hooks/useFocusedReadIds';
import { computeEffectiveReadIdsByStateKey, flattenScopedReadIds, flattenScopedReadIdsForDataset } from '../../../utils/readScopes';
import { datasetDisplayScopes, type DisplayScopeState, type HiddenReads, type PanelScope } from '../../../utils/panelDisplayScope';

/**
 * The reads a position x position matrix counts (the Co-accessibility panel and the NFR pairs tab's Position
 * correlation): the targeted panels' datasets, with their cluster focus, read filters, and menu-hidden reads
 * intersected per state key. Combined requests keep dataset-scoped read IDs / structured scopes so repeated read
 * names in different datasets cannot leak between cohorts (Round 44 H9).
 */
export function useCoaccScope() {
  useSplitPanelStore(s => s.reads);
  const excludedReadIds = useReadActionsStore(s => s.excludedReadIds);
  const filteredReadIds = useBrowserStore(s => s.filteredReadIds);
  const { targetDatasetIds, targetStateKeys, stateKeyMap, focusedReadIdSets, hasClusterFocus } = useFocusedReadIds();
  const cohortKey = useBrowserStore(s => JSON.stringify(clusterWindows(s, targetDatasetIds).filter(w => targetStateKeys.includes(w.result_key))
    .filter(w => w.read_ids !== undefined).map(w => [w.result_key, w.read_ids])));
  const scopesKey = useBrowserStore(s => {
    const keysByDs: Record<string, string[]> = {};
    for (const dsId of targetDatasetIds) {
      const keys = stateKeyMap[dsId]?.length ? stateKeyMap[dsId] : [dsId];
      keysByDs[dsId] = keys;
    }
    const { readScopes } = datasetDisplayScopes(s as unknown as DisplayScopeState, excludedReadIds as HiddenReads, keysByDs);
    const structured: Record<string, PanelScope> = {};
    for (const [dsId, sc] of Object.entries(readScopes)) {
      if (sc.exclude_read_ids?.length || sc.exact_read_ids || sc.filter_groups?.length || sc.union_scopes?.length) {
        structured[dsId] = sc;
      }
    }
    return JSON.stringify(structured);
  });
  const effectiveReadScopesByDataset = useMemo(() => {
    const parsed = JSON.parse(scopesKey) as Record<string, PanelScope>;
    return Object.keys(parsed).length > 0 ? parsed : undefined;
  }, [scopesKey]);
  const readScopeForDataset = useMemo(
    () => (datasetId: string) => effectiveReadScopesByDataset?.[datasetId],
    [effectiveReadScopesByDataset],
  );
  const effectiveReadIdsByStateKey = useMemo(() => {
    const base = computeEffectiveReadIdsByStateKey(targetStateKeys, focusedReadIdSets, filteredReadIds) ?? {};
    for (const [key, ids] of JSON.parse(cohortKey) as [string, string[]][]) base[key] = base[key] ? ids.filter(id => base[key].includes(id)) : ids;
    return Object.keys(base).length ? base : null;
  }, [targetStateKeys, focusedReadIdSets, filteredReadIds, cohortKey]);
  const effectiveReadIds = useMemo(
    () => flattenScopedReadIds(effectiveReadIdsByStateKey, targetStateKeys, { preserveEmptyScope: true }),
    [effectiveReadIdsByStateKey, targetStateKeys],
  );
  const readIdsForDataset = useMemo(() => (datasetId: string) => {
    if (effectiveReadScopesByDataset?.[datasetId]) return undefined;
    return flattenScopedReadIdsForDataset(
      effectiveReadIdsByStateKey, stateKeyMap, datasetId, { preserveEmptyScope: true },
    );
  }, [effectiveReadIdsByStateKey, stateKeyMap, effectiveReadScopesByDataset]);
  const effectiveReadIdsByDataset = useMemo(() => {
    const scoped: Record<string, string[]> = {};
    for (const datasetId of targetDatasetIds) {
      const ids = readIdsForDataset(datasetId);
      if (ids !== undefined) scoped[datasetId] = ids;
    }
    return Object.keys(scoped).length > 0 ? scoped : undefined;
  }, [readIdsForDataset, targetDatasetIds]);
  return {
    targetDatasetIds, targetStateKeys, stateKeyMap, hasClusterFocus, filteredReadIds,
    effectiveReadIdsByStateKey, effectiveReadIds, effectiveReadIdsByDataset, readIdsForDataset,
    effectiveReadScopesByDataset, readScopeForDataset,
  };
}
