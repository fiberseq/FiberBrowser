/** Audit 63 C-17: a hub SV feed loaded under other read filters is not merged into the hub's SV sets. */
import '../testSetup';
import { describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { hubProviders } from '../hub/hubState';
import { clearHubSv, registerSvHubProvider, rememberHubSv } from './hubProvider';
import { readPolicyKeyOf } from '../../utils/readPolicyKey';

const view = { chrom: 'chr1', start: 0, end: 10_000 } as never;
const feed = (informative: number) => ({ datasetId: 'ds', chrom: 'chr1', start: 0, end: 10_000, dataChrom: 'chr1', dataStart: 0, dataEnd: 10_000,
  sv: { clusters: [{ t: 'D', ref: 1_000, len: 500, support: 4, informative }] }, zoomedOut: false, reads: [], isReversed: false, sidebarWidth: 0,
  linkedOffset: 0, panScope: 'main', linked: false }) as never;

describe('hub SV feeds follow the read filters (C-17)', () => {
  it('drops a feed from another policy; keeps one from this policy', () => {
    registerSvHubProvider();
    useBrowserStore.setState({ datasets: [{ id: 'ds', label: 'DS', data_type: 'bam' }], panels: [], minFootprints: 0 } as never);
    const sets = () => hubProviders().find(p => p.id === 'sv')!.sets(useBrowserStore.getState(), view);
    clearHubSv();
    rememberHubSv(feed(20), readPolicyKeyOf(useBrowserStore.getState()));
    expect(sets()).toHaveLength(1);
    useBrowserStore.setState({ minFootprints: 5 } as never);   // tightened: the Min 0 feed is stale
    expect(sets()).toHaveLength(0);
    rememberHubSv(feed(8), readPolicyKeyOf(useBrowserStore.getState()));
    expect(sets()).toHaveLength(1);
    clearHubSv();
  });
});
