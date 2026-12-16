/** A session opened after "Order per panel" was chosen: its own setting, else (3.1.3 and older) the shared order. */
import { describe, expect, it } from 'vitest';
import { useBrowserStore } from '../stores/browserStore';
import { applyImportedState } from './session';

const open = (frontend: Record<string, unknown>) => applyImportedState({ datasets: [], overlays: [], has_fasta: false, frontend,
  viewport: { chrom: 'chr1', start: 1, end: 2 } });

describe('cluster order scope on session import', () => {
  it('a session without one opens with the shared order, not the setting left from before', () => {
    useBrowserStore.getState().setClusterOrderScope('per-panel');
    open({});
    expect(useBrowserStore.getState().clusterOrderScope).toBe('shared');
  });
  it('a session with one keeps it', () => {
    open({ clusterOrderScope: 'per-panel' });
    expect(useBrowserStore.getState().clusterOrderScope).toBe('per-panel');
  });
});
