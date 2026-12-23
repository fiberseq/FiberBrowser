/**
 * The SNP channel's ticks follow the one selection while Variants is closed too (Codex r1 HIGH 5, still open in r2):
 * a Python select_variants / select_classes replacing the selection while the panel is closed must not let the
 * reopened panel restore the old SNPs from its memory (Genotype groups by both).
 */
import '../testSetup';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import type { FeatureRef } from '../../stores/featureStore';
import { datasetIdentity, rememberPanelFields, rememberedPanelFields, resetPanelMemory, restorePanelFields } from '../panelMemory';
import { genotypeInputs } from './genotypeModel';
import { startSnpSelectionSync } from './snpSelectionSync';
import { setVariantsClassic } from './variantsClassicFlag';

const snpRef = (id: string, ds = 'a'): FeatureRef => ({ kind: 'var-snp' as FeatureRef['kind'], source: `browser:snp:${ds}:k`, id: `snp:${ds}:chrSV:${id}`, chrom: 'chrSV',
  start: Number(id.split(':')[0]), end: Number(id.split(':')[0]) + 1, label: id,
  hubHit: { setId: `browser:snp:${ds}:k`, hitId: `snp:${ds}:chrSV:${id}`, typeId: 'var.snp', chrom: 'chrSV', start: 1, end: 2, stateSpec: { kind: 'snp' }, datasets: [ds] } as never });
const S1 = '12500:snv:C/A', S2 = '15000:snv:G/T';
const variantsPanel = (variants?: Record<string, unknown>) => ({ id: 'panel-variants', contentType: 'variants', datasetId: null, subTracks: [], collapsed: false,
  linkGroup: null, layoutRow: 0, ...(variants ? { variants } : {}) });
const open = () => useBrowserStore.getState().panels.find(p => p.contentType === 'variants');

let stop: (() => void) | null = null;
beforeEach(() => {
  localStorage.clear();
  setVariantsClassic(false, false);
  resetPanelMemory();
  useBrowserStore.setState({
    selectedFeatures: [snpRef(S1)],
    datasets: [{ id: 'a', label: 'A', path: '/a.bam', data_type: 'bam' }],
    panels: [{ id: 'pa', contentType: 'dataset', datasetId: 'a', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 },
      variantsPanel({ datasetId: 'a', tab: 'genotype', selected: [S1, '9:snv:A/G'] })],
  } as never);
  // As register.tsx keeps it.
  rememberPanelFields('variants', ['variants', 'insertionLens', 'insertionIdentify'], p => Boolean(p.variants && Object.keys(p.variants).length),
    (kept, state) => datasetIdentity((kept.variants as { datasetId?: string } | undefined)?.datasetId, state));
  stop = startSnpSelectionSync();
});
afterEach(() => { stop?.(); stop = null; setVariantsClassic(false, false); });

function closeVariants() {
  useBrowserStore.setState(s => ({ panels: s.panels.filter(p => p.contentType !== 'variants') }) as never);
}
function reopenVariants() {
  useBrowserStore.setState(s => ({ panels: [...s.panels, variantsPanel()] }) as never);
  expect(restorePanelFields('variants')).toBe(true);
}

describe('the SNP selection while Variants is closed (Codex r1 HIGH 5)', () => {
  it('a selection replaced from Python while closed is what the reopened panel and Genotype use', () => {
    closeVariants();
    // Python's select_variants([S2], replace) writes the one selection only.
    useBrowserStore.getState().setSelectedFeatures([snpRef(S2)]);
    reopenVariants();
    const selected = (open()?.variants as { selected?: string[] }).selected ?? [];
    // S1 left the one selection: it leaves the channel; S2 joined; the channel-only tick stays.
    expect(selected).toEqual(['9:snv:A/G', S2]);
    const inputs = genotypeInputs(useBrowserStore.getState().selectedFeatures, selected, id => id).map(i => i.snpId ?? i.key);
    expect(inputs).not.toContain(S1);
    expect(inputs).toContain(S2);
  });

  it('cleared while closed: the reopened panel has no SNPs of the old selection', () => {
    closeVariants();
    useBrowserStore.getState().setSelectedFeatures([]);
    reopenVariants();
    expect((open()?.variants as { selected?: string[] }).selected).toEqual(['9:snv:A/G']);
  });

  it('the kept state is replaced, not edited in place; nothing kept: nothing to sync; classic keeps 3.2.0\'s', () => {
    const before = rememberedPanelFields('variants')!.variants as { selected: string[] };
    closeVariants();
    useBrowserStore.getState().setSelectedFeatures([snpRef(S2)]);
    expect(before.selected).toEqual([S1, '9:snv:A/G']);
    expect((rememberedPanelFields('variants')!.variants as { selected: string[] }).selected).toEqual(['9:snv:A/G', S2]);
    // Classic: the SNPs tab's own selection, as in 3.2.0.
    setVariantsClassic(true, false);
    useBrowserStore.getState().setSelectedFeatures([]);
    expect((rememberedPanelFields('variants')!.variants as { selected: string[] }).selected).toEqual(['9:snv:A/G', S2]);
    setVariantsClassic(false, false);
    resetPanelMemory();
    useBrowserStore.getState().setSelectedFeatures([snpRef(S1)]);
    expect(rememberedPanelFields('variants')).toBeNull();
  });
});
