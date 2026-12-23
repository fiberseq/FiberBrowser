/**
 * Δ and q in the Find tables (HUB_32 P5): one Differential request per non-reference dataset, Δ = share(dataset) −
 * share(reference), cached by run id; nothing with fewer than two datasets.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { clearFindDeltaQCache, computeFindDeltaQ, deltaQBody, type FindFeature } from './findDeltaQ';

const F: FindFeature[] = [
  { key: 'runA|class_003', label: 'Class 3', kind: 'fp.class', chrom: 'chrS', start: 100, end: 140,
    refs: [{ kind: 'fp-class', source: 'runA', id: 'class_003', datasetId: 'dsA' }, { kind: 'fp-class', source: 'runA', id: 'class_003', datasetId: 'dsB' }] as never },
  { key: 'runA|class_011', label: 'Class 11', kind: 'fp.class', chrom: 'chrS', start: 300, end: 330,
    refs: [{ kind: 'fp-class', source: 'runA', id: 'class_011', datasetId: 'dsA' }] as never },
];
const row = (key: string, fracA: number, fracB: number, q: number) => ({ key, label: key, kind: null, chrom: 'chrS', start: 0, end: 1, kA: 0, nA: 50, kB: 0, nB: 50,
  fracA, fracB, delta: fracA - fracB, deltaLo: null, deltaHi: null, log2or: null, log2orLo: null, log2orHi: null, p: q, q, strata: null, testable: true, reason: null });

beforeEach(() => clearFindDeltaQCache());

describe('Find tables: Δ and q from the Differential engine', () => {
  it('sends each feature with its per-dataset refs, A = the dataset, B = the reference', () => {
    const body = deltaQBody(F, 'dsB', 'dsA', { dsA: 'Embryo 2-4 h', dsB: 'Embryo 6-8 h' });
    expect(body.groups).toEqual({ A: { label: 'Embryo 6-8 h', datasets: ['dsB'] }, B: { label: 'Embryo 2-4 h', datasets: ['dsA'] } });
    expect(body.features[0].refs).toEqual([{ kind: 'fp-class', source: 'runA', id: 'class_003', dataset_id: 'dsA' }, { kind: 'fp-class', source: 'runA', id: 'class_003', dataset_id: 'dsB' }]);
    expect(body).toMatchObject({ test: 'fisher', density_match: false, replicate_aware: false, min_reads: 5 });
  });

  it('one request per non-reference dataset; Δ per dataset; cached by run id; a new run computes again', async () => {
    const post = vi.fn(async (body: any) => ({ rows: F.map(f => row(f.key, body.groups.A.datasets[0] === 'dsB' ? 0.6 : 0.3, 0.4, 0.01)) }));
    const r = await computeFindDeltaQ('run1', F, ['dsA', 'dsB', 'dsC'], {}, {}, post)!;
    expect(post).toHaveBeenCalledTimes(2);
    expect(r.reference).toBe('dsA');
    expect(r.datasets).toEqual(['dsB', 'dsC']);
    expect(r.byFeature['runA|class_003'].dsB.delta).toBeCloseTo(0.2, 12);
    expect(r.byFeature['runA|class_003'].dsC.delta).toBeCloseTo(-0.1, 12);
    await computeFindDeltaQ('run1', F, ['dsA', 'dsB', 'dsC'], {}, {}, post);
    expect(post).toHaveBeenCalledTimes(2);
    await computeFindDeltaQ('run2', F, ['dsA', 'dsB', 'dsC'], {}, {}, post);
    expect(post).toHaveBeenCalledTimes(4);
  });

  it('fewer than two datasets, no features or no run: nothing computed', () => {
    const post = vi.fn();
    expect(computeFindDeltaQ('run1', F, ['dsA'], {}, {}, post)).toBeNull();
    expect(computeFindDeltaQ('run1', [], ['dsA', 'dsB'], {}, {}, post)).toBeNull();
    expect(computeFindDeltaQ('', F, ['dsA', 'dsB'], {}, {}, post)).toBeNull();
    expect(post).not.toHaveBeenCalled();
  });

  it('a failed request is not cached (the next view asks again)', async () => {
    const post = vi.fn().mockRejectedValueOnce(new Error('boom')).mockResolvedValue({ rows: [] });
    await expect(computeFindDeltaQ('run1', F, ['dsA', 'dsB'], {}, {}, post)!).rejects.toThrow('boom');
    await computeFindDeltaQ('run1', F, ['dsA', 'dsB'], {}, {}, post);
    expect(post).toHaveBeenCalledTimes(2);
  });

  it('a change of membership (tier, assignments: a new revision) computes again: +0.8 then −0.8, not the cached +0.8', async () => {
    let delta = 0.8;
    const post = vi.fn(async () => ({ rows: F.map(f => row(f.key, 0.5 + delta / 2, 0.5 - delta / 2, 0.01)) }));
    const a = await computeFindDeltaQ('run1', F, ['dsA', 'dsB'], {}, { revision: 'job1:0:1' }, post)!;
    expect(a.byFeature['runA|class_003'].dsB.delta).toBeCloseTo(0.8, 12);
    delta = -0.8;   // the membership tier changed on the server: the same class keys and run id, a new catalog revision
    const b = await computeFindDeltaQ('run1', F, ['dsA', 'dsB'], {}, { revision: 'job1:0:2' }, post)!;
    expect(post).toHaveBeenCalledTimes(2);
    expect(b.byFeature['runA|class_003'].dsB.delta).toBeCloseTo(-0.8, 12);
    // The superseded revision is dropped from the cache: going back asks again.
    await computeFindDeltaQ('run1', F, ['dsA', 'dsB'], {}, { revision: 'job1:0:1' }, post);
    expect(post).toHaveBeenCalledTimes(3);
  });

  it('the request identity is the full feature definitions: changed refs or bounds under the same key compute again', async () => {
    const post = vi.fn(async () => ({ rows: [] }));
    await computeFindDeltaQ('run1', F, ['dsA', 'dsB'], {}, {}, post);
    await computeFindDeltaQ('run1', F.map(f => ({ ...f })), ['dsA', 'dsB'], {}, {}, post);
    expect(post).toHaveBeenCalledTimes(1);
    await computeFindDeltaQ('run1', [{ ...F[0], end: 150 }, F[1]], ['dsA', 'dsB'], {}, {}, post);
    expect(post).toHaveBeenCalledTimes(2);
    await computeFindDeltaQ('run1', [F[0], { ...F[1], refs: [...F[1].refs, { kind: 'fp-class', source: 'runA', id: 'class_011', datasetId: 'dsB' } as never] }], ['dsA', 'dsB'], {}, {}, post);
    expect(post).toHaveBeenCalledTimes(3);
  });
});

describe('Codex audit 63 G5 #18: per-feature pairs (Variants Find)', () => {
  it('a graph-ruled first dataset is never in a pair: B is compared against A, the first dataset the feature reads', async () => {
    const { computeFindDeltaQ } = await import('./findDeltaQ');
    const bodies: Array<{ groups: { A: { datasets: string[] }; B: { datasets: string[] } }; features: Array<{ key: string }> }> = [];
    const post = async (body: unknown) => {
      bodies.push(body as never);
      const b = body as { features: Array<{ key: string }> };
      return { rows: b.features.map(f => ({ key: f.key, delta: 0.2, deltaLo: 0.1, deltaHi: 0.3, q: 0.01, fracA: 0.5, fracB: 0.3, nA: 10, nB: 10, testable: true, reason: null })) } as never;
    };
    const feature = { key: 'k', label: 'k', kind: 'var.sv', chrom: 'chr1', start: 1, end: 2,
      refs: [{ kind: 'sv', source: 'browser:variants-find', id: 'k', hubHit: { datasets: ['A', 'B'] } }] } as never;
    const res = await computeFindDeltaQ('run-g5-18', [feature], ['G', 'A', 'B'], {}, { perFeatureDatasets: true }, post)!;
    expect(bodies.map(b => [b.groups.A.datasets[0], b.groups.B.datasets[0]])).toEqual([['B', 'A']]);
    expect(res.byFeature.k.B).toMatchObject({ delta: 0.2, against: 'A' });
    expect(res.byFeature.k.A).toBeUndefined();
  });
});
