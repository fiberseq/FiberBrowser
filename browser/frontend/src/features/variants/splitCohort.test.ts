/**
 * Codex audit 63 batch 4, final cycle: after "Split into panels" by an SV, Find, Inspect, Genotype / Compare and the
 * Python twin read exactly the selected split panel's reads (no whole-source exception). The insert-expanded Carriers
 * (a dataset of its own) is the source dataset's Carriers reads; the Reference panel its non-carriers.
 */
import '../testSetup';
import { afterEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useSplitPanelStore } from '../../stores/splitPanelStore';
import { cohortReadIds, displayedReadIds, svScanTarget } from './scanTarget';
import { inspectCohort } from './inspect/useInspectData';
import { genotypeReadScope } from './genotypeActions';
import { variantsSnapshot } from './variantsParity';

const subset = (label: string, key: string) => ({ groupId: 'split-1', label, colour: '#000', count: 2, sourcePanelId: 'src',
  rule: { kind: 'frozen', datasetId: 'ins', groupKeys: [key] } });
const base = { contentType: 'dataset', subTracks: [{ type: 'reads', visible: true }], linkGroup: null, layoutRow: 0 };

function splitState(selected: 'c' | 'r') {
  useSplitPanelStore.setState({ reads: {
    'ins:split-1:0': { ids: new Set(['c1', 'c2']), state: 'ready' },
    'ins:split-1:1': { ids: new Set(['r1', 'r2', 'r3']), state: 'ready' },
  } } as never);
  useBrowserStore.setState({
    chrom: 'chrT', start: 10_000, end: 18_000, filteredReadIds: {}, selectedDatasets: new Set([selected]),
    datasets: [{ id: 'ins', label: 'ins', data_type: 'bam', paths: [] }, { id: 'alt1', label: 'alt', data_type: 'bam', paths: [] }],
    panels: [
      { ...base, id: 'src', datasetId: 'ins', collapsed: true, collapsedBySplitGroup: 'split-1' },
      { ...base, id: 'c', datasetId: 'alt1', collapsed: false, stateKey: 'c~alt', ownLocus: true,
        viewportOverride: { chrom: 'chrT_INS', start: 0, end: 3000 }, readSubset: subset('Carriers', '0'),
        altAllele: { cluster: { datasetId: 'ins' }, restore: { stateKey: 'ins:split-1:0', datasetId: 'ins' } } },
      { ...base, id: 'r', datasetId: 'ins', collapsed: false, stateKey: 'ins:split-1:1', readSubset: subset('Reference', '1') },
    ],
  } as never);
}

afterEach(() => { useSplitPanelStore.setState({ reads: {} } as never); useBrowserStore.setState({ selectedDatasets: new Set(), panels: [], datasets: [] } as never); });

describe('a split panel selected: every analysis reads exactly its reads (batch 4 final cycle)', () => {
  for (const [selected, reads] of [['c', ['c1', 'c2']], ['r', ['r1', 'r2', 'r3']]] as const) {
    it(`${selected === 'c' ? 'Carriers (insert expanded)' : 'Reference'} selected`, () => {
      splitState(selected);
      const s = useBrowserStore.getState();
      // The scan is at the split's source locus, of the source dataset ...
      expect(svScanTarget(s, selected === 'c' ? 'alt1' : 'ins')).toMatchObject({ datasetId: 'ins', chrom: 'chrT' });
      // ... with exactly the selected panel's reads, never the whole source.
      expect(displayedReadIds(s, 'ins')).toEqual([...reads]);
      const find = cohortReadIds(s, ['ins']);
      expect(find).toEqual({ ins: [...reads] });
      // Find's counts = Inspect's = Genotype's / Compare's = the notebook's: one read set.
      expect(inspectCohort(['ins'], 'chrT').readIds).toEqual(find);
      expect(genotypeReadScope(['ins']).readIds).toEqual(find);
      const snap = variantsSnapshot() as { read_scope: Record<string, { read_ids: string[] }> };
      expect([...snap.read_scope.ins.read_ids].sort()).toEqual(find.ins);
    });
  }

  it('G9 #2: a read hidden in the expanded Carriers (Hide read) is out of its reads; the last one hidden leaves []', async () => {
    const { useReadActionsStore } = await import('../../stores/readActionsStore');
    splitState('c');
    useReadActionsStore.setState({ excludedReadIds: { 'c~alt': new Set(['c1']) } } as never);
    expect(cohortReadIds(useBrowserStore.getState(), ['ins'])).toEqual({ ins: ['c2'] });
    useReadActionsStore.setState({ excludedReadIds: { 'c~alt': new Set(['c1', 'c2']) } } as never);
    expect(cohortReadIds(useBrowserStore.getState(), ['ins'])).toEqual({ ins: [] });
    useReadActionsStore.setState({ excludedReadIds: {} } as never);
  });

  it('G9 #7: only the Carriers opened (no Reference panel): single-dataset Genotype still reads exactly them', () => {
    splitState('c');
    useBrowserStore.setState(st => ({ panels: st.panels.filter(p => p.id !== 'r') }) as never);
    expect(genotypeReadScope(['ins']).readIds).toEqual({ ins: ['c1', 'c2'] });
    const snap = variantsSnapshot() as { genotype_read_scope?: Record<string, { read_ids: string[] }> };
    expect(snap.genotype_read_scope?.ins?.read_ids).toEqual(['c1', 'c2']);
  });

  it("the Carriers' own Keep only narrows its reads", () => {
    splitState('c');
    useBrowserStore.setState({ filteredReadIds: { 'c~alt': new Set(['c2']) } } as never);
    expect(displayedReadIds(useBrowserStore.getState(), 'ins')).toEqual(['c2']);
  });
});
