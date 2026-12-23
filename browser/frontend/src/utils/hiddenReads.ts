/**
 * {dataset: read ids hidden with Hide read in any of its panels} (a leaf module: Variants requests, the graph card and
 * the selection parity read it without importing one another; Codex audit 63 G5).
 */
import type { BrowserState } from '../stores/browserStore';
import { useReadActionsStore } from '../stores/readActionsStore';

export function hiddenReadsByDataset(s: Pick<BrowserState, 'panels' | 'datasets'>): Record<string, string[]> {
  const excluded = useReadActionsStore.getState().excludedReadIds;
  const datasetOf = new Map<string, string>();
  for (const d of s.datasets ?? []) datasetOf.set(d.id, d.id);
  for (const p of (s.panels ?? []) as Array<{ stateKey?: string | null; datasetId?: string | null; id: string }>) {
    if (p.datasetId) datasetOf.set(p.stateKey ?? p.datasetId, p.datasetId);
  }
  const out: Record<string, string[]> = {};
  for (const [key, ids] of Object.entries(excluded)) {
    const ds = datasetOf.get(key);
    if (!ds || !ids?.size) continue;
    out[ds] = [...new Set([...(out[ds] ?? []), ...ids])].sort();
  }
  return out;
}
