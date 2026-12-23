/**
 * Merge audit 63 (Codex r1 #13): a session file and crash recovery bring back Min footprints' auto-relax cutoff
 * (3.1.4 minFootprintsAutoRelaxMin) and its origin flag (minFootprintsAutoRelaxed) as history does: the session's own,
 * never the open session's. An explicit 0 in the file never becomes an automatic one.
 */
import '../features/testSetup';
import { describe, expect, it } from 'vitest';
import { useBrowserStore } from '../stores/browserStore';
import { applyImportedState, SESSION_PRE_VIEWPORT_KEYS } from './session';

const open = (frontend: Record<string, unknown>) =>
  applyImportedState({ datasets: [], overlays: [], has_fasta: false, frontend, viewport: { chrom: 'chr2L', start: 1, end: 2 } });

describe('auto-relax cutoff and origin in a session file', () => {
  it('saves both fields', () => {
    const keys = new Set<string>(SESSION_PRE_VIEWPORT_KEYS as readonly string[]);
    expect(keys.has('minFootprintsAutoRelaxMin') && keys.has('minFootprintsAutoRelaxed')).toBe(true);
  });

  it("an explicit 0 in the file clears the open session's automatic origin; the cutoff is the file's", () => {
    useBrowserStore.setState({ minFootprints: 0, minFootprintsAutoRelaxed: true, minFootprintsAutoRelaxMin: 25 } as never);
    open({ minFootprints: 0, minFootprintsAutoRelaxed: false, minFootprintsAutoRelaxMin: 3 });
    const s = useBrowserStore.getState() as unknown as Record<string, unknown>;
    expect(s.minFootprintsAutoRelaxed).toBe(false);
    expect(s.minFootprintsAutoRelaxMin).toBe(3);
  });

  it('an older session (no fields): default cutoff, user-set origin', () => {
    useBrowserStore.setState({ minFootprints: 0, minFootprintsAutoRelaxed: true, minFootprintsAutoRelaxMin: 25 } as never);
    open({ minFootprints: 0 });
    const s = useBrowserStore.getState() as unknown as Record<string, unknown>;
    expect(s.minFootprintsAutoRelaxed).toBe(false);
    expect(s.minFootprintsAutoRelaxMin).toBe(10);
  });

  it('an automatic 0 the file records stays automatic', () => {
    open({ minFootprints: 0, minFootprintsAutoRelaxed: true, minFootprintsAutoRelaxMin: 4 });
    expect((useBrowserStore.getState() as unknown as Record<string, unknown>).minFootprintsAutoRelaxed).toBe(true);
  });
});
