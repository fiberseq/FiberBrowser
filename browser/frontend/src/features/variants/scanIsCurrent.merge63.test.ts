/** Merge audit 63 Codex 321 r1 #7: Inspect reuses a scan from this page only when it was read under the population
 *  shown now (Max gap, Hide read, Min footprints, Spanning view...); otherwise it asks the server again. */
import '../testSetup';
import { afterEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { clientScanKey, scanIsCurrent, scanPopulationKey, snpScanPopulation } from './useSnpScan';
import { DEFAULT_SNP_PARAMS } from './api';

const ds = 'd1';
afterEach(() => {
  useBrowserStore.setState({ hideTerminalGaps: true, terminalGapThreshold: 500, spanningOnly: false } as never);
  useReadActionsStore.setState({ excludedReadIds: {} } as never);
});

function scanNow() {
  const s = useBrowserStore.getState();
  const target = { datasetId: ds, chrom: 'chr1', start: 0, end: 1000 };
  return { clientKey: clientScanKey(target, DEFAULT_SNP_PARAMS, Boolean(s.showDuplicateReads), snpScanPopulation(s, ds), Boolean(s.showQcFailReads)) };
}

describe('scanIsCurrent', () => {
  it('a Max gap change or a Hide read makes a scan of this page stale; nothing changed, it is current', () => {
    useBrowserStore.setState({ datasets: [{ id: ds, data_type: 'bam' }], panels: [{ id: 'p', datasetId: ds, stateKey: ds }],
      hideTerminalGaps: true, terminalGapThreshold: 500 } as never);
    const scan = scanNow();
    expect(scanIsCurrent(scan, useBrowserStore.getState(), ds)).toBe(true);
    useBrowserStore.setState({ terminalGapThreshold: 200 } as never);
    expect(scanIsCurrent(scan, useBrowserStore.getState(), ds)).toBe(false);
    useBrowserStore.setState({ terminalGapThreshold: 500 } as never);
    useReadActionsStore.setState({ excludedReadIds: { [ds]: new Set(['r1']) } } as never);
    expect(scanIsCurrent(scan, useBrowserStore.getState(), ds)).toBe(false);
    expect(scanIsCurrent({}, useBrowserStore.getState(), ds)).toBe(true);     // the server's: taken as it is
  });
  it('a pooled Find scan (no client key, its population stamped) is stale after a Max gap change or a Hide read', () => {
    useBrowserStore.setState({ datasets: [{ id: ds, data_type: 'bam' }], panels: [{ id: 'p', datasetId: ds, stateKey: ds }],
      hideTerminalGaps: true, terminalGapThreshold: 500 } as never);
    const pooled = { population: scanPopulationKey(useBrowserStore.getState(), ds) };
    expect(scanIsCurrent(pooled, useBrowserStore.getState(), ds)).toBe(true);
    useBrowserStore.setState({ terminalGapThreshold: 200 } as never);
    expect(scanIsCurrent(pooled, useBrowserStore.getState(), ds)).toBe(false);
    useBrowserStore.setState({ terminalGapThreshold: 500 } as never);
    useReadActionsStore.setState({ excludedReadIds: { [ds]: new Set(['r1']) } } as never);
    expect(scanIsCurrent(pooled, useBrowserStore.getState(), ds)).toBe(false);
  });
  it('with Spanning reads only, a view one base wider makes the scan stale (exact bounds, r2 #13)', () => {
    useBrowserStore.setState({ datasets: [{ id: ds, data_type: 'bam' }], panels: [{ id: 'p', datasetId: ds, stateKey: ds }],
      chrom: 'chr1', start: 0, end: 5000, spanningOnly: true } as never);
    const s0 = useBrowserStore.getState();
    const pooled = { population: scanPopulationKey(s0, ds), region: { chrom: 'chr1', start: 0, end: 5000 } };
    expect(scanIsCurrent(pooled, useBrowserStore.getState(), ds)).toBe(true);
    useBrowserStore.setState({ end: 5001 } as never);
    expect(scanIsCurrent({ ...pooled, population: scanPopulationKey(useBrowserStore.getState(), ds) }, useBrowserStore.getState(), ds)).toBe(false);
  });
});
