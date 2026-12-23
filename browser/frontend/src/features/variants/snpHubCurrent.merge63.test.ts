/** Merge audit 63 Codex 321 r2 #14: the hub lists SNP sets only from scans read under the population shown now. */
import '../testSetup';
import { afterEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useVariantsStore } from './variantsState';
import { snpSets } from './snpHubProvider';
import { scanPopulationKey } from './useSnpScan';
import { scan as makeScan, snp } from './variantsTestData';

afterEach(() => { useBrowserStore.setState({ hideTerminalGaps: true, terminalGapThreshold: 500 } as never); useVariantsStore.setState({ scans: {} } as never); });

describe('snpSets', () => {
  it('drops a scan after a Max gap change', () => {
    useBrowserStore.setState({ datasets: [{ id: 'd1', data_type: 'bam' }], panels: [{ id: 'p', datasetId: 'd1', stateKey: 'd1' }],
      hideTerminalGaps: true, terminalGapThreshold: 500 } as never);
    const base = makeScan([snp(100)]) as never as { scan_key: string; dataset_id: string; region: { chrom: string; start: number; end: number } };
    const sc = { ...base, dataset_id: 'd1', population: scanPopulationKey(useBrowserStore.getState(), 'd1') };
    useVariantsStore.setState({ scans: { [sc.scan_key]: sc } } as never);
    const view = { chrom: sc.region.chrom, start: sc.region.start, end: sc.region.end } as never;
    expect(snpSets(useBrowserStore.getState(), view).length).toBe(1);
    useBrowserStore.setState({ terminalGapThreshold: 200 } as never);
    expect(snpSets(useBrowserStore.getState(), view).length).toBe(0);
  });
});
