/** Quantify a window and Plots' metaprofile sources read feature families from one module (hub/familySources). */
import { describe, expect, it, vi } from 'vitest';

vi.mock('../../api/features', async orig => ({ ...(await orig<typeof import('../../api/features')>()),
  getFeatureStates: vi.fn(async () => ({ by_dataset: { ds: { r0: '1', r1: '0', r2: '.' } } })) }));

import * as shared from '../hub/familySources';
import * as wq from './sources';
import { PLOT_FAMILY_KINDS } from '../plots/useFamilySources';
import { GEO_TYPE_ID } from '../nucleosomes/geoHub';
import { listMeasures, unitKey, type LoadContext } from './measures';

describe('one registry for families and NFRs', () => {
  it('the same kinds, ids and geometry type in both features', () => {
    expect(wq.FAMILY_KINDS).toBe(shared.FAMILY_KINDS);
    expect(wq.familyMeasureId).toBe(shared.familyMeasureId);
    for (const k of PLOT_FAMILY_KINDS) expect(shared.FAMILY_KINDS).toContain(k);
    expect(shared.FAMILY_KINDS.find(k => k.source === 'nuc-geometries')!.typeIds).toEqual([GEO_TYPE_ID]);
  });
  it('Quantify\'s picker lists every shared kind as a source, with its step when there are none', () => {
    const ctx = { state: { datasets: [] }, view: { chrom: 'chr1', start: 0, end: 1000, genome: null }, bounds: { from: 0, to: 1000 },
      allReads: { panels: [] }, clusters: null, extras: {} } as never;
    const ids = listMeasures(ctx).map(x => x.source.id);
    for (const k of shared.FAMILY_KINDS) expect(ids).toContain(k.source);
    const nfr = wq.familyMeasures(ctx, shared.FAMILY_KINDS.find(k => k.source === 'nfr-families')!)[0];
    expect(nfr.available).toMatchObject({ step: { prereq: 'nfr' } });
  });
  it('shares come from the shared membership rule (member, scored, not scored)', async () => {
    const hit = { setId: 's', hitId: 'h', start: 0, end: 10, chrom: 'chr1', hasStates: true, refs: [] } as never;
    const spy = vi.spyOn(shared, 'familyHits').mockReturnValue([hit]);
    vi.spyOn(shared, 'loadFamilyMembership').mockResolvedValue(new Map([[shared.familyMeasureId(hit), {
      id: 'fam:s|h', label: 'h', span: [0, 10] as [number, number], chrom: 'chr1', members: { ds: new Set(['r0']) }, evaluated: { ds: new Set(['r0', 'r1']) } }]]));
    const kind = shared.FAMILY_KINDS[0];
    // The run's evaluated reads ('run'): the membership rule itself.
    const d = await wq.loadFamilies([{ id: 'fam:s|h' } as never], { state: {}, view: { chrom: 'chr1', start: 0, end: 1000 }, familyReads: 'run' } as unknown as LoadContext, kind);
    const units = d['fam:s|h'].units!;
    expect(units.get(unitKey('ds', 'r0'))!.slice(0, 2)).toEqual([1, 1]);
    expect(units.get(unitKey('ds', 'r1'))!.slice(0, 2)).toEqual([0, 1]);
    expect(units.has(unitKey('ds', 'r2'))).toBe(false);
    spy.mockRestore();
  });
  it("Run asks the run's whole population from the server; Current the view's (merge audit 63 Codex r1 #3)", async () => {
    vi.restoreAllMocks();       // (earlier tests leave loadFamilyMembership spied)
    const api = await import('../../api/features');
    const hit = { setId: 's', hitId: 'h', typeId: 'footprint-family', start: 0, end: 10, chrom: 'chr1', hasStates: true, refs: [] } as never;
    vi.mocked(api.getFeatureStates).mockClear();
    await shared.loadFamilyMembership([hit], 'run');
    expect(vi.mocked(api.getFeatureStates).mock.calls.at(-1)?.[1]).toBe('run');
    await shared.loadFamilyMembership([hit]);
    expect(vi.mocked(api.getFeatureStates).mock.calls.at(-1)?.[1]).toBe('current');
    const spy = vi.spyOn(shared, 'familyHits').mockReturnValue([hit]);
    const load = vi.spyOn(shared, 'loadFamilyMembership').mockResolvedValue(new Map());
    await wq.loadFamilies([{ id: 'fam:s|h' } as never], { state: {}, view: { chrom: 'chr1', start: 0, end: 1000 }, familyReads: 'run' } as unknown as LoadContext, shared.FAMILY_KINDS[0]);
    expect(load.mock.calls.at(-1)?.[1]).toBe('run');
    spy.mockRestore(); load.mockRestore();
  });
  it('by default a share is over the evaluated reads the view shows now (owner decision 6, audit 63 B-M6)', async () => {
    const hit = { setId: 's', hitId: 'h', start: 0, end: 10, chrom: 'chr1', hasStates: true, refs: [] } as never;
    const spy = vi.spyOn(shared, 'familyHits').mockReturnValue([hit]);
    vi.spyOn(shared, 'loadFamilyMembership').mockResolvedValue(new Map([[shared.familyMeasureId(hit), {
      id: 'fam:s|h', label: 'h', span: [0, 10] as [number, number], chrom: 'chr1', members: { ds: new Set(['r0', 'r3']) },
      evaluated: { ds: new Set(['r0', 'r1', 'r2', 'r3']) } }]]));
    const { clearProfileReadPool } = await import('../../utils/profileReadPool');
    const { setProfileReadPool } = await import('./testPool');
    // The panel now shows r0 and r1 only (tighter filters): r3, a member, is out of the share.
    setProfileReadPool('p1', { reads: [{ id: 'r0' }, { id: 'r1' }] as never, chrom: 'chr1', start: 0, end: 1000, resolution: 100 });
    try {
      const d = await wq.loadFamilies([{ id: 'fam:s|h' } as never], { state: {}, view: { chrom: 'chr1', start: 0, end: 1000 },
        allReads: { panels: [{ key: 'p1', datasetId: 'ds', label: 'DS' }] } } as unknown as LoadContext, shared.FAMILY_KINDS[0]);
      const units = d['fam:s|h'].units!;
      expect([...units.keys()].sort()).toEqual([unitKey('ds', 'r0'), unitKey('ds', 'r1')].sort());
      expect(d['fam:s|h'].sampled).toEqual({ ds: { used: 2 } });
      // Fit mode draws only r0 of the pool (Codex r4 H6): the share is over the drawn reads, r1 out.
      const { useBrowserStore } = await import('../../stores/browserStore');
      const before = useBrowserStore.getState().activeReadIds;
      useBrowserStore.setState({ activeReadIds: { ...before, p1: ['r0'] } });
      try {
        const e = await wq.loadFamilies([{ id: 'fam:s|h' } as never], { state: {}, view: { chrom: 'chr1', start: 0, end: 1000 },
          allReads: { panels: [{ key: 'p1', datasetId: 'ds', label: 'DS' }] } } as unknown as LoadContext, shared.FAMILY_KINDS[0]);
        expect([...e['fam:s|h'].units!.keys()]).toEqual([unitKey('ds', 'r0')]);
        // A drawn read outside the curve pool (pinned, or a display cap above the pool's) counts (Codex r5 H4).
        useBrowserStore.setState({ activeReadIds: { ...before, p1: ['r0', 'r3'] } });
        const f = await wq.loadFamilies([{ id: 'fam:s|h' } as never], { state: {}, view: { chrom: 'chr1', start: 0, end: 1000 },
          allReads: { panels: [{ key: 'p1', datasetId: 'ds', label: 'DS' }] } } as unknown as LoadContext, shared.FAMILY_KINDS[0]);
        expect([...f['fam:s|h'].units!.keys()].sort()).toEqual([unitKey('ds', 'r0'), unitKey('ds', 'r3')].sort());
        // Drawn-set signatures keep id boundaries and tell unknown from empty (Codex r5 L2).
        const { drawnReadsSignature } = await import('./sources');
        const sig = (ids?: string[]) => { useBrowserStore.setState({ activeReadIds: ids ? { p1: ids } : {} }); return drawnReadsSignature(['p1']); };
        expect(sig(['a', 'bc'])).not.toBe(sig(['ab', 'c']));
        expect(sig([])).not.toBe(sig(undefined));
      } finally {
        useBrowserStore.setState({ activeReadIds: before });
      }
    } finally {
      clearProfileReadPool('p1');
      spy.mockRestore();
    }
  });
});

describe('a profile pool drawn under another read policy is not used (audit 63 C-16)', () => {
  it('currentReadIds falls back to a fresh sample when the pool policy differs', async () => {
    const { setProfileReadPool, clearProfileReadPool } = await import('../../utils/profileReadPool');
    const { useBrowserStore } = await import('../../stores/browserStore');
    const { readPolicyKeyOf } = await import('../../utils/readPolicyKey');
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(JSON.stringify({ reads: [{ id: 'fresh' }] }), { status: 200 }));
    useBrowserStore.setState({ minFootprints: 5 });
    const ctx = { state: { datasets: [] }, view: { chrom: 'chr1', start: 0, end: 1000 }, readCap: 10, seed: 1,
      allReads: { panels: [{ key: 'p1', datasetId: 'ds', label: 'DS' }] } } as unknown as LoadContext;
    try {
      setProfileReadPool('p1', { reads: [{ id: 'pooled' }] as never, chrom: 'chr1', start: 0, end: 1000, resolution: 100, policy: readPolicyKeyOf(useBrowserStore.getState()) });
      expect([...(await wq.currentReadIds(ctx)).get('ds')!]).toContain('pooled');
      useBrowserStore.setState({ minFootprints: 0 });                       // the filters changed; the pool did not
      const ids = (await wq.currentReadIds(ctx)).get('ds')!;
      expect(ids.has('pooled')).toBe(false);
      expect(ids.has('fresh')).toBe(true);
    } finally {
      clearProfileReadPool('p1');
      fetchSpy.mockRestore();
    }
  });
});

describe('Hide read leaves family shares (audit 63 C-15)', () => {
  it('a hidden member is out of the share in run mode', async () => {
    const hit = { setId: 's', hitId: 'h', start: 0, end: 10, chrom: 'chr1', hasStates: true, refs: [] } as never;
    const spy = vi.spyOn(shared, 'familyHits').mockReturnValue([hit]);
    vi.spyOn(shared, 'loadFamilyMembership').mockResolvedValue(new Map([[shared.familyMeasureId(hit), {
      id: 'fam:s|h', label: 'h', span: [0, 10] as [number, number], chrom: 'chr1', members: { ds: new Set(['r0']) }, evaluated: { ds: new Set(['r0', 'r1']) } }]]));
    const { useReadActionsStore } = await import('../../stores/readActionsStore');
    const prev = useReadActionsStore.getState().excludedReadIds;
    useReadActionsStore.setState({ excludedReadIds: { p1: new Set(['r0']) } });
    try {
      const d = await wq.loadFamilies([{ id: 'fam:s|h' } as never], { state: {}, view: { chrom: 'chr1', start: 0, end: 1000 }, familyReads: 'run',
        allReads: { panels: [{ key: 'p1', datasetId: 'ds', label: 'DS' }] } } as unknown as LoadContext, shared.FAMILY_KINDS[0]);
      expect([...d['fam:s|h'].units!.keys()]).toEqual([unitKey('ds', 'r1')]);
    } finally {
      useReadActionsStore.setState({ excludedReadIds: prev });
      spy.mockRestore();
    }
  });
});

describe('fresh Quantify panel membership (audit 63 B-H9)', () => {
  it('a read hidden in one of two panels stays; one hidden in its only panel goes', async () => {
    const { useReadActionsStore } = await import('../../stores/readActionsStore');
    const prev = useReadActionsStore.getState().excludedReadIds;
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(JSON.stringify({ reads: [{ id: 'a' }, { id: 'b' }] }), { status: 200 }));
    const ctx = (panels: Array<{ key: string }>) => ({ state: { datasets: [] }, view: { chrom: 'chr9', start: 0, end: 777 }, readCap: 10, seed: 1,
      allReads: { panels: panels.map(p => ({ ...p, datasetId: 'D', label: 'D' })) } }) as unknown as LoadContext;
    try {
      useReadActionsStore.setState({ excludedReadIds: { A: new Set(['a']) } });
      expect([...(await wq.currentReadIds(ctx([{ key: 'A' }]))).get('D')!].sort()).toEqual(['b']);
      expect([...(await wq.currentReadIds(ctx([{ key: 'A' }, { key: 'B' }]))).get('D')!].sort()).toEqual(['a', 'b']);
    } finally {
      useReadActionsStore.setState({ excludedReadIds: prev });
      fetchSpy.mockRestore();
    }
  });

  it('strand and read-filter panels are sampled with their own membership; the dataset is the union', async () => {
    const urls: URLSearchParams[] = [];
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const q = new URL(String(input), 'http://x').searchParams;
      urls.push(q);
      const reads = q.get('strand') === 'CT' ? [{ id: 'ct1' }, { id: 'ct2' }]
        : q.get('filter_ids') ? q.get('filter_ids')!.split(',').map(id => ({ id })).concat([{ id: 'stray' }])
          : [{ id: 'any' }];
      return new Response(JSON.stringify({ reads }), { status: 200 });
    });
    const state = { datasets: [], panels: [{ stateKey: 'A', datasetId: 'D', strand: 'CT' }, { stateKey: 'B', datasetId: 'D' }],
      filteredReadIds: { B: new Set(['f1', 'f2']) } };
    const ctx = { state, view: { chrom: 'chr9', start: 0, end: 777 }, readCap: 10, seed: 1,
      allReads: { panels: [{ key: 'A', datasetId: 'D', label: 'D' }, { key: 'B', datasetId: 'D', label: 'D' }] } } as unknown as LoadContext;
    try {
      expect([...(await wq.currentReadIds(ctx)).get('D')!].sort()).toEqual(['ct1', 'ct2', 'f1', 'f2']);
      expect(urls.map(u => u.get('strand'))).toContain('CT');
      expect(urls.map(u => u.get('filter_ids'))).toContain('f1,f2');
    } finally {
      fetchSpy.mockRestore();
    }
  });

  it('a saved filter is taken whole before the cap; hidden reads are asked for on top of the cap (Codex r8 H3)', async () => {
    const { useReadActionsStore } = await import('../../stores/readActionsStore');
    const prev = useReadActionsStore.getState().excludedReadIds;
    const urls: URLSearchParams[] = [];
    const all = Array.from({ length: 30 }, (_, i) => ({ id: `r${i}` }));
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
      const q = new URL(String(input), 'http://x').searchParams;
      urls.push(q);
      const want = q.get('filter_ids')?.split(',');
      const n = Number(q.get('max_reads'));
      const reads = want ? all.filter(r => want.includes(r.id)) : all.slice(0, n || all.length);
      return new Response(JSON.stringify({ reads }), { status: 200 });
    });
    const ctx = (state: object) => ({ state: { datasets: [], ...state }, view: { chrom: 'chr9', start: 0, end: 777 }, readCap: 5, seed: 3,
      allReads: { panels: [{ key: 'A', datasetId: 'D', label: 'D' }] } }) as unknown as LoadContext;
    try {
      // the first five sampled reads hidden: five others, not none
      useReadActionsStore.setState({ excludedReadIds: { A: new Set(['r0', 'r1', 'r2', 'r3', 'r4']) } });
      const got = [...(await wq.currentReadIds(ctx({}))).get('D')!];
      expect(got).toHaveLength(5);
      expect(got.some(id => ['r0', 'r1', 'r2', 'r3', 'r4'].includes(id))).toBe(false);
      expect(urls.at(-1)!.get('max_reads')).toBe('10');
      // a saved filter of twelve reads: uncapped request, one seeded cap after
      useReadActionsStore.setState({ excludedReadIds: {} });
      const twelve = new Set(all.slice(10, 22).map(r => r.id));
      const scoped = [...(await wq.currentReadIds(ctx({ filteredReadIds: { A: twelve } }))).get('D')!];
      expect(urls.at(-1)!.get('max_reads')).toBe('0');
      expect(scoped).toHaveLength(5);
      expect(scoped.every(id => twelve.has(id))).toBe(true);
    } finally {
      useReadActionsStore.setState({ excludedReadIds: prev });
      fetchSpy.mockRestore();
    }
  });

  it('a split panel samples its frozen reads within its read filter; the load key follows them (Codex r8 H2, H4)', async () => {
    const { useSplitPanelStore } = await import('../../stores/splitPanelStore');
    const prev = useSplitPanelStore.getState().reads;
    const state = { datasets: [], panels: [{ stateKey: 'A', datasetId: 'D', readSubset: { rule: {} } }], filteredReadIds: {} };
    try {
      useSplitPanelStore.setState({ reads: { A: { state: 'frozen', ids: new Set(['c1', 'c2']) } } as never });
      const scopes = wq.panelScopes({ state, allReads: { panels: [{ key: 'A', datasetId: 'D', label: 'D' }] } } as never, 'D');
      expect([...scopes[0].filter!].sort()).toEqual(['c1', 'c2']);
      const k1 = wq.panelScopesKey({}, '[]', ['A'], useSplitPanelStore.getState().reads as never);
      const k2 = wq.panelScopesKey({ A: new Set(['c1']) }, '[]', ['A'], useSplitPanelStore.getState().reads as never);
      const k3 = wq.panelScopesKey({}, '[["A","CT"]]', ['A'], useSplitPanelStore.getState().reads as never);
      expect(new Set([k1, k2, k3]).size).toBe(3);
    } finally {
      useSplitPanelStore.setState({ reads: prev });
    }
  });

  it('a split panel away with Show all reads here takes its read filter alone (Codex r9 H4)', async () => {
    const { useSplitPanelStore } = await import('../../stores/splitPanelStore');
    const prev = useSplitPanelStore.getState().reads;
    const panel = { stateKey: 'A', datasetId: 'D', readSubset: { rule: {}, showAllAway: true, locus: { chrom: 'chrT', start: 2000, end: 3000 } } };
    try {
      useSplitPanelStore.setState({ reads: { A: { state: 'frozen', ids: new Set(['c1']) } } as never });
      const at = (start: number) => wq.panelScopes({ state: { panels: [panel], filteredReadIds: {} },
        allReads: { chrom: 'chrT', start, end: start + 100, panels: [{ key: 'A', datasetId: 'D', label: 'D' }] } } as never, 'D')[0].filter;
      expect([...at(2500)!]).toEqual(['c1']);
      expect(at(9000)).toBeNull();
    } finally {
      useSplitPanelStore.setState({ reads: prev });
    }
  });

  it('large saved filters sharing a prefix register as different read sets (Codex r9 H3)', async () => {
    const posted: string[][] = [];
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes('/api/read_sets')) {
        posted.push(JSON.parse(String(init?.body)).ids);
        return new Response(JSON.stringify({ set_id: `s${posted.length}` }), { status: 200 });
      }
      return new Response(JSON.stringify({ reads: [] }), { status: 200 });
    });
    const shared = Array.from({ length: 1500 }, (_, i) => `m84046_240619_124816_s1/${100000 + i}/ccs`);
    const run = (tail: string) => wq.currentReadIds({ state: { datasets: [], filteredReadIds: { A: new Set([...shared, tail]) } },
      view: { chrom: 'chr9', start: 0, end: 777 }, readCap: 5, seed: 1,
      allReads: { panels: [{ key: 'A', datasetId: 'D', label: 'D' }] } } as unknown as LoadContext);
    try {
      await run('zz-one/ccs');
      await run('zz-two/ccs');
      expect(posted).toHaveLength(2);
      expect(posted[0]).not.toEqual(posted[1]);
    } finally {
      fetchSpy.mockRestore();
    }
  });

  it('caps a union of scopes by the seeded order both twins share', async () => {
    const { seededRank } = await import('./sources');
    // (meta_locus_numbers._seeded_rank gives the same numbers)
    expect(seededRank(7, 'a')).toBe(1899170701);
    expect(seededRank(7, 'read/1')).toBe(1283492670);
    expect(seededRank(42, 'm64011_190830_220126/1/ccs')).toBe(1888228458);
  });
});
