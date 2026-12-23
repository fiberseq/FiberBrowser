/** Merge audit 63 Codex 321 r2 #11 (blocking, browser half): a scan stored under a server key shared by several
 *  populations (a bigBed layer scan's key) is never another population's cached answer, and the scan identity uses
 *  the signal filters requests apply, not the saved ones. */
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { scanSnps, DEFAULT_SNP_PARAMS } from './api';
import { useSnpScan } from './useSnpScan';
import { variantScanIdentity } from './scanTarget';
vi.mock('./api', async original => ({ ...await original<any>(), scanSnps: vi.fn() }));
(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const panel: any = { id: 'p', datasetId: 'd', stateKey: 'd', contentType: 'dataset', subTracks: [], linkGroup: null };
let host: HTMLDivElement, root: ReturnType<typeof createRoot>;
function Probe() { useSnpScan({ datasetId: 'd', params: DEFAULT_SNP_PARAMS, autoScan: true, active: true }); return null; }
beforeEach(() => {
  vi.useFakeTimers();
  useBrowserStore.setState({ chrom: 'chr1', start: 1000, end: 2000, panels: [panel], minFpQuality: 0,
    datasets: [{ id: 'd', data_type: 'bam', label: 'D', path: 'd.bam', color: '#000' }] } as never);
  // Every scan answers under one server key, as a bigBed layer scan's key that omitted the quality setting (a BAM here: 3.2.1
  // asks no SNP scan of a bigBed without a variant layer, snpCapable).
  vi.mocked(scanSnps).mockImplementation(async target => ({ scan_key: 'layer-key', dataset_id: 'd', chrom: target.chrom,
    start: target.start, end: target.end, snps: [], n_reads: 1 }) as never);
  host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host);
});
afterEach(() => { act(() => root.unmount()); host.remove(); vi.useRealTimers(); vi.clearAllMocks(); });

const settle = async () => { await act(async () => { await vi.advanceTimersByTimeAsync(1000); }); };

it('returning to a setting scans again when the shared key holds another population', async () => {
  await act(async () => root.render(<Probe />)); await settle();
  expect(scanSnps).toHaveBeenCalledTimes(1);
  await act(async () => { useBrowserStore.setState({ minFpQuality: 30 } as never); }); await settle();
  expect(scanSnps).toHaveBeenCalledTimes(2);
  await act(async () => { useBrowserStore.setState({ minFpQuality: 0 } as never); }); await settle();
  expect(scanSnps).toHaveBeenCalledTimes(3);
});

it('the identity uses the effective signal filters', () => {
  const s = useBrowserStore.getState();
  const saved = { ...s.signalFilters, requireDetectable: true };
  expect(variantScanIdentity({ ...s, signalFilters: saved }, 'd')).toBe(variantScanIdentity(s, 'd'));
  const tagged = { ...s, datasets: [{ ...s.datasets[0], signal_tags: true }] } as typeof s;
  expect(variantScanIdentity({ ...tagged, signalFilters: saved }, 'd')).not.toBe(variantScanIdentity(tagged, 'd'));
});
