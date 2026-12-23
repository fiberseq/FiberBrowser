/**
 * Audit 63 e8: one reference contract (utils/referenceContract, services/reference_contract.py). A capture or a
 * session export names the reference the page shows; the server refuses another one and the page takes the server's.
 * No genome caller checks the reference on its own: after each caller's failure that left the server on a new
 * sequence (the registry load, the genome menu, crash recovery returned and thrown, a session link, a recent genome),
 * the hg19 capture is refused, never exported from hg38 bases, and the page moves to hg38. A failed panel attach
 * shows the server's assignments.
 */
import '../../features/testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../api/sessionLinks', () => ({
  stageLink: vi.fn(), previewLink: vi.fn(), openLink: vi.fn(), discardLink: vi.fn(async () => ({ success: true })),
  linkStatus: vi.fn(async () => ({ links: [], expired: [], expiring_soon: [] })),
}));
vi.mock('../../hooks/useAutoSave', () => ({ autoSaveNow: vi.fn(async () => {}) }));
vi.mock('../../features/checkpoints/autoCheckpoint', async () => {
  const actual = await vi.importActual<typeof import('../../features/checkpoints/autoCheckpoint')>('../../features/checkpoints/autoCheckpoint');
  return {
    ...actual,
    guardDestructiveActionWithContext: vi.fn(async () => ({
      proceed: true,
      projectId: null,
      workspaceGeneration: null,
      backupCreated: false,
      protectionToken: null,
    })),
  };
});

/** The fake server: its reference, and what a genome request does to it before it answers. */
const server = { assembly: 'hg19' as string | null, fasta: '/cache/hg19.fa' as string | null, sequence: 'tok19' as string | null };
let onGenomeRequest: (path: string) => { status: number; body: unknown } = () => ({ status: 200, body: { success: true } });
let panelListing: unknown = { main: { genome_id: null, fasta_path: null }, genomes: [], datasets: {} };
const seen: Array<{ path: string; header: string | null }> = [];
const toHg38 = () => { Object.assign(server, { assembly: 'hg38', fasta: '/cache/hg38.fa', sequence: 'tok38' }); };

function respond(input: RequestInfo | URL, init?: RequestInit): Response {
  const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url, 'http://localhost');
  const headers = new Headers(init?.headers);
  const header = headers.get('X-FiberBrowser-Reference');
  seen.push({ path: url.pathname, header });
  const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
  const guard = () => {
    if (!header) return null;
    const claimed = JSON.parse(decodeURIComponent(header));
    if ((claimed.assembly ?? null) !== server.assembly || (claimed.sequence && claimed.sequence !== server.sequence)) {
      return json(409, { detail: { code: 'reference_mismatch', message: `Refused: the page shows ${claimed.assembly}, the server has ${server.assembly} loaded.`, reference: { ...server } } });
    }
    return null;
  };
  switch (url.pathname) {
    case '/api/sequence': {
      const refused = guard();
      if (refused) return refused;
      const n = Number(url.searchParams.get('end')) - Number(url.searchParams.get('start'));
      return json(200, { sequence: (server.assembly === 'hg38' ? 'G' : 'A').repeat(n) });
    }
    case '/api/session/export': return guard() ?? new Response('{}', { status: 200 });
    case '/api/status': return json(200, { has_fasta: true, current_genome: server.assembly, fasta_path: server.fasta, reference: { ...server } });
    case '/api/chroms': return json(200, { chroms: [{ name: 'chr1', size: 1_000_000 }] });
    case '/api/genomes': return json(200, { genomes: [{ id: 'hg19', name: 'Human (hg19)', gtf_label: '' }, { id: 'hg38', name: 'Human (hg38)', gtf_label: '' }] });
    case '/api/panel_genomes': return json(200, panelListing);
    case '/api/load_genome': case '/api/recent_genomes/open': case '/api/panel_genomes/attach': {
      const out = onGenomeRequest(url.pathname);
      return json(out.status, out.body);
    }
    default: return json(200, {});
  }
}

import { useBrowserStore } from '../../stores/browserStore';
import { useReferenceNoticeStore } from '../../stores/referenceNoticeStore';
import { getSequenceChunked } from '../../api/reference';
import { exportSession } from '../../api/session';
import { getStatus } from '../../api/status';
import { fetchCaptureSequences } from '../../utils/captureSequences';
import { loadRegistryGenome } from '../../utils/registryGenomeLoad';
import { referenceHeaders } from '../../utils/referenceContract';
import { restoreSnapshot } from './CrashRecoveryBanner';
import { GenomeSelector } from './sidebar/genome/GenomeSelector';
import { SessionLinkHost } from './SessionLinkDialog';
import { openLink, previewLink } from '../../api/sessionLinks';
import { useRecentGenomesStore } from '../../stores/recentGenomesStore';
import { usePanelGenomeStore } from '../../stores/panelGenomeStore';
import { collectFrontendState } from '../../api/session';
import type { SerializedState } from '../../stores/historySlice';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const flush = async () => { await act(async () => { for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0)); }); };

const REGIONS = [{ name: 'probe1', chrom: 'chr1', start: 100, end: 140 }];
const capture = () => fetchCaptureSequences(REGIONS, getSequenceChunked);

/** The hg19 capture on the server's hg38: refused, no sequence, and the page now shows hg38. */
async function expectCaptureRefused() {
  const { entries, failures } = await capture();
  expect(entries).toEqual([]);
  expect(failures.join(' ')).toMatch(/Refused: the page shows hg19, the server has hg38/);
  expect(useBrowserStore.getState().currentGenome).toBe('hg38');
  expect(useReferenceNoticeStore.getState().notice).toMatch(/hg38/);
  // The next capture names hg38 and is answered from it.
  expect((await capture()).entries).toEqual([{ name: 'probe1', seq: 'G'.repeat(40) }]);
}

beforeEach(() => {
  Object.assign(server, { assembly: 'hg19', fasta: '/cache/hg19.fa', sequence: 'tok19' });
  onGenomeRequest = () => ({ status: 200, body: { success: true } });
  seen.length = 0;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => respond(input, init)));
  vi.spyOn(window, 'confirm').mockReturnValue(false);
  useReferenceNoticeStore.getState().setNotice(null);
  useBrowserStore.setState({ currentGenome: 'hg19', fastaPath: null, hasFasta: true, chrom: 'chr1', start: 0, end: 1000,
    datasets: [], panels: [] } as never);
});

describe('the reference contract (audit 63 e8)', () => {
  it('a capture names the page reference; the server token joins once the server said it', async () => {
    await capture();
    expect(JSON.parse(decodeURIComponent(seen.find(s => s.path === '/api/sequence')!.header!))).toEqual({ assembly: 'hg19', fasta: null, sequence: null });
    await getStatus();
    expect(JSON.parse(decodeURIComponent(referenceHeaders()['X-FiberBrowser-Reference']))).toEqual({ assembly: 'hg19', fasta: null, sequence: 'tok19' });
    useBrowserStore.getState().setCurrentGenome('mm10');        // another reference: the token no longer applies
    expect(JSON.parse(decodeURIComponent(referenceHeaders()['X-FiberBrowser-Reference'])).sequence).toBeNull();
  });

  it('a matching capture is answered', async () => {
    expect((await capture()).entries).toEqual([{ name: 'probe1', seq: 'A'.repeat(40) }]);
    expect(useBrowserStore.getState().currentGenome).toBe('hg19');
  });

  it('the hg19 capture on an hg38 server is refused and the page takes hg38', async () => {
    toHg38();
    await expectCaptureRefused();
  });

  it('a session export for another reference is refused and the page takes the server reference', async () => {
    toHg38();
    await expect(exportSession()).rejects.toThrow(/Refused/);
    expect(useBrowserStore.getState().currentGenome).toBe('hg38');
  });

  it('a panel reference names itself: no page reference is sent', async () => {
    await getSequenceChunked('chr1', 0, 10, 'panel:dm6');
    expect(seen.find(s => s.path === '/api/sequence')!.header).toBeNull();
  });
});

describe('every genome caller leaves the reference to the contract (audit 63 e8)', () => {
  it('the registry load: a failure after the server committed hg38', async () => {
    onGenomeRequest = () => { toHg38(); return { status: 200, body: { success: false, fasta_loaded: true, gtf_error: 'Cancelled' } }; };
    expect((await loadRegistryGenome('hg38')).success).toBe(false);
    expect(useBrowserStore.getState().currentGenome).toBe('hg19');     // the caller changes nothing itself
    await expectCaptureRefused();
  });

  it('the registry load: a retry that throws after the server committed hg38', async () => {
    onGenomeRequest = () => { toHg38(); return { status: 500, body: { detail: 'connection reset' } }; };
    expect((await loadRegistryGenome('hg38')).success).toBe(false);
    await expectCaptureRefused();
  });

  it('the genome menu', async () => {
    onGenomeRequest = () => { toHg38(); return { status: 200, body: { success: false, fasta_loaded: true, gtf_error: 'annotation failed' } }; };
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => { root.render(<GenomeSelector />); });
    await flush();
    const button = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('Human (hg38)'))!;
    await act(async () => { button.click(); });
    await flush();
    expect(host.textContent).toContain('annotation failed');
    act(() => root.unmount());
    host.remove();
    await expectCaptureRefused();
  });

  it('crash recovery: a returned failure and a thrown one', async () => {
    const saved = () => ({ ...collectFrontendState(), datasets: [], chrom: 'chr1', start: 0, end: 1000,
      currentGenome: 'hg38', fastaPath: null }) as unknown as SerializedState;
    onGenomeRequest = () => { toHg38(); return { status: 200, body: { success: false, fasta_loaded: true, error: 'annotation failed' } }; };
    Object.assign(server, { assembly: 'mm10' });          // the server had another genome: the restore loads hg38
    await restoreSnapshot(saved());
    useBrowserStore.setState({ currentGenome: 'hg19' } as never);
    await expectCaptureRefused();

    Object.assign(server, { assembly: 'mm10', fasta: '/cache/mm10.fa', sequence: 'tok10' });
    useBrowserStore.setState({ currentGenome: 'hg19' } as never);
    onGenomeRequest = () => { toHg38(); return { status: 500, body: { detail: 'connection reset' } }; };
    await restoreSnapshot(saved());
    useBrowserStore.setState({ currentGenome: 'hg19' } as never);
    await expectCaptureRefused();
  });

  it('a session link that opened nothing after its genome loaded', async () => {
    vi.mocked(previewLink).mockResolvedValue({ success: true, id: 'abcdefgh12345678', source: { kind: 'session', host: 'h', url: 'u' },
      title: 'T', genome: { kind: 'catalog', id: 'hg38', label: 'hg38' }, locus: null, hosts: ['h'], warnings: [], max_tracks: 100,
      tracks: [{ index: 0, name: 'S', type: 'bigwig', as: 'signal', host: 'h', url: 'u', size: null, sample: null, group: null,
        color: null, visible: true, signed: false, problem: null }] } as never);
    vi.mocked(openLink).mockImplementation(async () => { toHg38(); return { success: false, opened: 0, genome: { loaded: true },
      errors: ['the track failed'], warnings: [] } as never; });
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => { root.render(<SessionLinkHost request={{ kind: 'pending', id: 'abcdefgh12345678' }} />); });
    await flush();
    await act(async () => { (document.querySelector('[data-testid="session-link-open"]') as HTMLButtonElement).click(); });
    await flush();
    expect(openLink).toHaveBeenCalled();
    act(() => root.unmount());
    host.remove();
    await expectCaptureRefused();
  });

  it('a recent genome that failed without saying whether its sequence loaded', async () => {
    onGenomeRequest = () => { toHg38(); return { status: 200, body: { success: false, error: 'corrupt annotation' } }; };
    expect((await useRecentGenomesStore.getState().open('registry:hg38')).success).toBe(false);
    await expectCaptureRefused();
  });

  it('a failed panel attach shows the server assignments (the sequence it left attached)', async () => {
    panelListing = { main: { genome_id: 'hg19', fasta_path: null }, loci: {},
      genomes: [{ key: 'dm6', genome_id: 'dm6', label: 'dm6', has_fasta: true }], datasets: { d1: 'dm6' } };
    onGenomeRequest = () => ({ status: 200, body: { success: false, error: 'annotation failed' } });
    const res = await usePanelGenomeStore.getState().attach({ dataset_ids: ['d1'], genome_id: 'dm6' } as never);
    expect(res.success).toBe(false);
    expect(usePanelGenomeStore.getState().assignments).toEqual({ d1: 'dm6' });
  });
});
