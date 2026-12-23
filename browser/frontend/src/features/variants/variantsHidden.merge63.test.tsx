/** Merge audit 63 Codex 32 r3 #3 (browser half): Variants' SNP scan, grouping and SV list send the reads hidden with
 *  Hide read in the dataset's panels (any-panel rule), and a Hide read is another scan (identity, target, rescan). */
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { scanSnps, DEFAULT_SNP_PARAMS } from './api';
import { useSnpScan } from './useSnpScan';
import { svScanTarget, variantScanIdentity, variantScanTarget } from './scanTarget';
vi.mock('./api', async original => ({ ...await original<any>(), scanSnps: vi.fn() }));
(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const panel: any = { id: 'p', datasetId: 'd', stateKey: 'd', contentType: 'dataset', subTracks: [], linkGroup: null };
let host: HTMLDivElement, root: ReturnType<typeof createRoot>;
function Probe() { useSnpScan({ datasetId: 'd', params: DEFAULT_SNP_PARAMS, autoScan: true, active: true }); return null; }
beforeEach(() => {
  vi.useFakeTimers();
  useReadActionsStore.setState({ excludedReadIds: {} } as never);
  useBrowserStore.setState({ chrom: 'chr1', start: 1000, end: 2000, panels: [panel], minFpQuality: 0,
    datasets: [{ id: 'd', data_type: 'bam', label: 'D', path: 'd.bam', color: '#000' }] } as never);
  vi.mocked(scanSnps).mockImplementation(async target => ({ scan_key: JSON.stringify(target.hiddenReadIds ?? []), dataset_id: 'd',
    chrom: target.chrom, start: target.start, end: target.end, snps: [], n_reads: 1 }) as never);
  host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host);
});
afterEach(() => { act(() => root.unmount()); host.remove(); vi.useRealTimers(); vi.clearAllMocks(); });

const settle = async () => { await act(async () => { await vi.advanceTimersByTimeAsync(1000); }); };

it('targets and identity carry Hide read', () => {
  const before = variantScanIdentity(useBrowserStore.getState(), 'd');
  useReadActionsStore.setState({ excludedReadIds: { d: new Set(['r2', 'r1']) } } as never);
  const s = useBrowserStore.getState();
  expect(variantScanTarget(s, 'd').hiddenReadIds).toEqual(['r1', 'r2']);
  expect(svScanTarget(s, 'd').hiddenReadIds).toEqual(['r1', 'r2']);
  expect(variantScanIdentity(s, 'd')).not.toBe(before);
});

it('a Hide read rescans with the hidden reads sent', async () => {
  await act(async () => root.render(<Probe />)); await settle();
  expect(scanSnps).toHaveBeenCalledTimes(1);
  await act(async () => { useReadActionsStore.setState({ excludedReadIds: { d: new Set(['r1']) } } as never); }); await settle();
  expect(scanSnps).toHaveBeenCalledTimes(2);
  expect(vi.mocked(scanSnps).mock.calls[1][0].hiddenReadIds).toEqual(['r1']);
});
