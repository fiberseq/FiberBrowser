/** Merge audit 63 Codex 321 r2 #6 (browser half, the lifted read inspector): its observations are asked with Hide read
 *  (any panel of the dataset) and asked again when Hide read or a read filter changes, never the old ones kept. */
import '../testSetup';
import React, { act, createRef } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { useTrackFeedStore } from '../../stores/trackFeedStore';
import { useDifferenceSelection } from '../liveLift/inspectionStore';
import { getDifferenceReads } from '../liveLift/api';
import { AssemblyInspection } from './AssemblyInspection';
vi.mock('../liveLift/api', async original => ({ ...await original<any>(), getDifferenceReads: vi.fn(() => new Promise(() => {})) }));
vi.mock('../insertion/IdentifyTab', () => ({ IdentifyTab: () => null, identifyLens: vi.fn() }));
(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const panel: any = { id: 'p', datasetId: 'lift', stateKey: 'p', contentType: 'dataset', subTracks: [], linkGroup: null };
const dataset: any = { id: 'lift', data_type: 'bam_livelift', live_lift: { key: 'k', haplotypes: ['MAT'], haplotype_labels: { MAT: 'MAT' } }, label: 'L', path: 'x.bam' };
let root: Root, host: HTMLDivElement;
beforeEach(() => {
  useBrowserStore.setState({ chrom: 'chr1', start: 0, end: 1000, datasets: [dataset], panels: [panel, { ...panel, id: 'p2', stateKey: 'p2' }] } as never);
  useReadActionsStore.setState({ excludedReadIds: {} } as never);
  useTrackFeedStore.setState({ byStateKey: { p: { reads: [], zoomedOut: false } } } as never);
  host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host);
});
afterEach(() => { act(() => root.unmount()); host.remove(); useDifferenceSelection.getState().select(null); vi.clearAllMocks();
  useReadActionsStore.setState({ excludedReadIds: {} } as never); });

it('asks again with the hidden reads, and again on a read-filter change', async () => {
  await act(async () => root.render(<AssemblyInspection panel={panel} dataset={dataset} anchor={createRef()} />));
  await act(async () => useDifferenceSelection.getState().select({ datasetId: 'lift', panelId: 'p', viewKey: 'v', chrom: 'chr1',
    difference: { id: 'd1', source: 'reads', t_start: 100, t_end: 101, ref_bp: 0, hap: 'MAT', hap_label: 'MAT', kind: 'insertion', alt_bp: 50, src: { contig: null, start: null, end: null }, chain: null, strand: null, grch38: null, alt: null, reason: 'read_insertion' } as never }));
  expect(getDifferenceReads).toHaveBeenCalledTimes(1);
  expect(vi.mocked(getDifferenceReads).mock.calls[0][0].hiddenReads).toBeUndefined();
  await act(async () => { useReadActionsStore.setState({ excludedReadIds: { p2: new Set(['r1']) } } as never); });
  expect(getDifferenceReads).toHaveBeenCalledTimes(2);
  expect(vi.mocked(getDifferenceReads).mock.calls[1][0].hiddenReads).toBe('["r1"]');
  await act(async () => { useBrowserStore.getState().setMinFootprints(9); });
  expect(getDifferenceReads).toHaveBeenCalledTimes(3);
});
