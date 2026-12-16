import { describe, expect, it } from 'vitest';
import { autoRelaxDecision } from './minFootprintsAutoRelax';

describe('the auto-relax cutoff is a parameter (owner decision 5)', () => {
  const few = (hidden: number) => ({ kind: 'few' as const, hidden, datasetId: 'd', label: 'D' });
  it('relaxes at the given cutoff, and never at 0', () => {
    expect(autoRelaxDecision([few(4)])).toBeNull();
    expect(autoRelaxDecision([few(4)], 3)?.to).toBe('zero');
    expect(autoRelaxDecision([few(40)], 0)).toBeNull();
  });
});

describe('auto-relax origin and whole-view evidence (audit 63 B-M5)', () => {
  it('two panels of six uncalled reads count as twelve', () => {
    const u = (id: string) => ({ kind: 'uncalled' as const, hidden: 6, datasetId: id, label: id });
    expect(autoRelaxDecision([u('a'), u('b')])?.to).toBe('all');
  });
  it('dismissing the notice after the relax to 0 still allows the step to All reads', async () => {
    const { useBrowserStore } = await import('../stores/browserStore');
    const notice = { datasetId: 'd', label: 'D', hidden: 12 };
    useBrowserStore.setState({ minFootprints: 5, minFootprintsAuto: true, minFootprintsAutoRelaxed: false, minFootprintsNotice: null } as any);
    expect(useBrowserStore.getState().relaxDefaultMinFootprints(notice)).toBe(true);
    useBrowserStore.getState().dismissMinFootprintsNotice();
    expect(useBrowserStore.getState().relaxToAllReadsMinFootprints(notice)).toBe(true);
    expect(useBrowserStore.getState().minFootprints).toBe(-1);
    // a user's own 0 is not relaxed further
    useBrowserStore.getState().setMinFootprints(0);
    expect(useBrowserStore.getState().relaxToAllReadsMinFootprints(notice)).toBe(false);
  });
});

describe('a footprint-quality filter is not evidence of an uncalled file (audit 63 B-M4)', () => {
  it('detects Min footprint quality and enabled layer quality rules', async () => {
    const { footprintQualityActive } = await import('./minFootprintsAutoRelax');
    expect(footprintQualityActive(0, [])).toBe(false);
    expect(footprintQualityActive(200, [])).toBe(true);
    expect(footprintQualityActive(0, [{ qualityName: 'nq', minValue: 100 }])).toBe(true);
    expect(footprintQualityActive(0, [{ qualityName: 'nq', minValue: 100, enabled: false }])).toBe(false);
    expect(footprintQualityActive(0, [{ qualityName: 'nq', minValue: 0 }])).toBe(false);
    // The default colormap's FIRE aq rule gates MSPs, not footprints: an uncalled file still relaxes under it.
    expect(footprintQualityActive(0, [{ layer: 'fire', qualityName: 'aq', minValue: 230, enabled: true }])).toBe(false);
    expect(footprintQualityActive(0, [{ layer: 'nuc', qualityName: 'nq', minValue: 100 }])).toBe(true);
    expect(footprintQualityActive(0, [{ layer: '*', qualityName: 'nq', minValue: 100 }])).toBe(true);
  });
});

describe('graph panel relax state while read bindings load (audit 63 B-M3)', () => {
  it('pending until topology, bindings and reads are all in, in either order', async () => {
    const { graphRelaxKind, autoRelaxDecision } = await import('./minFootprintsAutoRelax');
    const base = { topologyLoading: false, bindingsPending: false, readsLoading: false, readsAsked: false, readsAnswered: false, readCount: 0 };
    // Topology first, bindings still loading (no reads asked yet): pending, so an uncalled linear panel can't relax.
    expect(graphRelaxKind({ ...base, bindingsPending: true })).toBe('pending');
    // Bindings first, topology still loading: pending.
    expect(graphRelaxKind({ ...base, topologyLoading: true })).toBe('pending');
    const linear = { kind: 'uncalled' as const, hidden: 40, datasetId: 'd', label: 'D' };
    expect(autoRelaxDecision([linear, { kind: graphRelaxKind({ ...base, bindingsPending: true }) }])).toBeNull();
    // All in: the graph draws eight-call reads, so the view keeps its threshold.
    expect(graphRelaxKind({ ...base, readsAsked: true, readsAnswered: true, readCount: 8 })).toBe('shown');
    expect(graphRelaxKind(base)).toBe('none');
  });
});

describe('an older session without the relax origin restores as the user own value (Codex r3 M13)', () => {
  it('minFootprintsAutoRelaxed is false when the save lacks it', async () => {
    const { deserializeSavedState } = await import('../stores/historySlice');
    const { useBrowserStore } = await import('../stores/browserStore');
    const saved = { ...(useBrowserStore.getState() as unknown as Record<string, unknown>), minFootprints: 0 } as Record<string, unknown>;
    delete saved.minFootprintsAutoRelaxed;
    const out = deserializeSavedState(saved as never) as Record<string, unknown>;
    expect(out.minFootprints).toBe(0);
    expect(out.minFootprintsAutoRelaxed).toBe(false);
  });
});

describe('the relax notice names the datasets it counts (Codex r3 L1)', () => {
  it('two datasets are named together; one dataset in two panels counts once', async () => {
    const { autoRelaxDecision } = await import('./minFootprintsAutoRelax');
    const two = autoRelaxDecision([{ kind: 'uncalled', hidden: 6, datasetId: 'a', label: 'A' }, { kind: 'uncalled', hidden: 6, datasetId: 'b', label: 'B' }]);
    expect(two).toMatchObject({ to: 'all', hidden: 12 });
    expect(two!.label).toContain('A') ; expect(two!.label).toContain('B');
    const same = autoRelaxDecision([{ kind: 'uncalled', hidden: 12, datasetId: 'a', label: 'A' }, { kind: 'uncalled', hidden: 12, datasetId: 'a', label: 'A' }]);
    expect(same).toMatchObject({ hidden: 12, label: 'A' });
    // One dataset at two loci (Codex r4 L1): different reads, counted together (6 + 6 crosses the cutoff of 10).
    const loci = autoRelaxDecision([{ kind: 'uncalled', hidden: 6, datasetId: 'a', label: 'A', scope: 'c:0-100' }, { kind: 'uncalled', hidden: 6, datasetId: 'a', label: 'A', scope: 'c:500-600' }]);
    expect(loci).toMatchObject({ to: 'all', hidden: 12, label: 'A' });
    // Overlapping loci of one dataset can hide the same reads: counted once (Codex r5 L1).
    const overlap = autoRelaxDecision([{ kind: 'uncalled', hidden: 6, datasetId: 'a', label: 'A', scope: 'c:0-1000' }, { kind: 'uncalled', hidden: 6, datasetId: 'a', label: 'A', scope: 'c:1-1001' }]);
    expect(overlap).toBeNull();
    // A panel bridging two others joins both, whatever the order (Codex r6 L1).
    const A = { kind: 'uncalled' as const, hidden: 4, datasetId: 'a', label: 'A', scope: 'c:0-100' };
    const B = { kind: 'uncalled' as const, hidden: 4, datasetId: 'a', label: 'A', scope: 'c:200-300' };
    const C = { kind: 'uncalled' as const, hidden: 8, datasetId: 'a', label: 'A', scope: 'c:50-250' };
    expect(autoRelaxDecision([A, B, C])).toBeNull();
    expect(autoRelaxDecision([C, A, B])).toBeNull();
  });
});
