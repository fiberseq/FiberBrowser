/**
 * The notebook link for the Variants panel (3.2.1 V7b): BrowserClient.set_variants_tab's place, group_by_genotype and
 * split_by_genotype applied from the settings bridge, and get_variants_state's snapshot.
 */
import '../testSetup';
import { beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { applyParitySettings, paritySnapshot } from '../../hooks/jupyterParityBridge';
import { useGenotypeStore } from './genotypeActions';
import type { GenotypeResult } from './genotypeModel';
import { applyVariantsUpdate, resetVariantsOpAcks, variantsOpAcks, variantsSnapshot } from './variantsParity';
import { normalizeVariantsState, variantsPanelState } from './variantsState';

const panel = (id: string, ds: string) => ({ id, contentType: 'dataset', datasetId: ds, subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 });

function result(): GenotypeResult {
  const region = { chrom: 'chrSV', start: 8_000, end: 16_000 };
  const groups = [
    { id: 0, key: '+|C', label: 'INS+ · C', alleles: ['+', 'C'], count: 3, kind: 'combo' as const },
    { id: 1, key: '-|A', label: 'INS− · A', alleles: ['-', 'A'], count: 2, kind: 'combo' as const },
    { id: 2, key: 'ni', label: 'Not informative', alleles: [], count: 1, kind: 'not-informative' as const },
  ];
  return {
    source: 'selected', policy: normalizeVariantsState(undefined).policy, region, notes: [],
    columns: [{ id: 'I:14000:400', name: 'INS 400 bp', kind: 'sv' }, { id: '12500:snv:C/A', name: '12,501', kind: 'snv' }],
    datasets: [
      { dataset_id: 'a', engine: 'alleles', groups, assignments: { r1: 0, r2: 0, r3: 0, r4: 1, r5: 1, r6: 2 }, notes: [], n_reads: 6, covering: 5, distinct: 2, threshold: 3, phase: null, region },
      { dataset_id: 'b', engine: 'states', groups, assignments: { s1: 0, s2: 1, s3: 1 }, notes: [], n_reads: 3, covering: 3, distinct: 2, threshold: 3, phase: null, region },
    ],
    table: [
      { key: '+|C', label: 'INS+ · C', kind: 'combo', alleles: ['+', 'C'], counts: { a: 3, b: 1 }, shares: { a: 0.5, b: 1 / 3 } },
      { key: '-|A', label: 'INS− · A', kind: 'combo', alleles: ['-', 'A'], counts: { a: 2, b: 2 }, shares: { a: 1 / 3, b: 2 / 3 } },
    ],
  };
}

beforeEach(() => {
  useBrowserStore.setState({ chrom: 'chrSV', start: 8_000, end: 16_000, selectedFeatures: [], selectedReadIds: {}, filteredReadIds: {}, readFilterSources: {},
    datasets: [{ id: 'a', label: 'Sample A', path: '/a.bam', data_type: 'bam' }, { id: 'b', label: 'Sample B', path: '/b.bam', data_type: 'bam' }],
    panels: [panel('pa', 'a'), panel('pb', 'b')],
  } as never);
  useGenotypeStore.setState({ last: null, pending: null, panelHosts: 0, applied: { selection: [], filter: {} } });
});

describe('set_variants_tab', () => {
  it('opens Variants docked at the place, with the focus, the Find kind and the policy', async () => {
    const focus = { kind: 'sv', source: 'a', id: 'I:14000:400', datasetId: 'a', chrom: 'chrSV', start: 14_000, end: 14_001 };
    await applyVariantsUpdate({ op: 'place', tab: 'inspect', view: 'graph', focus, find_kind: 'svs',
      policy: { includePutative: false, includeConflicting: true, includeAmbiguous: false, includeDuplicates: false, includeQcFail: false } });
    const st = normalizeVariantsState(variantsPanelState());
    expect(useBrowserStore.getState().panels.some(p => p.contentType === 'variants')).toBe(true);
    expect([st.tab, st.inspect.view, st.findKind]).toEqual(['inspect', 'graph', 'svs']);
    expect(st.focus).toMatchObject({ kind: 'sv', id: 'I:14000:400' });
    expect(st.policy).toMatchObject({ includePutative: false, includeConflicting: true });
    // 3.2.0's boxes are written beside it, for 3.2.0 readers.
    expect(variantsPanelState()).toMatchObject({ includePutative: false, includeConflicting: true });
    const snap = variantsSnapshot();
    expect(snap).toMatchObject({ open: true, tab: 'inspect', view: 'graph', find_kind: 'svs', classic: false,
      genotype: { source: 'selected', require_all: true, min_fraction: 0.02, label_h1h2: true } });
    expect(paritySnapshot().variants_state).toEqual(snap);
  });

  it('an unknown tab falls back to Find, as a session does', async () => {
    await applyVariantsUpdate({ op: 'place', tab: 'nope' });
    expect(normalizeVariantsState(variantsPanelState()).tab).toBe('find');
  });

  it('reaches the panel through the settings bridge', async () => {
    applyParitySettings({ variants: { op: 'place', tab: 'genotype' } } as never);
    await new Promise(r => setTimeout(r, 0));
    expect(normalizeVariantsState(variantsPanelState()).tab).toBe('genotype');
  });
});

describe('group_by_genotype / split_by_genotype', () => {
  it('groups each dataset\'s panel by the reply the notebook computed', async () => {
    const why = await applyVariantsUpdate({ op: 'genotype', action: 'group', title: 'INS 400 + C>A', result: result() });
    expect(why).toBeNull();
    const last = useGenotypeStore.getState().last;
    expect(last).toMatchObject({ action: 'group', origin: 'genotype', title: 'INS 400 + C>A' });
    expect(last?.message).toMatch(/^Grouped the reads by INS 400 \+ C>A/);
  });

  it('opens one panel per named group per dataset (the pooled split), the other groups closed', async () => {
    const why = await applyVariantsUpdate({ op: 'genotype', action: 'split', title: 't', result: result(), group_keys: ['-|A'] });
    expect(why).toBeNull();
    const made = useBrowserStore.getState().panels.filter(p => p.readSubset);
    expect(made.map(p => p.datasetId).sort()).toEqual(['a', 'b']);
    expect(useGenotypeStore.getState().last?.message).toMatch(/Opened the panels of 1 genotype group by t/);
  });

  it('says why when nothing is ticked', async () => {
    const why = await applyVariantsUpdate({ op: 'genotype', action: 'split', title: 't', result: result(), group_keys: [] });
    expect(why).toMatch(/Tick at least one group/);
  });

  it('acknowledges what it did to the notebook, with the panels it opened (audit 63 D-24)', async () => {
    resetVariantsOpAcks();
    await applyVariantsUpdate({ op: 'genotype', action: 'split', title: 't', result: result(), group_keys: ['-|A'], op_id: 'op1' });
    await applyVariantsUpdate({ op: 'genotype', action: 'split', title: 't', result: result(), group_keys: [], op_id: 'op2' });
    const [ok, refused] = variantsOpAcks();
    const made = useBrowserStore.getState().panels.filter(p => p.readSubset?.groupId === ok.split_id).map(p => p.id);
    expect(ok).toMatchObject({ op_id: 'op1', action: 'split', ok: true, message: null, group_keys: ['-|A'] });
    expect(ok.panel_ids).toEqual(made);
    expect(made.length).toBe(2);
    expect(refused).toMatchObject({ op_id: 'op2', ok: false });
    expect(String(refused.message)).toMatch(/Tick at least one group/);
    expect((variantsSnapshot().ops as unknown[]).length).toBe(2);
  });

  it('acknowledges only the groups that opened panels, never an empty one it was asked for (Codex audit 63 m2 #10)', async () => {
    resetVariantsOpAcks();
    const r = result();
    // a combination no read of either dataset holds (the engine lists it with count 0)
    r.table = [...r.table, { key: '+|A', label: 'INS+ · A', kind: 'combo', alleles: ['+', 'A'], counts: { a: 0, b: 0 }, shares: { a: 0, b: 0 } }] as never;
    for (const d of r.datasets) d.groups = [...d.groups, { id: 3, key: '+|A', label: 'INS+ · A', alleles: ['+', 'A'], count: 0, kind: 'combo' }] as never;
    await applyVariantsUpdate({ op: 'genotype', action: 'split', title: 't', result: r, group_keys: ['-|A', '+|A'], op_id: 'op3' });
    const [ack] = variantsOpAcks();
    expect(ack).toMatchObject({ op_id: 'op3', ok: true, group_keys: ['-|A'], requested_keys: ['-|A', '+|A'] });
    expect((ack.panel_ids as string[]).length).toBe(2);
    expect(useGenotypeStore.getState().last?.message).toMatch(/Opened the panels of 1 genotype group by t/);
  });
});

describe('get_variants_state read scope (Codex audit 63 m2 #6)', () => {
  it('publishes a panel kept to a subset (and an empty one), not a panel showing every read', () => {
    useBrowserStore.setState({ filteredReadIds: { a: new Set(['r1', 'r2']), b: new Set<string>() } } as never);
    expect(variantsSnapshot().read_scope).toEqual({ a: { read_ids: ['r1', 'r2'], chrom: 'chrSV' }, b: { read_ids: [], chrom: 'chrSV' } });
    useBrowserStore.setState({ filteredReadIds: {} } as never);
    expect(variantsSnapshot().read_scope).toEqual({});
  });
});

describe('get_variants_state SNP channel ticks (Codex audit 63 G4 #11)', () => {
  it('publishes the channel-only ticks with their chromosomes and datasets (Genotype inputs for the notebook)', async () => {
    useBrowserStore.setState(s => ({ panels: [...s.panels, { id: 'v', contentType: 'variants', variants: { selected: ['5:snv:A/G', '500:ins:ref/+2'],
      selectedOn: { '5:snv:A/G': ['chrSV'] }, selectedIn: { '500:ins:ref/+2': ['a'] } } }] }) as never);
    expect(variantsSnapshot().snp_ticks).toEqual([{ id: '5:snv:A/G', chroms: ['chrSV'], datasets: [] },
      { id: '500:ins:ref/+2', chroms: [], datasets: ['a'] }]);
  });
});
