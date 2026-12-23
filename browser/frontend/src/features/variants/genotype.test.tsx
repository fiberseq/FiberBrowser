/**
 * Variants › Genotype (3.2.1 V5): the model (options, inputs, the engine's refs, the pooled split), the one genotype
 * action (group, split, select, keep, clear; the one-variant cases), the SNP selection kept in step with the one
 * selection (Python's select_variants included), the policy on every variant ref's states, the tab, and every old
 * Group / Split button routed to the one action.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import type { FeatureRef } from '../../stores/featureStore';
import { setVariantStatesPolicy, stateRefBody, variantStatesPolicyKey } from '../../api/features';
import { setVariantStatesConflictOptions, setVariantStatesSnpParams } from '../../api/variantStatesPolicy';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { useConfirmedReadSettings } from '../../hooks/useReadSettingsSync';
import {
  DEFAULT_GENOTYPE_OPTIONS, actionTestIds, effectivePolicy, engineRef, genotypeInputs, genotypeOptions, genotypePatch, groupKey, inputProblem, pooledSplitGrouping,
  type GenotypeResult,
} from './genotypeModel';
import {
  GENOTYPE_FILTER_TARGET, differenceCarrierAction, graphCarrierAction, readsOfGroups, runGenotypeAction, svAlleleAction, useGenotypeStore,
} from './genotypeActions';
import { snpsAfterFeatures, startSnpSelectionSync } from './snpSelectionSync';
import { svFeatureRef } from './svFeatures';
import { GenotypeTab } from './GenotypeTab';
import { effectiveEvidencePolicy, normalizeVariantsState } from './variantsState';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const INS = { t: 'I' as const, ref: 14_000, len: 400 };
const DEL = { t: 'D' as const, ref: 10_000, len: 1_503 };
const snpRef = (id: string, ds = 'a'): FeatureRef => ({ kind: 'var-snp' as FeatureRef['kind'], source: `browser:snp:${ds}:k`, id: `snp:${ds}:chrSV:${id}`, chrom: 'chrSV',
  start: Number(id.split(':')[0]), end: Number(id.split(':')[0]) + 1, label: id,
  hubHit: { setId: `browser:snp:${ds}:k`, hitId: `snp:${ds}:chrSV:${id}`, typeId: 'var.snp', chrom: 'chrSV', start: 1, end: 2, stateSpec: { kind: 'snp' }, datasets: [ds] } as never });
const diffRef = (id: string): FeatureRef => ({ kind: 'var-diff' as FeatureRef['kind'], source: 'browser:variants-find', id, chrom: 'chrSV', start: 12_900, end: 12_900, label: 'INS +300',
  hubHit: { setId: 'browser:variants-find', hitId: id, typeId: 'var.diff', chrom: 'chrSV', start: 12_900, end: 12_900, stateSpec: { kind: 'sv', t: 'I', length: 300 }, datasets: ['b'] } as never });

const panel = (id: string, ds: string) => ({ id, contentType: 'dataset', datasetId: ds, subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 });

function result(): GenotypeResult {
  const groupsA = [
    { id: 0, key: '+|C', label: 'INS 400 bp+ · 12,501 C', alleles: ['+', 'C'], count: 3, kind: 'combo' as const },
    { id: 1, key: '-|A', label: 'INS 400 bp− · 12,501 A', alleles: ['-', 'A'], count: 2, kind: 'combo' as const },
    { id: 2, key: 'other', label: 'Other', alleles: [], count: 0, kind: 'other' as const },
    { id: 3, key: 'ni', label: 'Not informative', alleles: [], count: 1, kind: 'not-informative' as const },
  ];
  const groupsB = [
    { id: 0, key: '-|A', label: 'INS 400 bp− · 12,501 A', alleles: ['-', 'A'], count: 2, kind: 'combo' as const },
    { id: 1, key: 'ni', label: 'Not informative', alleles: [], count: 0, kind: 'not-informative' as const },
  ];
  const region = { chrom: 'chrSV', start: 8_000, end: 16_000 };
  return {
    source: 'selected', policy: normalizeVariantsState(undefined).policy, region, notes: [],
    columns: [{ id: 'I:14000:400', name: 'INS 400 bp', kind: 'sv' }, { id: '12500:snv:C/A', name: '12,501', kind: 'snv' }],
    datasets: [
      { dataset_id: 'a', engine: 'alleles', groups: groupsA, assignments: { r1: 0, r2: 0, r3: 0, r4: 1, r5: 1, r6: 3 }, notes: [], n_reads: 6, covering: 5, distinct: 2, threshold: 3, phase: null, region },
      { dataset_id: 'b', engine: 'states', groups: groupsB, assignments: { s1: 0, s2: 0 }, notes: [], n_reads: 2, covering: 2, distinct: 1, threshold: 3, phase: null, region },
    ],
    table: [
      { key: '+|C', label: 'INS 400 bp+ · 12,501 C', kind: 'combo', alleles: ['+', 'C'], counts: { a: 3 }, shares: { a: 0.5 } },
      { key: '-|A', label: 'INS 400 bp− · 12,501 A', kind: 'combo', alleles: ['-', 'A'], counts: { a: 2, b: 2 }, shares: { a: 1 / 3, b: 1 } },
      { key: 'not-informative', label: 'Not informative', kind: 'not-informative', alleles: [], counts: { a: 1, b: 0 }, shares: { a: 1 / 6, b: 0 } },
    ],
  };
}

let calls: { url: string; body: any }[];
function stubFetch(reply: (url: string, body: any) => unknown) {
  calls = [];
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const body = JSON.parse(String(init?.body ?? '{}'));
    calls.push({ url: String(url), body });
    return { ok: true, json: async () => reply(String(url), body) } as Response;
  }));
}

beforeEach(() => {
  useBrowserStore.setState({ chrom: 'chrSV', start: 8_000, end: 16_000, selectedFeatures: [], selectedReadIds: {}, filteredReadIds: {}, readFilterSources: {},
    datasets: [{ id: 'a', label: 'Sample A', path: '/a.bam', data_type: 'bam' }, { id: 'b', label: 'Sample B', path: '/b.bam', data_type: 'bam_livelift' }],
    panels: [panel('pa', 'a'), panel('pb', 'b'), { id: 'panel-variants', contentType: 'variants', datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0 }],
  } as never);
  useGenotypeStore.setState({ last: null, pending: null, panelHosts: 0, applied: { selection: [], filter: {} } });
});
afterEach(() => vi.unstubAllGlobals());

describe('the model', () => {
  it('reads 3.2.0 Combinations options into variants.genotype and writes both', () => {
    expect(genotypeOptions(undefined)).toEqual(DEFAULT_GENOTYPE_OPTIONS);
    expect(DEFAULT_GENOTYPE_OPTIONS).toEqual({ source: 'selected', requireAll: true, minFraction: 0.02, labelH1H2: true });
    expect(genotypeOptions({ combo: { source: 'informative', partial: true, minFraction: 0.1, autoPhase: false } })).toEqual(
      { source: 'informative', requireAll: false, minFraction: 0.1, labelH1H2: false });
    expect(genotypeOptions({ genotype: { source: 'haplotype', requireAll: false, minFraction: 9 }, combo: { source: 'hp', partial: false, minFraction: 0.02, autoPhase: true } }))
      .toEqual({ source: 'haplotype', requireAll: false, minFraction: 0.5, labelH1H2: true });
    expect(genotypePatch({ source: 'haplotype', requireAll: false, minFraction: 0.05, labelH1H2: true }))
      .toEqual({ genotype: { source: 'haplotype', requireAll: false, minFraction: 0.05, labelH1H2: true }, combo: { source: 'selected', partial: true, minFraction: 0.05, autoPhase: true } });
  });

  it('the inputs are the selected variants in selection order; a SNP selected both ways is one', () => {
    const sel = [svFeatureRef(INS, 'a', 'chrSV'), snpRef('12500:snv:C/A'), diffRef('d1'), { kind: 'fp-class', source: 'j', id: 'C1' } as FeatureRef];
    const inputs = genotypeInputs(sel, ['12500:snv:C/A', '15000:snv:C/A'], id => `SNP ${id}`);
    // (A selected SNP's key names its chromosome: one id on two chromosomes is two inputs, Codex audit 63 D-6.)
    expect(inputs.map(i => [i.kind, i.key])).toEqual([['sv', 'sv:a:I:14000:400'], ['snp', 'snp:chrSV:12500:snv:C/A'], ['difference', 'var-diff:d1'], ['snp', 'snp:15000:snv:C/A']]);
    expect(engineRef(inputs[0])).toEqual({ kind: 'sv', id: 'I:14000:400', label: inputs[0].label, dataset_id: 'a', chrom: 'chrSV', sv: { t: 'I', ref: 14_000, len: 400 } });  // (with its chromosome: m1 #4)
    expect(engineRef(inputs[1])).toMatchObject({ kind: 'snp', id: '12500:snv:C/A', snp: { id: '12500:snv:C/A', pos: 12_500, alleles: ['C', 'A'], alt: 'A' } });
    expect(engineRef(inputs[2])).toMatchObject({ kind: 'difference', id: 'd1', hit: { typeId: 'var.diff' } });
    expect(inputProblem([])).toMatch(/Select variants/);
    const five = [1, 2, 3, 4, 5].map(i => svFeatureRef({ t: 'I', ref: 1000 * i, len: 300 }, 'a', 'chrSV'));
    expect(inputProblem(genotypeInputs(five, [], x => x))).toMatch(/4 or fewer/);
    expect(inputProblem(genotypeInputs([svFeatureRef(INS, 'a', 'chrSV'), { ...svFeatureRef(DEL, 'a', 'chrX') }], [], x => x))).toMatch(/different chromosomes/);
  });

  it("Group / Split carry 3.2.0's test ids for the same input", () => {
    const sv = genotypeInputs([svFeatureRef(INS, 'a', 'chrSV')], [], x => x);
    const snp = genotypeInputs([], ['12500:snv:C/A'], x => x);
    expect(actionTestIds(snp, 'selected')).toEqual({ group: 'variants-group', split: 'variants-split' });
    expect(actionTestIds(sv, 'selected')).toEqual({ group: 'variants-sv-combo-group', split: 'variants-sv-combo-split' });
    expect(actionTestIds([...sv, ...snp], 'selected')).toEqual({ group: 'variants-combos-group', split: 'variants-combos-split' });
    expect(actionTestIds(snp, 'informative')).toEqual({ group: 'variants-combos-group', split: 'variants-combos-split' });
  });

  it('the pooled split lines the groups up by genotype across datasets, each with its own read names', () => {
    const split = pooledSplitGrouping(result(), 'INS 400 bp + 12,501');
    const byKey = Object.fromEntries(split.groups.map(g => [g.key, g]));
    expect(byKey['+|C'].ids).toEqual({ a: ['r1', 'r2', 'r3'] });
    expect(byKey['-|A'].ids).toEqual({ a: ['r4', 'r5'], b: ['s1', 's2'] });
    expect(byKey['-|A'].count).toBe(4);
    expect(split.rule.kind).toBe('frozen');
    expect(split.locus).toMatchObject({ chrom: 'chrSV', start: 8_000, end: 16_000 });
    expect(readsOfGroups(result(), ['-|A'])).toEqual({ a: ['r4', 'r5'], b: ['s1', 's2'] });
    expect(readsOfGroups(result())).toEqual({ a: ['r1', 'r2', 'r3', 'r4', 'r5'], b: ['s1', 's2'] });
  });
});

describe('the one genotype action', () => {
  it('reads the engine for the pooled datasets, then groups each dataset in its panel', async () => {
    stubFetch(() => result());
    const out = await runGenotypeAction({ action: 'group', origin: 'genotype', refs: [svFeatureRef(INS, 'a', 'chrSV')], snpIds: ['12500:snv:C/A'], datasets: ['a', 'b'] });
    expect(out.ok).toBe(true);
    expect(calls[0].url).toContain('/api/variants/genotype');
    expect(calls[0].body).toMatchObject({ datasets: ['a', 'b'], chrom: 'chrSV', source: 'selected', partial: false, policy: { includePutative: true },
      refs: [{ kind: 'sv', sv: INS }, { kind: 'snp', id: '12500:snv:C/A' }] });
    const assigned = Object.keys(useBrowserStore.getState().clusterAssignments ?? {});
    expect(assigned).toEqual(expect.arrayContaining(['a', 'b']));
    expect(useGenotypeStore.getState().last).toMatchObject({ origin: 'genotype', action: 'group' });
  });

  it('splits through the dialog (ticked groups), selects and keeps only the ticked groups, and Clear puts back what was there', async () => {
    const res = result();
    await runGenotypeAction({ action: 'split', origin: 'genotype', result: res, groupKeys: ['-|A'], title: 't' });
    expect(useGenotypeStore.getState().pending).toMatchObject({ title: 't', ticked: ['-|A'] });
    useBrowserStore.getState().setFilteredReadIds('a', new Set(['x']), { target: 'annotation-filter', label: 'mine' } as never);
    await runGenotypeAction({ action: 'select', origin: 'genotype', result: res, groupKeys: ['-|A'], title: 't' });
    expect([...useBrowserStore.getState().selectedReadIds.b]).toEqual(['s1', 's2']);
    await runGenotypeAction({ action: 'keep', origin: 'genotype', result: res, groupKeys: ['+|C'], title: 't' });
    expect([...useBrowserStore.getState().filteredReadIds.a!]).toEqual(['r1', 'r2', 'r3']);
    expect(useBrowserStore.getState().readFilterSources?.a?.target).toBe(GENOTYPE_FILTER_TARGET);
    await runGenotypeAction({ action: 'clear', origin: 'genotype' });
    expect([...useBrowserStore.getState().filteredReadIds.a!]).toEqual(['x']);
    expect(useBrowserStore.getState().readFilterSources?.a?.target).toBe('annotation-filter');
    expect(useBrowserStore.getState().selectedReadIds.b?.size ?? 0).toBe(0);
  });

  it('Codex audit 63 G9 #9: Keep only / Select reads reach a selected insert-expanded Carriers panel split from the dataset', async () => {
    const res = result();
    useBrowserStore.setState(st => ({ selectedDatasets: new Set(['c']), datasets: [...st.datasets, { id: 'alt1', label: 'alt', path: '/alt.bam', data_type: 'bam' }],
      panels: [...st.panels, { id: 'c', contentType: 'dataset', datasetId: 'alt1', stateKey: 'c~alt', subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0,
        readSubset: { groupId: 'split-1', label: 'Carriers', colour: '#000', count: 3, sourcePanelId: 'pa', rule: { kind: 'frozen', datasetId: 'a', groupKeys: ['0'] } },
        altAllele: { cluster: { datasetId: 'a' }, restore: { stateKey: 'a:split-1:0' } } }] }) as never);
    await runGenotypeAction({ action: 'keep', origin: 'genotype', result: res, groupKeys: ['+|C'], title: 't' });
    expect([...useBrowserStore.getState().filteredReadIds['c~alt']!]).toEqual(['r1', 'r2', 'r3']);
    await runGenotypeAction({ action: 'select', origin: 'genotype', result: res, groupKeys: ['+|C'], title: 't' });
    expect([...useBrowserStore.getState().selectedReadIds['c~alt']!]).toEqual(['r1', 'r2', 'r3']);
    await runGenotypeAction({ action: 'clear', origin: 'genotype' });
    expect(useBrowserStore.getState().filteredReadIds['c~alt'] ?? null).toBeNull();
    useBrowserStore.setState({ selectedDatasets: new Set() } as never);
  });

  it('says why when no read is informative, and never throws', async () => {
    stubFetch(() => ({ ...result(), datasets: [{ ...result().datasets[0], groups: [{ id: 0, key: 'ni', label: 'Not informative', alleles: [], count: 4, kind: 'not-informative' }] }] }));
    const out = await runGenotypeAction({ action: 'split', origin: 'chip', refs: [svFeatureRef(INS, 'a', 'chrSV')], datasets: ['a'] });
    expect(out).toMatchObject({ ok: false });
    expect(out.message).toMatch(/No read is informative/);
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('API error 500: boom'); }));
    const bad = await runGenotypeAction({ action: 'group', origin: 'chip', refs: [svFeatureRef(INS, 'a', 'chrSV')], datasets: ['a'] });
    expect(bad).toMatchObject({ ok: false, error: 'boom' });
  });

  it('one variant: the SV split (/api/sv/split), the graph carrier rule and the inspector\'s frozen split keep their appliers', async () => {
    stubFetch(() => ({ assignments: { r1: 0, r2: 1, r3: 2 }, counts: [1, 1, 1], label: 'INS 400 bp', margin: 50 }));
    const out = await svAlleleAction('group', 'sv-row', { stateKey: 'a', datasetId: 'a', chrom: 'chrSV', viewStart: 8_000, viewEnd: 16_000 }, INS);
    expect(calls[0].url).toContain('/api/sv/split');
    expect(out.message).toMatch(/^Grouped by .*1 carriers, 1 reference, 1 not informative/);
    expect(useGenotypeStore.getState().last?.origin).toBe('sv-row');
    const run = vi.fn(async () => null);
    vi.doMock('../graphPanel/carriers/actions', async orig => ({ ...(await orig<typeof import('../graphPanel/carriers/actions')>()), runCarrierAction: run }));
    const apply = vi.fn();
    await differenceCarrierAction('difference', 'difference carriers', apply);
    expect(apply).toHaveBeenCalledTimes(1);
    expect(useGenotypeStore.getState().last?.origin).toBe('difference');
    await runGenotypeAction({ action: 'keep', origin: 'graph-carriers', one: { kind: 'graph', run } });
    expect(run).toHaveBeenCalledWith('filter');
    await runGenotypeAction({ action: 'clear', origin: 'graph-carriers', one: { kind: 'graph', run } });
    expect(run).toHaveBeenLastCalledWith('clear');
    expect(typeof graphCarrierAction).toBe('function');
  });
});

describe('the one selection and the SNP channel (Codex r1 HIGH 5)', () => {
  it('a SNP ref leaving or joining the one selection leaves or joins variants.selected; channel-only SNPs stay', () => {
    const a = snpRef('12500:snv:C/A'), b = snpRef('15000:snv:C/A');
    expect(snpsAfterFeatures(['12500:snv:C/A', '9:snv:A/G'], [a], [b])).toEqual(['9:snv:A/G', '15000:snv:C/A']);
    expect(snpsAfterFeatures(['12500:snv:C/A'], [a], [])).toEqual([]);
    expect(snpsAfterFeatures(['12500:snv:C/A'], [a], [a])).toBeNull();
    const stop = startSnpSelectionSync();
    try {
      // Python's select_variants(replace) / select_classes([]) write selectedFeatures only.
      act(() => useBrowserStore.getState().setSelectedFeatures([a]));
      const selected = () => useBrowserStore.getState().panels.find(p => p.contentType === 'variants')?.variants?.selected;
      expect(selected()).toEqual(['12500:snv:C/A']);
      act(() => useBrowserStore.getState().setSelectedFeatures([b]));
      expect(selected()).toEqual(['15000:snv:C/A']);
      act(() => useBrowserStore.getState().setSelectedFeatures([]));
      expect(selected()).toEqual([]);
    } finally {
      stop();
    }
  });
});

describe('the shared policy on every variant ref\'s states (Codex r1 HIGH 3)', () => {
  it('variant refs carry the policy in their stateSpec; other refs and the classic layout do not', () => {
    setVariantStatesPolicy(() => ({ includePutative: true }));
    setVariantStatesConflictOptions(() => null);
    setVariantStatesSnpParams(() => null);   // (cx2a: the SNP filters ride beside; tested below)
    try {
      expect(stateRefBody(snpRef('1:snv:A/G')).hub_hit?.stateSpec).toEqual({ kind: 'snp', policy: { includePutative: true } });
      expect(stateRefBody(diffRef('d')).hub_hit?.stateSpec).toMatchObject({ kind: 'sv', policy: { includePutative: true } });
      const other = { kind: 'hub-hit', source: 'hub:x', id: 'h', hubHit: { setId: 'hub:x', hitId: 'h', typeId: 'peaks.fire', stateSpec: { kind: 'open' } } } as never;
      expect((stateRefBody(other) as any).hub_hit.stateSpec).toEqual({ kind: 'open' });
      // The SV row's conflict rules go beside it (the SV split and Genotype read them too).
      setVariantStatesConflictOptions(() => ({ mode: 'strict' }));
      expect(stateRefBody(diffRef('d')).hub_hit?.stateSpec).toMatchObject({ policy: { includePutative: true }, conflict_options: { mode: 'strict' } });
      setVariantStatesPolicy(() => null);
      expect(stateRefBody(snpRef('1:snv:A/G')).hub_hit?.stateSpec).toEqual({ kind: 'snp' });
    } finally {
      setVariantStatesPolicy(() => null);
      setVariantStatesConflictOptions(() => null);
    }
  });
});

describe('the Genotype tab', () => {
  let container: HTMLDivElement;
  let root: Root;
  beforeEach(() => { container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container); });
  afterEach(() => { act(() => root.unmount()); container.remove(); });
  const q = (id: string) => container.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;

  it('shows the genotype groups per dataset with shares and runs the actions on the ticked groups', async () => {
    stubFetch(() => result());
    useBrowserStore.setState({ selectedFeatures: [svFeatureRef(INS, 'a', 'chrSV'), snpRef('12500:snv:C/A')] } as never);
    const state = normalizeVariantsState({});
    act(() => root.render(<GenotypeTab state={state} raw={{}} scan={null} datasetId="a" />));
    await act(async () => { await new Promise(r => setTimeout(r, 400)); });
    expect(calls).toHaveLength(1);
    expect(calls[0].body.datasets).toEqual(['a', 'b']);
    const rows = [...container.querySelectorAll('[data-testid="variants-combo"]')] as HTMLElement[];
    expect(rows.map(r => [r.dataset.key, r.dataset.count])).toEqual([['+|C', '3'], ['-|A', '4'], ['not-informative', '1']]);
    expect([...container.querySelectorAll('[data-testid="variants-genotype-dataset"]')].map(e => e.textContent)).toEqual(['Sample A', 'Sample B']);
    expect(q('variants-genotype-chips')?.dataset.svs).toBe('1');
    expect(q('variants-genotype-chips')?.dataset.snps).toBe('1');
    // Mixed input: Combinations' test ids.
    expect(q('variants-combos-split')?.textContent).toMatch(/Split into panels… \(2 ticked\)/);
    (rows[0].querySelector('input') as HTMLInputElement).click();
    await act(async () => { q('variants-genotype-keep')!.click(); await new Promise(r => setTimeout(r, 0)); });
    expect([...useBrowserStore.getState().filteredReadIds.b!]).toEqual(['s1', 's2']);
    expect(q('variants-notice')?.textContent).toMatch(/Genotype › keep/);
    expect(q('variants-genotype-one')).toBeNull();
  });

  it('Codex audit 63 G5 #6: hiding a read asks again (the kept table was asked before the hide), with the hidden reads', async () => {
    const { useReadActionsStore } = await import('../../stores/readActionsStore');
    stubFetch(() => result());
    useBrowserStore.setState({ selectedFeatures: [svFeatureRef(INS, 'a', 'chrSV'), snpRef('12500:snv:C/A')] } as never);
    const state = normalizeVariantsState({});
    act(() => root.render(<GenotypeTab state={state} raw={{}} scan={null} datasetId="a" />));
    await act(async () => { await new Promise(r => setTimeout(r, 400)); });
    const before = calls.length;
    act(() => useReadActionsStore.setState({ excludedReadIds: { a: new Set(['r1']) } } as never));
    await act(async () => { await new Promise(r => setTimeout(r, 400)); });
    expect(calls.length).toBe(before + 1);
    expect(calls.at(-1)!.body.hidden_reads).toEqual({ a: ['r1'] });
    act(() => useReadActionsStore.setState({ excludedReadIds: {} } as never));
  });
});

describe('every old Group / Split button runs the one action', () => {
  const src = (p: string) => readFileSync(resolve(process.cwd(), 'src', p), 'utf8');
  it.each([
    ['components/tracks/read-track/ReadTrackActions.tsx', 'svAlleleAction'],
    ['components/tracks/SvTrack.tsx', 'svAlleleAction'],
    ['features/variants/findActions.ts', 'svAlleleAction'],
    ['features/variants/SvTab.tsx', 'svAlleleAction'],
    ['features/insertion/InsertionLensPanel.tsx', 'svAlleleAction'],
    ['features/insertion/InsertionLensPanel.tsx', 'differenceCarrierAction'],
    ['features/differences/MoleculeCalls.tsx', 'differenceCarrierAction'],
    ['features/graphPanel/carriers/menu.ts', 'graphCarrierAction'],
    ['features/graphPanel/GraphInspector.tsx', 'graphCarrierAction'],
    ['features/graphPanel/carriers/GraphQuantCard.tsx', 'graphCarrierAction'],
    ['features/variants/svFeatures.ts', 'runGenotypeAction'],
    ['features/variants/VariantsPanel.tsx', 'runGenotypeAction'],
  ])('%s → %s', (file, entry) => {
    const text = src(file);
    expect(text).toContain(entry);
    // No direct call of the old appliers left beside it.
    expect(text).not.toMatch(/\bawait splitBySv\(|\bsplitIntoPanelsBySv\(|\brunCarrierAction\(/);
  });
});

describe('Codex round 2 (cx2a): spans, the SNP filters on the states, one join key, the retained table', () => {
  it("engineRef sends a replacement's span (svShape), not the ref's t:ref:len span (r2 HIGH 3)", () => {
    const del = svFeatureRef({ t: 'D', ref: 1_000, len: 100, end: 2_000, ref_len: 1_000, alt_len: 100 }, 'a', 'chrSV');
    const [inD] = genotypeInputs([del], [], id => id);
    expect((engineRef(inD) as any).sv).toEqual({ t: 'D', ref: 1_000, len: 100, end: 2_000 });
    const ins = svFeatureRef({ t: 'I', ref: 1_000, len: 100, end: 1_040, ref_len: 40, alt_len: 140 }, 'a', 'chrSV');
    const [inI] = genotypeInputs([ins], [], id => id);
    expect((engineRef(inI) as any).sv).toEqual({ t: 'I', ref: 1_000, len: 100, end: 1_040 });
    // a plain SV keeps 3.2.0's request
    const [plain] = genotypeInputs([svFeatureRef(INS, 'a', 'chrSV')], [], id => id);
    expect((engineRef(plain) as any).sv).toEqual({ t: 'I', ref: 14_000, len: 400 });
  });

  it("variant refs' states carry the SNP filters beside the policy, and a change is a new states identity (r2 HIGH 1)", () => {
    setVariantStatesPolicy(() => ({ includePutative: true }));
    let params: Record<string, unknown> | null = { min_mapq: 30, min_bq: 20 };
    setVariantStatesSnpParams(() => params);
    try {
      expect(stateRefBody(snpRef('1:snv:A/G')).hub_hit?.stateSpec).toMatchObject({ policy: { includePutative: true }, snp_params: { min_mapq: 30, min_bq: 20 } });
      const before = variantStatesPolicyKey();
      params = { min_mapq: 0, min_bq: 20 };
      expect(variantStatesPolicyKey()).not.toBe(before);
      setVariantStatesPolicy(() => null);
      expect(stateRefBody(snpRef('1:snv:A/G')).hub_hit?.stateSpec).toEqual({ kind: 'snp' });
    } finally {
      setVariantStatesPolicy(() => null);
      setVariantStatesSnpParams(() => null);
    }
  });

  it('the pooled split joins groups on the join key the engine stamps (columns and alleles), not bare alleles (r2 HIGH 2)', () => {
    const res = result();
    // two genotypes with the same letters at other columns: two groups, not one
    res.datasets[0].groups[1] = { ...res.datasets[0].groups[1], join_key: 'cols=I:14000:400,12500:snv:C/A|-|A' } as never;
    res.datasets[1].groups[0] = { ...res.datasets[1].groups[0], join_key: 'cols=I:14000:400,99:snv:C/A|-|A' } as never;
    const split = pooledSplitGrouping(res, 't');
    expect(split.groups.map(g => g.key).filter(k => k.includes('-|A')).sort())
      .toEqual(['cols=I:14000:400,12500:snv:C/A|-|A', 'cols=I:14000:400,99:snv:C/A|-|A']);
    expect(groupKey({ kind: 'combo', alleles: ['-', 'A'], key: 'x', label: 'x', join_key: 'J' } as never)).toBe('J');
  });

  describe('the retained table follows every read setting (r2 HIGH 4)', () => {
    let container: HTMLDivElement;
    let root: Root;
    beforeEach(() => { container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container); });
    afterEach(() => { act(() => root.unmount()); container.remove(); });
    const settle = () => act(async () => { await new Promise(r => setTimeout(r, 400)); });

    it('asks again after a confirmed quality / read-setting change, the uncalled-read setting, a refresh (session replaced) or a new source', async () => {
      stubFetch(() => result());
      useGenotypeStore.setState({ table: null });
      useBrowserStore.setState({ selectedFeatures: [svFeatureRef(INS, 'a', 'chrSV'), snpRef('12500:snv:C/A')] } as never);
      const state = normalizeVariantsState({});
      act(() => root.render(<GenotypeTab state={state} raw={{}} scan={null} datasetId="a" />));
      await settle();
      expect(calls).toHaveLength(1);
      const steps: Array<[string, () => void]> = [
        ['quality filters confirmed', () => useConfirmedQualityFilters.setState(s => ({ key: '[1]', revision: s.revision + 1 }))],
        ['read settings confirmed', () => useConfirmedReadSettings.setState(s => ({ ...s, revision: s.revision + 1 }))],
        ['all reads, including uncalled', () => useBrowserStore.setState({ minFootprints: -1 } as never)],
        ['refresh generation (a session restored)', () => useBrowserStore.setState(s => ({ refreshGeneration: (s.refreshGeneration ?? 0) + 1 }) as never)],
        ['a dataset source replaced under its id', () => useBrowserStore.setState(s => ({ datasets: s.datasets.map(d => (d.id === 'a' ? { ...d, source_identity: 'other' } : d)) }) as never)],
      ];
      for (const [what, change] of steps) {
        const n = calls.length;
        act(change);
        await settle();
        expect(calls.length, what).toBe(n + 1);
        // (and the new request carries the setting: the uncalled reads are asked for)
        if (what.startsWith('all reads')) expect(calls[n].url).toContain('hide_uncalled=false');
      }
    });
  });
});

describe('one effective policy for Genotype, the hub states and Find (coordinator, after cx2b)', () => {
  it('the stored duplicates / QC-fail flags do not turn those reads on: the read track toggles alone decide', () => {
    const stored = { ...normalizeVariantsState(undefined).policy, includeDuplicates: true, includeQcFail: true, includeAmbiguous: true };
    useBrowserStore.setState({ showDuplicateReads: false, showQcFailReads: false } as never);
    const find = effectiveEvidencePolicy(stored, { showDuplicateReads: false, showQcFailReads: false });
    expect(effectivePolicy(stored)).toEqual(find);
    expect(effectivePolicy(stored)).toMatchObject({ includeDuplicates: false, includeQcFail: false, includeAmbiguous: true });
    useBrowserStore.setState({ showDuplicateReads: true } as never);
    expect(effectivePolicy({ ...stored, includeDuplicates: false })).toMatchObject({ includeDuplicates: true, includeQcFail: false });
    useBrowserStore.setState({ showDuplicateReads: false } as never);
  });
});

describe('Codex audit 63 D-15: a pooled split keeps each dataset its own rule', () => {
  it("B's panel never takes A's carried insertion, evidence levels or SNP column list", async () => {
    const { ruleExtrasOf } = await import('../../utils/splitPanels');
    const res = result();
    // both datasets carry the insertion (+|C), with different reads and evidence levels
    const plus = { id: 0, key: '+|C', label: 'INS 400 bp+ · 12,501 C', alleles: ['+', 'C'], count: 2, kind: 'combo' as const };
    res.datasets[1] = { ...res.datasets[1], groups: [plus, { ...res.datasets[1].groups[1], id: 1 }], assignments: { s1: 0, s2: 0 },
      sv_evidence_levels: { s1: 'confirmed', s2: 'putative' } } as never;
    (res.datasets[0] as any).sv_evidence_levels = { r1: 'putative', r2: 'confirmed', r3: 'confirmed' };
    const split = pooledSplitGrouping(res, 'INS 400 bp + 12,501');
    const g = split.groups.find(x => x.key === '+|C')!;
    expect(g.ids).toEqual({ a: ['r1', 'r2', 'r3'], b: ['s1', 's2'] });
    const a = ruleExtrasOf(split, ['+|C'], 'a'), b = ruleExtrasOf(split, ['+|C'], 'b');
    expect(a.carriedInsertions?.map(c => c.datasetId)).toEqual(['a']);
    expect(b.carriedInsertions?.map(c => c.datasetId)).toEqual(['b']);
    expect(Object.keys(b.svEvidenceLevels ?? {}).sort()).toEqual(['s1', 's2']);
    expect(Object.keys(a.svEvidenceLevels ?? {}).sort()).toEqual(['r1', 'r2', 'r3']);
    // each dataset's split columns, as many as its alleles
    expect(b.splitSvs?.map(s => s.datasetId)).toEqual(['b']);
    expect(b.splitSnps?.length).toBe(b.splitAlleles?.length ?? b.splitSnps?.length);
    expect(split.rule.splitSvs).toBeUndefined();
  });
});
