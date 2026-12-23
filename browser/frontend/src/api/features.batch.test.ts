/** /api/features/states takes at most 16 refs a request (services/feature_states.py MAX_FEATURES): more are batched
 * and the per-read states merged in request order ('.' where a batch does not know the read). */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fetchJson } from './sharedFetch';
import { FEATURE_STATES_BATCH, getFeatureStates } from './features';
import type { FeatureRef } from '../stores/featureStore';

vi.mock('./sharedFetch', () => ({ fetchJson: vi.fn() }));

const ref = (i: number): FeatureRef => ({ kind: 'fp-class', source: 'run1', id: `C${i % 6}`, datasetId: `ds${Math.floor(i / 6)}` } as unknown as FeatureRef);

describe('getFeatureStates batching', () => {
  beforeEach(() => { vi.mocked(fetchJson).mockReset(); });

  it('six classes across three datasets (18 refs): two requests of at most 16, states merged in request order', async () => {
    vi.mocked(fetchJson).mockImplementation(async (_url, init) => {
      const feats = JSON.parse(String((init as RequestInit).body)).features as Array<{ id: string; dataset_id?: string }>;
      if (feats.length > 16) throw new Error('API error 422: At most 16 features at a time');
      const first = feats[0].dataset_id === 'ds0';
      // r1 known to both batches; r2 only to the first, r3 only to the second
      const by: Record<string, Record<string, string>> = { ds0: { r1: feats.map((_, k) => (k % 2 ? '1' : '0')).join('') } };
      if (first) by.ds0.r2 = '1'.repeat(feats.length); else by.ds2 = { r3: '0'.repeat(feats.length) };
      return { features: feats.map(f => ({ id: f.id, dataset_id: f.dataset_id })), by_dataset: by };
    });
    const refs = Array.from({ length: 18 }, (_, i) => ref(i));
    const out = await getFeatureStates(refs);
    expect(FEATURE_STATES_BATCH).toBe(16);
    const sizes = vi.mocked(fetchJson).mock.calls.map(c => JSON.parse(String((c[1] as RequestInit).body)).features.length);
    expect(sizes).toEqual([16, 2]);
    expect(out.features.map(f => `${f.dataset_id}:${f.id}`)).toEqual(refs.map(r => `${r.datasetId}:${r.id}`));
    expect(out.by_dataset.ds0.r1).toBe('0101010101010101' + '01');
    expect(out.by_dataset.ds0.r2).toBe('1'.repeat(16) + '..');
    expect(out.by_dataset.ds2.r3).toBe('.'.repeat(16) + '00');
    for (const reads of Object.values(out.by_dataset)) for (const s of Object.values(reads)) expect(s).toHaveLength(18);
  });

  it('16 refs or fewer: one request, the answer as it came', async () => {
    const answer = { features: [], by_dataset: { ds0: { r1: '1' } } };
    vi.mocked(fetchJson).mockResolvedValue(answer);
    expect(await getFeatureStates([ref(0)])).toBe(answer);
    expect(fetchJson).toHaveBeenCalledTimes(1);
  });
});
