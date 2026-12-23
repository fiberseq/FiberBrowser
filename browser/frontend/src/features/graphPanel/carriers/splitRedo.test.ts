/** Split by carrier survives undo / redo: the graph host stays shown and each copy shows the haplotype its reads are
 * on (carriers MAT, non-carriers PAT), after Redo too (the layout is part of the split's own undo step). */
import { describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../../stores/browserStore';
import type { PanelConfig } from '../../../types';
import { splitByCarrier } from './actions';
import { registerGraphQuantState } from './store';

registerGraphQuantState();

const panel = (id: string, over: Partial<PanelConfig> = {}) => ({ id, contentType: 'dataset', datasetId: 'L', stateKey: id, subTracks: [], ...over }) as unknown as PanelConfig;

const layout = () => useBrowserStore.getState().panels.map(p => ({ id: p.id, collapsed: Boolean(p.collapsed),
  group: p.readSubset?.rule.groupKeys?.[0] ?? null, hap: p.liftHap ?? null }));

describe('split by carrier: undo and redo', () => {
  it('Redo brings back the host shown and the copies on their haplotypes', () => {
    useBrowserStore.setState({ panels: [panel('host', { liftHap: 'MAT', viewMode: 'graph' } as never)], chrom: 'chr3', start: 1000, end: 4000,
      datasets: [{ id: 'L', label: 'L', data_type: 'bam_livelift' }] } as never);
    useBrowserStore.getState().pushSnapshot('start', { kind: 'layout' });
    const byStatus = { carrier: { L: { MAT: ['r1', 'r2'] } }, 'non-carrier': { L: { PAT: ['r3'] } } };
    const err = splitByCarrier({ L: { MAT: ['r1', 'r2'], PAT: ['r3'] } }, ['carrier', 'non-carrier'], byStatus, '310 bp insertion');
    expect(err).toBeNull();
    const after = layout();
    const want = [{ id: 'host', collapsed: false, group: null, hap: 'MAT' }];
    expect(after.filter(p => p.id === 'host')).toEqual(want);
    expect(after.filter(p => p.group).map(p => `${p.group}:${p.hap}`)).toEqual(['carrier:MAT', 'non-carrier:PAT']);
    useBrowserStore.getState().undo();
    expect(layout().filter(p => p.group)).toEqual([]);
    useBrowserStore.getState().redo();
    const redone = layout();
    expect(redone.filter(p => p.id === 'host')).toEqual(want);
    expect(redone.filter(p => p.group).map(p => `${p.group}:${p.hap}`)).toEqual(['carrier:MAT', 'non-carrier:PAT']);
  });

  it('carriers on several haplotypes (homozygous): the copy shows them all, pooled', () => {
    useBrowserStore.setState({ panels: [panel('host', { liftHap: 'MAT', viewMode: 'graph' } as never)], chrom: 'chr3', start: 1000, end: 4000,
      datasets: [{ id: 'L', label: 'L', data_type: 'bam_livelift' }] } as never);
    // Non-carriers asked for but none here (listed empty): no empty non-carrier panel.
    const byStatus = { carrier: { L: { MAT: ['r1'], PAT: ['r2'] } }, 'non-carrier': { L: {} } };
    expect(splitByCarrier({ L: { MAT: ['r1'], PAT: ['r2'] } }, ['carrier', 'non-carrier'], byStatus, 'AluY')).toBeNull();
    expect(layout().filter(p => p.group).map(p => `${p.group}:${p.hap}`)).toEqual(['carrier:null']);
  });
});
