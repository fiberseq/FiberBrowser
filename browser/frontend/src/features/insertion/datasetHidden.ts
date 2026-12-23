/** Hide read for one dataset's readers (the hosted insertion lens, the lifted read inspector): the reads hidden in any
 *  panel of the dataset, as hub and Variants analyses count them (merge audit 63 Codex 321 r2 #6; owner decision: a
 *  read counts as hidden if any panel hides it). A sorted JSON list, '' when none, so it is a stable request key. */
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { hiddenReadsByDataset } from '../hub/selectionParity';

export function datasetHiddenJson(datasetId: string | null | undefined, s = useBrowserStore.getState()): string {
  const ids = datasetId ? hiddenReadsByDataset(s)[datasetId] ?? [] : [];
  return ids.length ? JSON.stringify([...ids].sort()) : '';
}

/** datasetHiddenJson, re-evaluated when a read is hidden or shown again, or the panels change. */
export function useDatasetHiddenJson(datasetId: string | null | undefined): string {
  useReadActionsStore(s => s.excludedReadIds);
  return useBrowserStore(s => datasetHiddenJson(datasetId, s));
}
