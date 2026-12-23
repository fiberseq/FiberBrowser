/**
 * Audit 63 e9: the reference contract names the reference stored coordinates were made on.
 * - A capture cart recovered after a restart on another reference (hg19 cart, server started with hg38) asks for its
 *   sequence under hg19: refused, never exported from hg38 bases. Regions added in the browser carry the page's.
 * - A FASTA path outside Latin-1 travels (percent-encoded); the request is sent and answered.
 * - Requests that name different references never share one answer (fetchJson's in-flight sharing).
 * - e9 round: a 3.1 session's cart (ordinary import) and a notebook-set cart carry their reference; a stamped region
 *   carries its own sequence token, never the page's token for another FASTA under the same assembly name.
 */
import '../../features/testSetup';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../hooks/useAutoSave', () => ({ autoSaveNow: vi.fn(async () => {}) }));

const server = { assembly: 'hg38' as string | null, fasta: '/cache/hg38.fa' as string | null, sequence: 'tok38' as string | null,
  startup: true };
const claims: unknown[] = [];

function respond(input: RequestInfo | URL, init?: RequestInit): Response {
  const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url, 'http://localhost');
  const header = new Headers(init?.headers).get('X-FiberBrowser-Reference');
  const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
  switch (url.pathname) {
    case '/api/sequence': {
      const claimed = header ? JSON.parse(decodeURIComponent(header)) : null;
      claims.push(claimed);
      if (claimed && ((claimed.assembly ?? null) !== server.assembly || (!claimed.assembly && claimed.fasta !== server.fasta))) {
        return json(409, { detail: { code: 'reference_mismatch', message: `Refused: the request names ${claimed.assembly ?? claimed.fasta}, the server has ${server.assembly ?? server.fasta} loaded.`,
          reference: { assembly: server.assembly, fasta: server.fasta, sequence: server.sequence } } });
      }
      const n = Number(url.searchParams.get('end')) - Number(url.searchParams.get('start'));
      return json(200, { sequence: (server.assembly === 'hg38' ? 'G' : 'A').repeat(n) });
    }
    case '/api/status': return json(200, { has_fasta: true, current_genome: server.assembly, fasta_path: server.fasta,
      startup_reference: server.startup, reference: { assembly: server.assembly, fasta: server.fasta, sequence: server.sequence } });
    case '/api/chroms': return json(200, { chroms: [{ name: 'chr1', size: 1_000_000 }] });
    default: return json(200, {});
  }
}

import { useBrowserStore } from '../../stores/browserStore';
import { getSequenceChunked } from '../../api/reference';
import { applyImportedState, collectFrontendState } from '../../api/session';
import { getStatus } from '../../api/status';
import { fetchJson } from '../../api/sharedFetch';
import { fetchCaptureSequences } from '../../utils/captureSequences';
import { referenceHeaders } from '../../utils/referenceContract';
import { restoreSnapshot } from './CrashRecoveryBanner';
import type { SerializedState } from '../../stores/historySlice';
import type { CaptureRegion } from '../../types/capture';

/** What the capture panel's FASTA export asks (CapturePanel: each region under its own reference). */
const exportCart = () => fetchCaptureSequences(
  useBrowserStore.getState().captureRegions.map(r => ({ name: r.name, chrom: r.chrom, start: r.start, end: r.end, reference: r.reference })),
  (chrom, start, end, reference) => getSequenceChunked(chrom, start, end, null, reference ?? null));

const region = (id: string): CaptureRegion => ({ id, name: id, chrom: 'chr1', start: 100, end: 140, padding: 0, addedAt: 1, source: 'custom' });

beforeEach(() => {
  Object.assign(server, { assembly: 'hg38', fasta: '/cache/hg38.fa', sequence: 'tok38', startup: true });
  claims.length = 0;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => respond(input, init)));
  useBrowserStore.setState({ currentGenome: 'hg38', fastaPath: null, hasFasta: true, chrom: 'chr1', start: 0, end: 1000,
    datasets: [], panels: [], captureRegions: [] } as never);
});

describe('stored coordinates name their own reference (audit 63 e9)', () => {
  it('an hg19 cart recovered on a server started with hg38 is refused, never exported from hg38 bases', async () => {
    const saved = { ...collectFrontendState(), datasets: [], chrom: 'chr1', start: 0, end: 1000, currentGenome: 'hg19',
      fastaPath: null, captureRegions: [region('probe1')] } as unknown as SerializedState;
    await restoreSnapshot(saved);
    expect(useBrowserStore.getState().currentGenome).toBe('hg38');      // the server's own reference stays
    expect(useBrowserStore.getState().captureRegions[0].reference).toEqual({ assembly: 'hg19', fasta: null });
    const { entries, failures } = await exportCart();
    expect(entries).toEqual([]);
    expect(failures.join(' ')).toMatch(/Refused: the request names hg19, the server has hg38/);
    expect(claims[0]).toMatchObject({ assembly: 'hg19' });
  });

  it('a region added in the browser carries the page reference and is answered from it', async () => {
    useBrowserStore.getState().addCaptureRegions([region('probe2')]);
    expect(useBrowserStore.getState().captureRegions[0].reference).toMatchObject({ assembly: 'hg38', fasta: null });
    expect((await exportCart()).entries).toEqual([{ name: 'probe2', seq: 'G'.repeat(40) }]);
  });

  it('a FASTA path outside Latin-1 is sent (percent-encoded) and answered', async () => {
    Object.assign(server, { assembly: null, fasta: '/Users/李/参考/ref.fa' });
    useBrowserStore.setState({ currentGenome: null, fastaPath: '/Users/李/参考/ref.fa' } as never);
    expect(() => new Headers(referenceHeaders())).not.toThrow();
    expect(await getSequenceChunked('chr1', 0, 10)).toBe('A'.repeat(10));
    expect(claims[0]).toMatchObject({ assembly: null, fasta: '/Users/李/参考/ref.fa' });
  });

  it('requests naming different references never share an answer in flight', async () => {
    const a = fetchJson('/api/sequence?chrom=chr1&start=0&end=4', { headers: referenceHeaders({ assembly: 'hg19', fasta: null }) });
    const b = fetchJson('/api/sequence?chrom=chr1&start=0&end=4', { headers: referenceHeaders({ assembly: 'hg38', fasta: null }) });
    await expect(a).rejects.toBeTruthy();
    await expect(b).resolves.toEqual({ sequence: 'GGGG' });
    expect(claims).toHaveLength(2);
  });

  it('a 3.1 session imported as a file keeps its cart on the session reference', async () => {
    applyImportedState({ has_fasta: true, current_genome: 'hg19', fasta_path: null, datasets: [],
      frontend: { captureRegions: [region('old')] } });
    expect(useBrowserStore.getState().captureRegions[0].reference).toMatchObject({ assembly: 'hg19', fasta: null });
    useBrowserStore.setState({ currentGenome: 'hg38' } as never);       // then the user switches to hg38
    const { entries, failures } = await exportCart();
    expect(entries).toEqual([]);
    expect(failures.join(' ')).toMatch(/hg19/);
  });

  it('a cart set by the notebook bridge takes the page reference', () => {
    useBrowserStore.getState().setCaptureRegions([region('nb')]);
    expect(useBrowserStore.getState().captureRegions[0].reference).toMatchObject({ assembly: 'hg38', fasta: null });
  });

  it('a region names its own sequence token, never the page token for another FASTA of the same name', async () => {
    await getStatus();                                                   // the page notes tok38
    useBrowserStore.getState().addCaptureRegions([region('a')]);
    expect(useBrowserStore.getState().captureRegions[0].reference).toEqual({ assembly: 'hg38', fasta: null, sequence: 'tok38' });
    Object.assign(server, { sequence: 'tokB' });                         // another hg38 FASTA loaded
    await getStatus();
    await exportCart();
    expect(claims.at(-1)).toMatchObject({ assembly: 'hg38', sequence: 'tok38' });
  });

  it('a saved cart keeps its reference without the server token (another machine, a re-downloaded FASTA)', async () => {
    await getStatus();
    useBrowserStore.getState().addCaptureRegions([region('s')]);
    expect(useBrowserStore.getState().captureRegions[0].reference?.sequence).toBe('tok38');
    const saved = (collectFrontendState() as unknown as { captureRegions: CaptureRegion[] }).captureRegions;
    expect(saved[0].reference).toEqual({ assembly: 'hg38', fasta: null });
  });
});
