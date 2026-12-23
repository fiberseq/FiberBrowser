/** Codex audit 63 G3 #15: Genotype's and Compare's scope memos re-read when a filter, cluster selection or split changes. */
import '../testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useSplitPanelStore } from '../../stores/splitPanelStore';
import { useReadCohortRevision } from './genotypeActions';

describe('useReadCohortRevision', () => {
  it('changes when the displayed cohort changes and stays put otherwise', () => {
    const seen: string[] = [];
    function Probe() { seen.push(useReadCohortRevision()); return null; }
    const el = document.createElement('div');
    const root = createRoot(el);
    act(() => root.render(<Probe />));
    const first = seen.at(-1)!;
    act(() => useBrowserStore.setState({ chrom: useBrowserStore.getState().chrom }));
    expect(seen.at(-1)).toBe(first);
    act(() => useBrowserStore.setState({ filteredReadIds: { A: new Set(['r1']) } }));
    const afterFilter = seen.at(-1)!;
    expect(afterFilter).not.toBe(first);
    act(() => useBrowserStore.setState({ selectedClusters: { A: new Set([1]) } }));
    expect(seen.at(-1)).not.toBe(afterFilter);
    const afterCluster = seen.at(-1)!;
    act(() => useSplitPanelStore.setState({ reads: { A: {} as never } }));
    expect(seen.at(-1)).not.toBe(afterCluster);
    act(() => root.unmount());
  });
});

import { engineRef, type GenotypeInput } from './genotypeModel';
import { svFeatureRef } from './svFeatures';

describe('Genotype request identity (G3 #15)', () => {
  it('a richer replacement or a pooled hit under the same chip id is another request', () => {
    const base = svFeatureRef({ t: 'I', ref: 500, len: 100 }, 'A', 'chr1') as never;
    const a: GenotypeInput = { key: 'sv:1', kind: 'sv', label: 'x', ref: base };
    const b: GenotypeInput = { ...a, ref: svFeatureRef({ t: 'I', ref: 500, len: 100, end: 700, ref_len: 200, alt_len: 100 }, 'A', 'chr1') as never };
    const c: GenotypeInput = { ...a, ref: { ...(base as object), pooledHit: { byDataset: { A: {} } } } as never };
    const id = (i: GenotypeInput) => JSON.stringify([i.key, { ...engineRef(i), label: undefined, chrom: undefined }]);
    expect(id(a)).toBe(id(a));
    expect(id(b)).not.toBe(id(a));
    expect(id(c)).not.toBe(id(a));
  });
});

import { genotypeBody } from './genotypeModel';
import { useReadActionsStore } from '../../stores/readActionsStore';

describe('hidden reads in Genotype (G4 #3)', () => {
  it('the request carries the hidden reads of its datasets and the cohort revision follows them', () => {
    const seen: string[] = [];
    function Probe() { seen.push(useReadCohortRevision()); return null; }
    const el = document.createElement('div');
    const root = createRoot(el);
    useBrowserStore.setState({ datasets: [{ id: 'A' }, { id: 'B' }] as never, panels: [] as never });
    act(() => root.render(<Probe />));
    const before = seen.at(-1)!;
    act(() => useReadActionsStore.setState({ excludedReadIds: { A: new Set(['r2', 'r1']), B: new Set(['x']) } }));
    expect(seen.at(-1)).not.toBe(before);
    const body = genotypeBody({ chrom: 'chr1', start: 0, end: 10, datasets: ['A'], refs: [], source: 'hp',
      options: { requireAll: true, minFraction: 0.02, labelH1H2: true } as never, policy: {} as never });
    expect(body.hidden_reads).toEqual({ A: ['r1', 'r2'] });
    act(() => useReadActionsStore.setState({ excludedReadIds: {} }));
    expect(genotypeBody({ chrom: 'chr1', start: 0, end: 10, datasets: ['A'], refs: [], source: 'hp',
      options: { requireAll: true, minFraction: 0.02, labelH1H2: true } as never, policy: {} as never }).hidden_reads).toBeUndefined();
    act(() => root.unmount());
  });
});

import { genotypeRefIdentity } from './genotypeModel';

describe('Genotype request identity follows the scan (G4 #14)', () => {
  it('an insertion gaining its bases from the scan is another request; allele order and labels are not', () => {
    const input: GenotypeInput = { key: 'snp:1', kind: 'snp', label: 'x', snpId: '500:ins:ref/+2', chrom: 'chr1' } as never;
    const bare = JSON.stringify(genotypeRefIdentity(engineRef(input)));
    const scanned = JSON.stringify(genotypeRefIdentity(engineRef(input, [{ id: '500:ins:ref/+2', inserted: 'AC' } as never])));
    expect(scanned).not.toBe(bare);
    const snv: GenotypeInput = { key: 'snp:2', kind: 'snp', label: 'y', snpId: '800:snv:T/G', chrom: 'chr1' } as never;
    expect(JSON.stringify(genotypeRefIdentity(engineRef(snv, [{ id: '800:snv:T/G', alleles: ['G', 'T'], alt: 'G' } as never]))))
      .toBe(JSON.stringify(genotypeRefIdentity(engineRef({ ...snv, label: 'other' } as never))));
  });
});
