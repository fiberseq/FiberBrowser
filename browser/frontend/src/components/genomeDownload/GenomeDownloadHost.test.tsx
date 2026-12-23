import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { GenomeDownloadProgress } from '../../api/reference';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let status: GenomeDownloadProgress = { genome_id: 'hg38', state: 'idle' };
const cancels: string[] = [];
const cancelRuns: Array<number | null | undefined> = [];
const cancelTokens: Array<string | null | undefined> = [];
const pollTokens: Array<string | null | undefined> = [];
vi.mock('../../api/reference', () => ({
  getGenomeDownloadProgress: vi.fn(async (_id: string, token?: string | null) => { pollTokens.push(token); return status; }),
  cancelGenomeDownload: vi.fn(async (id: string, run?: number | null, token?: string | null) => {
    cancels.push(id); cancelRuns.push(run); cancelTokens.push(token); status = { ...status, state: 'cancelling' }; return status;
  }),
}));

import { GenomeDownloadHost } from './GenomeDownloadHost';
import { trackGenomeRequest, useGenomeDownloadStore } from '../../stores/genomeDownloadStore';

let host: HTMLDivElement;
let root: Root;
const flush = async () => { await act(async () => { await Promise.resolve(); await Promise.resolve(); }); };

beforeEach(() => {
  host = document.createElement('div');
  document.body.appendChild(host);
  root = createRoot(host);
  cancels.length = 0;
  cancelRuns.length = 0;
  cancelTokens.length = 0;
  pollTokens.length = 0;
  status = { genome_id: 'hg38', state: 'idle' };
  useGenomeDownloadStore.setState({ pending: [] });
});
afterEach(() => { act(() => root.unmount()); host.remove(); });

describe('GenomeDownloadHost', () => {
  it('shows nothing without a pending genome request', async () => {
    await act(async () => { root.render(<GenomeDownloadHost />); });
    expect(host.querySelector('[data-testid="genome-download-card"]')).toBeNull();
  });

  it('shows the bytes while a reset runs, cancels it, and goes when the request answers', async () => {
    status = { genome_id: 'hg38', state: 'running', stage: 'downloading', item: 'genes', url: 'https://ftp.example.org/g.gtf.gz', bytes: 5_000_000, total: 20_000_000, rate: 40_000, run: 3 };
    let answer: (v: { cancelled: boolean }) => void = () => {};
    await act(async () => { root.render(<GenomeDownloadHost />); });
    let done: Promise<{ cancelled: boolean }> | null = null;
    let sent: string | null = null;
    await act(async () => { done = trackGenomeRequest('hg38', 'genes', token => { sent = token; return new Promise(resolve => { answer = resolve; }); }); });
    await flush();
    const card = host.querySelector('[data-testid="genome-download-card"]');
    expect(card?.getAttribute('data-kind')).toBe('genes');
    expect(card?.textContent).toContain('Downloading hg38 genes from ftp.example.org');
    expect(card?.textContent).toContain('5 / 20 MB completed');
    expect(card?.textContent).toContain('40 KB/s');
    expect(host.querySelector('[role="progressbar"]')?.getAttribute('aria-valuenow')).toBe('25');
    await act(async () => { (host.querySelector('[data-testid="genome-download-cancel"]') as HTMLButtonElement).click(); });
    await flush();
    expect(cancels).toEqual(['hg38']);
    // Only this request's download (its own token, audit 63 C-22): a late Cancel never stops a later run.
    expect(sent).toMatch(/^fb-/);
    expect(cancelTokens).toEqual([sent]);
    expect(pollTokens.every(t => t === sent)).toBe(true);
    expect(host.textContent).toContain('Cancellation requested');
    await act(async () => { answer({ cancelled: true }); await done; });
    expect(host.querySelector('[data-testid="genome-download-card"]')).toBeNull();
    expect(useGenomeDownloadStore.getState().pending).toEqual([]);
  });

  it('a Cancel before the first poll still names this request, not whatever download runs next (audit 63 C-22)', async () => {
    let answer: (v: unknown) => void = () => {};
    let sent: string | null = null;
    await act(async () => { root.render(<GenomeDownloadHost />); });
    let done: Promise<unknown> | null = null;
    await act(async () => { done = trackGenomeRequest('hg38', 'genome', token => { sent = token; return new Promise(resolve => { answer = resolve; }); }); });
    await act(async () => { (host.querySelector('[data-testid="genome-download-cancel"]') as HTMLButtonElement)?.click(); });
    await flush();
    expect(cancelTokens).toEqual([sent]);
    expect(cancelRuns).toEqual([undefined]);
    await act(async () => { answer({}); await done; });
  });

  it('withDownloadToken appends the token', async () => {
    const { withDownloadToken } = await import('../../stores/genomeDownloadStore');
    expect(withDownloadToken('/api/x?genome_id=a', 'fb-1')).toBe('/api/x?genome_id=a&download_token=fb-1');
    expect(withDownloadToken('/open', 'fb-1')).toBe('/open?download_token=fb-1');
    expect(withDownloadToken('/open', null)).toBe('/open');
  });

  it('clears a request that fails', async () => {
    await expect(trackGenomeRequest('dm6', 'genome', async () => { throw new Error('offline'); })).rejects.toThrow('offline');
    expect(useGenomeDownloadStore.getState().pending).toEqual([]);
    expect(await trackGenomeRequest(null, 'genome', async () => 7)).toBe(7);
  });
});
