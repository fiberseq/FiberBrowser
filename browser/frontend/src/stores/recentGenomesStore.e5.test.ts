/** Audit 63 e5: a recent genome whose sequence the server committed is the browser's genome, also when its annotation
 *  then failed or was cancelled (the browser never keeps the previous genome over the new sequence). */
import { describe, expect, it, vi } from 'vitest';

const opened: unknown[] = [];
vi.mock('../api/recentGenomes', () => ({
  openRecentGenome: vi.fn(async () => opened.shift()),
  getRecentGenomes: vi.fn(async () => ({ pinned: [], recent: [], max: 8 })),
  clearRecentGenomes: vi.fn(), pinRecentGenome: vi.fn(), removeRecentGenome: vi.fn(), reorderPinnedGenomes: vi.fn(),
}));
vi.mock('../utils/referenceNavigation', () => ({ showLoadedReference: vi.fn(async () => {}) }));
vi.mock('../hooks/useAutoSave', () => ({ autoSaveNow: vi.fn() }));
vi.mock('./genomeCheckStore', () => ({ useGenomeCheckStore: { getState: () => ({ refresh: vi.fn() }) } }));

import { useBrowserStore } from './browserStore';
import { useRecentGenomesStore } from './recentGenomesStore';

describe('recent genome open (audit 63 e5)', () => {
  it('an annotation declined after the sequence loaded: the genome is the browser\'s, with the reason shown', async () => {
    useBrowserStore.getState().setCurrentGenome('hg19');
    opened.push({ success: true, fasta_loaded: true, genome_id: 'hg38', gtf_loaded: false, gtf_error: 'Not downloaded: over the download warning size' });
    const r = await useRecentGenomesStore.getState().open('registry:hg38');
    expect(r.success).toBe(true);
    expect(useBrowserStore.getState().currentGenome).toBe('hg38');
    expect(useRecentGenomesStore.getState().genesNotice).toMatchObject({ genome: 'hg38', reason: expect.stringMatching(/Not downloaded/) });
  });

  it('a failed annotation after the sequence was committed still moves the browser to that genome', async () => {
    useBrowserStore.getState().setCurrentGenome('hg19');
    opened.push({ success: false, fasta_loaded: true, genome_id: 'hg38', error: 'annotation failed' });
    const r = await useRecentGenomesStore.getState().open('registry:hg38');
    expect(r.success).toBe(false);
    expect(useBrowserStore.getState().currentGenome).toBe('hg38');
  });

  it('a failure that changed nothing leaves the browser on its genome', async () => {
    useBrowserStore.getState().setCurrentGenome('hg19');
    opened.push({ success: false, fasta_loaded: false, error: 'Cancelled: nothing was changed' });
    await useRecentGenomesStore.getState().open('registry:hg38');
    expect(useBrowserStore.getState().currentGenome).toBe('hg19');
  });
});
