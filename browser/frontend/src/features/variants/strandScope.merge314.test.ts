/** 3.1.4 merge Codex #5: a DAF panel showing one strand (CT / GA) scans, groups, finds and genotypes that strand's
 *  reads, as its read track shows them; another strand is another scan. */
import '../testSetup';
import { afterEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { strandsByDataset, variantScanTarget } from './scanTarget';
import { clientScanKey, scanPopulationKey } from './useSnpScan';
import { findBody } from './useVariantFind';
import { DEFAULT_SNP_PARAMS } from './api';

const ds = 'd1';
const at = (strand?: 'CT' | 'GA') => useBrowserStore.setState({ datasets: [{ id: ds, data_type: 'bam' }],
  panels: [{ id: 'p', contentType: 'dataset', datasetId: ds, stateKey: ds, subTracks: [], ...(strand ? { strand } : {}) }],
  chrom: 'chr1', start: 0, end: 1000 } as never);
afterEach(() => at());

describe('a strand panel\'s Variants requests', () => {
  it('the scan target, its key and its population carry the strand', () => {
    at();
    const both = variantScanTarget(useBrowserStore.getState(), ds);
    const pop0 = scanPopulationKey(useBrowserStore.getState(), ds);
    expect(both.strand).toBeUndefined();
    at('GA');
    const ga = variantScanTarget(useBrowserStore.getState(), ds);
    expect(ga.strand).toBe('GA');
    expect(clientScanKey(ga, DEFAULT_SNP_PARAMS, false)).not.toBe(clientScanKey(both, DEFAULT_SNP_PARAMS, false));
    expect(scanPopulationKey(useBrowserStore.getState(), ds)).not.toBe(pop0);
    expect(strandsByDataset(useBrowserStore.getState(), [ds])).toEqual({ [ds]: 'GA' });
  });
  it('Find sends each pooled dataset\'s strand', () => {
    at('CT');
    const body = findBody({ region: { chrom: 'chr1', start: 0, end: 1000 }, datasets: [ds] } as never);
    expect(body?.strands).toEqual({ [ds]: 'CT' });
    at();
    expect(findBody({ region: { chrom: 'chr1', start: 0, end: 1000 }, datasets: [ds] } as never)?.strands).toBeUndefined();
  });
});
