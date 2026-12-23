/** Merge audit 63 Codex 32 r3 #3: all four Variants requests send hidden_read_ids. */
import { expect, it, vi } from 'vitest';
import { fetchJson } from '../../api/sharedFetch';
import { DEFAULT_SNP_PARAMS, groupByAlleles, scanSnps, svLinkage, svsInView } from './api';
vi.mock('../../api/sharedFetch', async original => ({ ...await original<any>(), fetchJson: vi.fn(async () => ({})) }));

it('scan, grouping, SV list and linkage carry the hidden reads', async () => {
  const t = { datasetId: 'd', chrom: 'chr1', start: 0, end: 100, hiddenReadIds: ['r1'] };
  await scanSnps(t, DEFAULT_SNP_PARAMS, false);
  await groupByAlleles(t, DEFAULT_SNP_PARAMS, false, { source: 'snps', snps: [] } as never);
  await svsInView(t, 50, false);
  await svLinkage(t, DEFAULT_SNP_PARAMS, false, { t: 'I', ref: 10, len: 60 });
  const bodies = vi.mocked(fetchJson).mock.calls.map(c => JSON.parse(String((c[1] as RequestInit).body)));
  expect(bodies).toHaveLength(4);
  for (const b of bodies) expect(b.hidden_read_ids).toEqual(['r1']);
});
