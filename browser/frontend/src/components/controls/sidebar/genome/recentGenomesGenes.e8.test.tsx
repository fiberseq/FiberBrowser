/** Audit 63 e8 (owner decision): a recent genome opened without its genes (a declined oversized annotation) says
 *  plainly that the browser switched to it and that its genes are not loaded, with Load genes, one click, which
 *  fetches them (the click confirms the large download). */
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

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const flush = async () => { await act(async () => { for (let i = 0; i < 8; i++) await new Promise(r => setTimeout(r, 0)); }); };

describe('a recent genome opened without its genes (audit 63 e8)', () => {
  it('says the switch and the missing genes, and Load genes loads them in one click', async () => {
    useBrowserStore.getState().setCurrentGenome('hg19');
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => { root.render(<RecentGenomes />); });
    await flush();
    answers.push({ success: true, fasta_loaded: true, genome_id: 'hg38', gtf_loaded: false,
      gtf_error: 'Not downloaded: over the download warning size' });
    await act(async () => { await useRecentGenomesStore.getState().open('registry:hg38'); });
    await flush();
    expect(useBrowserStore.getState().currentGenome).toBe('hg38');
    const notice = host.querySelector('[data-testid="recent-genomes-genes-notice"]')!;
    expect(notice.textContent).toContain('Switched to hg38.');
    expect(notice.textContent).toContain('its genes are not loaded (Not downloaded: over the download warning size)');
    expect(host.querySelector('[role="alert"]')).toBeNull();      // said once, not also as an error

    answers.push({ success: true, fasta_loaded: true, genome_id: 'hg38', gtf_loaded: true, gene_count: 60000 });
    await act(async () => { (host.querySelector('[data-testid="recent-genomes-load-genes"]') as HTMLButtonElement).click(); });
    await flush();
    expect(opened.at(-1)).toEqual({ key: 'registry:hg38', options: { confirmLarge: true } });
    expect(host.querySelector('[data-testid="recent-genomes-genes-notice"]')).toBeNull();
    act(() => root.unmount());
    host.remove();
  });
});
