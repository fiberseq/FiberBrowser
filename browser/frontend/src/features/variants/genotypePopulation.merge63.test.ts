/** Merge audit 63 Codex 321 r1 #15: a grouping asked under one read population is not applied under another. */
import '../testSetup';
import { afterEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { POPULATION_CHANGED, readPopulationNow, runGenotypeAction, samePopulation } from './genotypeActions';

afterEach(() => useBrowserStore.setState({ hideTerminalGaps: true, terminalGapThreshold: 500 } as never));

const grouping = { dataset_id: 'd', region: { chrom: 'chr1', start: 0, end: 10 }, columns: [],
  groups: [{ id: 0, key: 'A', label: 'A', alleles: ['A'], count: 3, kind: 'combo' }] } as never;

describe('genotype population guard', () => {
  it('a Max gap change between the request and its answer refuses the result', async () => {
    useBrowserStore.setState({ hideTerminalGaps: true, terminalGapThreshold: 500 } as never);
    const before = readPopulationNow();
    expect(samePopulation(before, readPopulationNow())).toBe(true);
    useBrowserStore.setState({ terminalGapThreshold: 200 } as never);
    expect(samePopulation(before, readPopulationNow())).toBe(false);
    const out = await runGenotypeAction({ action: 'group', origin: 'snps', grouping, population: before, title: 'x' } as never);
    expect(out).toMatchObject({ ok: false, message: POPULATION_CHANGED });
  });
  it('the action\'s own view moving is another population (r2 #13)', () => {
    useBrowserStore.setState({ datasets: [{ id: 'd', data_type: 'bam' }], panels: [{ id: 'p', datasetId: 'd', stateKey: 'd' }],
      chrom: 'chr1', start: 0, end: 5000 } as never);
    const before = readPopulationNow(['d']);
    useBrowserStore.setState({ end: 7500 } as never);
    expect(samePopulation(before, readPopulationNow(['d']))).toBe(false);
  });
});
