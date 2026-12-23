/** Merge audit 63 Codex 321 r2 #4 (blocking, browser half): the Differences inspector's molecule calls are asked
 *  again when a read filter changes (Max gap here): the calls a frozen split uses are never another population's. */
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useLiveLiftStore } from '../liveLift/store';
import { useDifferenceSelection } from '../liveLift/inspectionStore';
import { selectNativeDifference } from './selection';
import { MoleculeCalls } from './MoleculeCalls';
import { inspectDifference, type WorkspaceCalls } from './api';
vi.mock('./api', async original => ({ ...await original<any>(), inspectDifference: vi.fn(), getAlternateBlocks: vi.fn() }));
(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const cluster = { id: 'geometry', t: 'I' as const, ref: 500, end: 504, len: 792, ref_len: 4, alt_len: 792 };
const panel: any = { id: 'native-panel', datasetId: 'native', stateKey: 'rows', contentType: 'dataset', subTracks: [], linkGroup: null };
const response = { schema_version: 'differences:v1', analysis_scope: 'native_only', evidence_policy: { include_duplicates: false, include_putative: true, include_conflicting: false, include_ambiguous: false },
  scope: { cohort: 'loaded' }, membership: { rows: { native: {} }, molecules: {}, legacy_aliases: {} },
  targets: [{ target: { target_id: 'geometry', revision: 1, target_type: 'geometry', chrom: 'chr1', ref_start: 500, ref_end: 504, alt_bp: 792 }, calls_by_molecule: {}, counts: [0, 0, 0], geometry_counts: [0, 0, 0], sequence_unresolved_count: 0 }] } as unknown as WorkspaceCalls;
let host: HTMLDivElement, root: ReturnType<typeof createRoot>;
beforeEach(() => {
  useBrowserStore.setState({ chrom: 'chr1', start: 0, end: 1000, panels: [panel], datasets: [{ id: 'native', data_type: 'bam', label: 'Native', path: 'f.bam', color: '#000' }],
    hideTerminalGaps: true, terminalGapThreshold: 500 } as never);
  useLiveLiftStore.setState({ enabled: false } as never);
  vi.mocked(inspectDifference).mockResolvedValue(response);
  host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host);
});
afterEach(() => { act(() => root.unmount()); host.remove(); useDifferenceSelection.getState().select(null); vi.clearAllMocks(); });

it('a Max gap change asks for the molecule calls again', async () => {
  selectNativeDifference(cluster, 'native', 'chr1', panel.id);
  await act(async () => root.render(<MoleculeCalls selection={useDifferenceSelection.getState().selection!} native />));
  expect(inspectDifference).toHaveBeenCalledTimes(1);
  await act(async () => { useBrowserStore.setState({ terminalGapThreshold: 200 } as never); });
  expect(inspectDifference).toHaveBeenCalledTimes(2);
  await act(async () => { useBrowserStore.getState().setMinFootprints(9); });
  expect(inspectDifference).toHaveBeenCalledTimes(3);
});
