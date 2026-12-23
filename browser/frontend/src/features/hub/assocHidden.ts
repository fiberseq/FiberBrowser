/** The reads an association reads without: those hidden with Hide read in any of a dataset's panels (the hub's
 *  any-panel rule, selectionParity.hiddenReadsByDataset; merge audit 63 Codex r2 #5). Sent with every association
 *  request as ``hidden_reads`` and kept in its definition, so a kept run is matched to the hidden reads it was read
 *  without. */
import type { BrowserState } from '../../stores/browserStore';
import { hiddenReadsByDataset } from './selectionParity';

export function assocHiddenReads(s: Pick<BrowserState, 'panels' | 'datasets'>): Record<string, string[]> | undefined {
  const out = Object.fromEntries(Object.entries(hiddenReadsByDataset(s)).filter(([, ids]) => ids.length));
  return Object.keys(out).length ? out : undefined;
}

/** A run's hidden reads as an identity (sorted datasets, sorted ids; 'null': none). */
export function assocHiddenKey(hidden: Record<string, string[]> | undefined | null): string {
  const kept = Object.entries(hidden ?? {}).filter(([, ids]) => ids?.length).map(([d, ids]) => [d, [...new Set(ids)].sort()] as const)
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  return kept.length ? JSON.stringify(kept) : 'null';
}
