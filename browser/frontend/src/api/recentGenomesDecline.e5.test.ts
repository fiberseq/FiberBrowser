/** Audit 63 e5 (g1 by-design check): declining a recent genome's oversized annotation after its sequence loaded opens
 *  the genome without its annotation, so the browser takes its assembly (never the previous genome's view over the new
 *  sequence, e.g. a capture FASTA export of old coordinates read from the new reference). */
import { describe, expect, it, vi } from 'vitest';

const answers: unknown[] = [];
vi.mock('./sharedFetch', () => ({ fetchJson: vi.fn(async () => answers.shift()) }));
vi.mock('../stores/genomeDownloadStore', () => ({
  trackGenomeRequest: (_id: unknown, _k: unknown, run: (t: string) => unknown) => run('t'),
  withDownloadToken: (u: string) => u,
}));
vi.mock('../utils/downloadSize', () => ({ confirmLargeDownload: vi.fn(() => false) }));

import { openRecentGenome } from './recentGenomes';

describe('declining a recent genome annotation (audit 63 e5)', () => {
  it('a loaded sequence is an open genome without annotation', async () => {
    answers.push({ success: true, needs_confirmation: true, download: { bytes: 9e9 }, fasta_loaded: true, genome_id: 'hg38', name: 'hg38' });
    const res = await openRecentGenome('registry:hg38');
    expect(res).toMatchObject({ success: true, genome_id: 'hg38', gtf_loaded: false });
    expect(res.gtf_error).toMatch(/Not downloaded/);
  });

  it('a sequence not loaded stays a failure', async () => {
    answers.push({ success: false, needs_confirmation: true, download: { bytes: 9e9 }, fasta_loaded: false, name: 'hg38' });
    expect((await openRecentGenome('registry:hg38')).success).toBe(false);
  });
});
