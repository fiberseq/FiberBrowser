/** Audit 63 e9: a recent genome's genes notice is about the genome the page shows. Another genome loaded any other way
 *  (the genome menu) clears it, and Load genes never switches the browser back to the genome it left. */
import '../../../../features/testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';

const opened: Array<{ key: string; options: unknown }> = [];
const answers: unknown[] = [];
vi.mock('../../../../api/recentGenomes', () => ({
  openRecentGenome: vi.fn(async (key: string, options: unknown) => { opened.push({ key, options }); return answers.shift(); }),
  getRecentGenomes: vi.fn(async () => ({ pinned: [], max: 8, recent: [{ key: 'registry:hg38', kind: 'registry', genome_id: 'hg38',
    assembly: 'hg38', name: 'Human (hg38)', fasta: null, fasta_name: null, gtf: null, gtf_name: null, gtf_exists: false, exists: true,
    cached: true, last_used: 1, pinned: false }] })),
  clearRecentGenomes: vi.fn(), pinRecentGenome: vi.fn(), removeRecentGenome: vi.fn(), reorderPinnedGenomes: vi.fn(),
}));
vi.mock('../../../../utils/referenceNavigation', () => ({ showLoadedReference: vi.fn(async () => {}) }));
vi.mock('../../../../hooks/useAutoSave', () => ({ autoSaveNow: vi.fn() }));

import { useBrowserStore } from '../../../../stores/browserStore';
import { useRecentGenomesStore } from '../../../../stores/recentGenomesStore';
import { RecentGenomes } from './RecentGenomes';
import { showLoadedReference } from '../../../../utils/referenceNavigation';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const flush = async () => { await act(async () => { for (let i = 0; i < 8; i++) await new Promise(r => setTimeout(r, 0)); }); };

describe('the genes notice follows the page reference (audit 63 e9)', () => {
  it('another genome loaded elsewhere clears it; Load genes never reopens the old genome', async () => {
    useBrowserStore.getState().setCurrentGenome('hg19');
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => { root.render(<RecentGenomes />); });
    await flush();
    answers.push({ success: true, fasta_loaded: true, genome_id: 'hg38', gtf_loaded: false, gtf_error: 'Declined' });
    await act(async () => { await useRecentGenomesStore.getState().open('registry:hg38'); });
    await flush();
    expect(host.querySelector('[data-testid="recent-genomes-genes-notice"]')).not.toBeNull();
    const notice = useRecentGenomesStore.getState().genesNotice;

    // dm6 through the ordinary genome menu: the hg38 notice goes, and survives no refresh
    await act(async () => { useBrowserStore.getState().setCurrentGenome('dm6'); });
    await act(async () => { await useRecentGenomesStore.getState().refresh(); });
    await flush();
    expect(host.querySelector('[data-testid="recent-genomes-genes-notice"]')).toBeNull();

    // a stale notice (kept by a page that missed the change) is refused, not reopened
    const before = opened.length;
    useRecentGenomesStore.setState({ genesNotice: notice });
    await act(async () => { await useRecentGenomesStore.getState().loadGenes(); });
    expect(opened.length).toBe(before);
    expect(useBrowserStore.getState().currentGenome).toBe('dm6');
    expect(useRecentGenomesStore.getState().genesNotice).toBeNull();
    act(() => root.unmount());
    host.remove();
  });

  it('a notice from an open that finished after the user left its genome is not made', async () => {
    useBrowserStore.getState().setCurrentGenome('hg19');
    useRecentGenomesStore.setState({ genesNotice: null });
    // the hg38 open's reference load is slow: the user picks dm6 meanwhile
    vi.mocked(showLoadedReference).mockImplementationOnce(async () => { useBrowserStore.getState().setCurrentGenome('dm6'); });
    answers.push({ success: true, fasta_loaded: true, genome_id: 'hg38', gtf_loaded: false, gtf_error: 'Declined' });
    await act(async () => { await useRecentGenomesStore.getState().open('registry:hg38'); });
    expect(useBrowserStore.getState().currentGenome).toBe('dm6');
    expect(useRecentGenomesStore.getState().genesNotice).toBeNull();
    const before = opened.length;
    await act(async () => { await useRecentGenomesStore.getState().loadGenes(); });
    expect(opened.length).toBe(before);
  });
});
