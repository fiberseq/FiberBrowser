/** Sessions from before the one Variants panel (3.2.1, design §5.1): the Insertion lens merge, graph and difference
 * state, panel memory, the 3.2.0-reader dual-write, and the classic layout (no merge). */
import '../testSetup';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { applyImportedState, collectFrontendState } from '../../api/session';
import { setVariantsClassic } from './variantsClassicFlag';
import { setHubWorkspaceEnabled, hubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { setHubFindParam } from '../hub/findParams';
import { rememberedPanelFields, resetPanelMemory } from '../panelMemory';
import { migrateSavedState } from '../../plugins/registry';
import { openVariantsHitLink } from './variantsOpeners';
import {
  INSERTION_LENS_PANEL, VARIANTS_LAYOUT_KEY, VARIANTS_LEGACY_MARK, legacyVariantsPanelsForSave, mergeLivePanels, migrateVariantsIfOn,
  migrateVariantsState, split30VariantsLens,
} from './variantsMigration';

type Rec = Record<string, any>;
const dir = resolve(process.cwd(), '../../tests/fixtures/sessions');
const fixture = (name: string): Rec => JSON.parse(readFileSync(resolve(dir, name), 'utf8'));
const plain = <T,>(v: T): T => JSON.parse(JSON.stringify(v));

const LENS = { datasetId: 'ds1', chrom: 'chrT', pos: 400, ref: 400, len: 70, tolerance: 50, lenMin: 56, lenMax: 84, flank: 1000 };
const IDENTIFY = { 'ds1:400:70': { result: { families: [] } } };
const panel = (id: string, contentType: string, extra: Rec = {}): Rec => ({ id, contentType, datasetId: null, subTracks: [], collapsed: false, layoutRow: 0, ...extra });
const dataset = panel('p-ds', 'dataset', { datasetId: 'ds1' });
const variants = (v: Rec, extra: Rec = {}) => panel('panel-variants', 'variants', { variants: v, ...extra });
const lens = (extra: Rec = {}) => panel('panel-insertion-lens', INSERTION_LENS_PANEL, { insertionLens: LENS, ...extra });
const migrate = (state: Rec) => migrateVariantsState(plain(state));
const only = (state: Rec) => state.panels.filter((p: Rec) => p.contentType === 'variants' || p.contentType === INSERTION_LENS_PANEL);

const GRAPH_OPEN = { panelId: 'panel-graph-view', label: 'Insertion +310 bp',
  ref: { registrationId: 'demo-graph', revisions: { package: 'p1', graph: 'g1', db: 'd1', maps: 'm1' }, target: 'ref_chrT', contig: 'chrT', position: 600,
    id: 'ins:ref_chrT:600-600:0123abcd', bp: 310 } };
const GRAPH_SELECTION = { schema: 1, kind: 'graph-difference', what: 'insertion', panelId: 'panel-graph-view', registrationId: 'demo-graph',
  revisions: { package: 'p1', graph: 'g1', db: 'd1', maps: 'm1' }, targetBinding: 'ref_chrT', targetReference: null, contig: 'chrT',
  target: { start: 600, end: 600 }, locusKey: 'g12', selectedAllele: null, alleles: [{ id: 'a1', paths: ['hap1'], bp: 310, source: [] }],
  base: null, unavailable: [], occurrence: null, complete: true, provenance: 'direct', canonical: null };
const GRAPH_SET = `browser:graph:demo-graph:${JSON.stringify(GRAPH_SELECTION.revisions)}:ref_chrT`;
const DIFF_SELECTION = { datasetId: 'lifted', panelId: 'p-lift', viewKey: 'k', chrom: 'chrT', inspect: true,
  difference: { id: 'd7', hap: 'h1', hap_label: 'hap1', kind: 'insertion', reason: '', source: 'assembly', t_start: 600, t_end: 600, ref_bp: 0, alt_bp: 310,
    chain: null, strand: null, src: { contig: null, start: null, end: null }, grch38: null, alt: null } };

const initial = useBrowserStore.getState();
beforeEach(() => {
  localStorage.clear();
  setVariantsClassic(false, false);
  setHubFindParam('sessionLegacyPanels', true, false);
  resetPanelMemory();
  useBrowserStore.setState({ panels: [], fullViewPanelId: null, _historyStack: [], _historyPointer: -1 } as never);
});
afterEach(() => {
  setVariantsClassic(false, false);
  if (!hubWorkspaceEnabled()) setHubWorkspaceEnabled(true, false);
  useBrowserStore.setState(initial, true);
});

describe('each panel type', () => {
  it('an Insertion lens panel alone becomes Variants › Inspect › Reads on its insertion (focus = the insertion)', () => {
    const { state, changed } = migrate({ panels: [dataset, lens()] });
    expect(changed).toBe(true);
    expect(state.panels.map((p: Rec) => [p.id, p.contentType])).toEqual([['p-ds', 'dataset'], ['panel-variants', 'variants']]);
    const v = state.panels[1];
    expect(v.insertionLens).toEqual(LENS);
    expect(v.variants).toMatchObject({ tab: 'inspect', inspect: { view: 'reads' }, focus: { kind: 'sv', id: 'I:400:70', datasetId: 'ds1', chrom: 'chrT' } });
    expect(v.variants.focus.variantKey).toMatch(/^chrT\|ins\|400\|/);
    expect(v.variants.dots).toBeUndefined();
    expect(state[VARIANTS_LAYOUT_KEY]).toBe('tabs');
  });

  it('a lens panel holding only an Identify result opens Inspect › Sequence', () => {
    const { state } = migrate({ panels: [panel('panel-insertion-lens', INSERTION_LENS_PANEL, { insertionIdentify: IDENTIFY })] });
    expect(state.panels[0]).toMatchObject({ contentType: 'variants', insertionIdentify: IDENTIFY, variants: { tab: 'inspect', inspect: { view: 'sequence' } } });
  });

  it('a Variants panel alone is left exactly as it was (a 3.2.0 tab too); graph-view panels are unchanged', () => {
    for (const tab of ['snps', 'combos', 'svs', 'find', 'genotype']) {
      const state = { panels: [dataset, variants({ tab, datasetId: 'ds1' }), panel('panel-graph-view', 'graph-view', { graphView: { x: 1 } })] };
      const r = migrateVariantsState(state);
      expect(r.changed).toBe(false);
      expect(r.state).toBe(state);
    }
  });

  it('maps each 3.2.0 tab of the shown panel (snps, svs → Find with the kind; combos → Genotype; lens → Inspect)', () => {
    const cases: [string, Rec][] = [['snps', { tab: 'find', findKind: 'snps' }], ['svs', { tab: 'find', findKind: 'svs' }], ['insertions', { tab: 'find', findKind: 'insertions' }],
      ['combos', { tab: 'genotype' }], ['lens', { tab: 'inspect', inspect: { view: 'reads' } }], ['identify', { tab: 'inspect', inspect: { view: 'sequence' } }]];
    for (const [tab, want] of cases) {
      const { state } = migrate({ panels: [variants({ tab, datasetId: 'ds1' }), lens({ collapsed: true })], fullViewPanelId: 'panel-variants' });
      expect(only(state)).toHaveLength(1);
      expect(state.panels[0].variants, tab).toMatchObject(want);
    }
  });
});

describe('both panels open', () => {
  it('the focused lens: one panel at its place, Inspect › Reads, a dot on Find (SVs kept), the full view and selection follow', () => {
    const { state } = migrate({
      panels: [variants({ tab: 'svs', datasetId: 'ds1' }), dataset, lens()],
      fullViewPanelId: 'panel-insertion-lens', selectedPanelIds: ['panel-insertion-lens', 'p-ds'],
      supplementalUiState: { selectedPanelIds: ['panel-insertion-lens'] },
    });
    expect(state.panels.map((p: Rec) => p.id)).toEqual(['p-ds', 'panel-variants']);
    expect(state.panels[1].variants).toMatchObject({ tab: 'inspect', inspect: { view: 'reads' }, findKind: 'svs', dots: ['find'], datasetId: 'ds1' });
    expect(state.fullViewPanelId).toBe('panel-variants');
    expect(state.selectedPanelIds).toEqual(['panel-variants', 'p-ds']);
    expect(state.supplementalUiState.selectedPanelIds).toEqual(['panel-variants']);
  });

  it('the focused Variants panel (Combinations): Genotype, a dot on Inspect, the lens insertion kept as the focus', () => {
    const { state } = migrate({ panels: [dataset, lens(), variants({ tab: 'combos' })], fullViewPanelId: 'panel-variants' });
    expect(state.panels.map((p: Rec) => p.id)).toEqual(['p-ds', 'panel-variants']);
    const v = state.panels[1];
    expect(v.variants).toMatchObject({ tab: 'genotype', dots: ['inspect'], inspect: { view: 'reads' }, focus: { id: 'I:400:70' } });
    expect(v.insertionLens).toEqual(LENS);
    expect(state.fullViewPanelId).toBe('panel-variants');
  });

  it('nothing focused: the right-most open panel holding something decides (a minimized lens does not)', () => {
    const right = migrate({ panels: [variants({ tab: 'snps', datasetId: 'ds1' }), lens()] }).state;
    expect(right.panels[0].variants).toMatchObject({ tab: 'inspect', dots: ['find'] });
    expect(right.panels[0].id).toBe('panel-variants');
    const minimized = migrate({ panels: [variants({ tab: 'snps', datasetId: 'ds1' }), lens({ collapsed: true })] }).state;
    expect(minimized.panels[0].variants).toMatchObject({ tab: 'find', findKind: 'snps', dots: ['inspect'] });
    expect(minimized.panels[0].collapsed).toBe(false);
    const leftLens = migrate({ panels: [lens(), dataset, variants({ tab: 'combos' })] }).state;
    expect(leftLens.panels.map((p: Rec) => p.id)).toEqual(['p-ds', 'panel-variants']);
    expect(leftLens.panels[1].variants).toMatchObject({ tab: 'genotype', dots: ['inspect'] });
  });

  it('the merged panel takes the shown panel\'s place in the layout (row, column, shares, dock), not only its order', () => {
    const { state } = migrate({ panels: [variants({ tab: 'snps' }, { layoutRow: 1, layoutColumn: 2, widthFraction: 0.3, dock: 'beside' }),
      lens({ layoutRow: 0, heightFraction: 0.5 })], fullViewPanelId: 'panel-insertion-lens' });
    expect(state.panels[0]).toMatchObject({ id: 'panel-variants', layoutRow: 0, heightFraction: 0.5 });
    expect(state.panels[0].layoutColumn).toBeUndefined();
    expect(state.panels[0].widthFraction).toBeUndefined();
    expect(state.panels[0].dock).toBeUndefined();
  });

  it('an empty lens panel decides nothing: it goes, the Variants panel stays as it was (the 3.0.1 corpus file)', () => {
    const session = fixture('301-variants.json');
    const { state } = migrate(session.frontend);
    expect(state.panels.map((p: Rec) => p.contentType)).toEqual(['dataset', 'variants']);
    expect(state.panels[1]).toEqual(session.frontend.panels[1]);
  });

  it('the lens\'s own evidence boxes become the one policy when the Variants panel has none', () => {
    const { state } = migrate({ panels: [variants({ tab: 'snps' }), lens({ insertionLens: { ...LENS, includePutative: false, includeAmbiguous: true } })] });
    expect(state.panels[0].variants).toMatchObject({ policy: { includePutative: false, includeAmbiguous: true, includeConflicting: false },
      includePutative: false, includeAmbiguous: true, includeConflicting: false });
    const own = migrate({ panels: [variants({ tab: 'svs', includeConflicting: true }), lens({ insertionLens: { ...LENS, includePutative: false } })] }).state;
    expect(own.panels[0].variants.policy).toMatchObject({ includePutative: true, includeConflicting: true });
  });
});

describe('3.0 lens-in-Variants (the 3.0 migration runs first)', () => {
  it('a 3.0 Variants panel on SNPs with the lens: one 3.2.1 panel, Find › SNPs, the lens state kept, Inspect dotted', () => {
    const p30 = variants({ tab: 'snps', datasetId: 'ds1', selected: ['150:snv:A/T'] }, { insertionLens: LENS, insertionIdentify: IDENTIFY });
    expect(split30VariantsLens(p30 as never)).toHaveLength(2);
    const { state } = migrate({ panels: [dataset, p30], fullViewPanelId: 'panel-variants' });
    expect(state.panels.map((p: Rec) => [p.id, p.contentType])).toEqual([['p-ds', 'dataset'], ['panel-variants', 'variants']]);
    expect(state.panels[1]).toMatchObject({ insertionLens: LENS, insertionIdentify: IDENTIFY,
      variants: { tab: 'find', findKind: 'snps', selected: ['150:snv:A/T'], dots: ['inspect'], focus: { id: 'I:400:70' } } });
    // The registered 3.0 migration leaves the result alone (V1's guard).
    expect(split30VariantsLens(state.panels[1])).toBeNull();
  });

  it('a 3.0 Variants panel on its lens tab: Inspect › Reads, Find dotted', () => {
    const p30 = variants({ tab: 'lens', datasetId: 'ds1', selected: ['x'] }, { insertionLens: LENS });
    const { state } = migrate({ panels: [p30] });
    expect(only(state)).toHaveLength(1);
    expect(state.panels[0]).toMatchObject({ id: 'panel-variants', insertionLens: LENS, variants: { tab: 'inspect', inspect: { view: 'reads' }, dots: ['find'] } });
  });
});

describe('graph and differences (sessions from before 3.2.1)', () => {
  it('an open graph Quantify card → Variants › Compare on that insertion (a Variants panel is opened; the card keeps its state)', () => {
    const graphQuant = { version: 1, settings: {}, spec: {}, open: GRAPH_OPEN };
    const { state } = migrate({ panels: [dataset, panel('panel-graph-view', 'graph-view', { graphView: {} })], graphQuant });
    expect(state.panels.map((p: Rec) => p.contentType)).toEqual(['dataset', 'graph-view', 'variants']);
    const v = state.panels[2].variants;
    expect(v).toMatchObject({ tab: 'compare', compare: { graph: GRAPH_OPEN },
      focus: { kind: 'graph-bubble', id: GRAPH_OPEN.ref.id, chrom: 'chrT', start: 600, end: 600, label: GRAPH_OPEN.label } });
    expect(v.focus.variantKey).toMatch(/^chrT\|ins\|600\|/);
    expect(state.graphQuant).toEqual(graphQuant);
    expect(state.panels[2].collapsed).toBe(false);
  });

  it('a saved graph selection being inspected → Inspect › Graph; selected but not inspected: nothing', () => {
    const { state } = migrate({ panels: [dataset], graphSelection: GRAPH_SELECTION, graphInspect: true });
    expect(state.panels[1].variants).toMatchObject({ tab: 'inspect', inspect: { view: 'graph' }, focus: { kind: 'graph-bubble', id: `${GRAPH_SET}:g12`, source: GRAPH_SET, start: 600 } });
    expect(state.graphSelection).toEqual(GRAPH_SELECTION);
    expect(migrateVariantsState({ panels: [dataset], graphSelection: GRAPH_SELECTION, graphInspect: false }).changed).toBe(false);
  });

  it('an inspected difference → Inspect › Evidence on it', () => {
    const { state } = migrate({ panels: [dataset], differencesSession: { schema: 1, targets: {}, selectionSnapshot: DIFF_SELECTION } });
    expect(state.panels[1].variants).toMatchObject({ tab: 'inspect', inspect: { view: 'evidence' },
      focus: { kind: 'var-diff', id: 'd7', source: 'browser:diff:lifted', datasetId: 'lifted', chrom: 'chrT', start: 600, end: 600 } });
    expect(migrateVariantsState({ panels: [dataset], differencesSession: { selectionSnapshot: { ...DIFF_SELECTION, inspect: false } } }).changed).toBe(false);
  });

  it('a focused merged panel wins the tab; the floating surfaces get dots (the 3.2.0 fixture)', () => {
    const session = fixture('320-variants-lens-graph.json');
    const { state } = migrate(session.frontend);
    expect(state.panels.map((p: Rec) => [p.id, p.contentType])).toEqual([['panel-dataset', 'dataset'], ['panel-variants', 'variants'], ['panel-graph-view', 'graph-view']]);
    const v = state.panels[1];
    // The focus is the lens's insertion (Inspect's); Compare keeps the graph insertion it is on.
    expect(v.variants).toMatchObject({ tab: 'genotype', compare: { graph: session.frontend.graphQuant.open }, focus: { kind: 'sv', id: 'I:400:70' } });
    expect([...v.variants.dots].sort()).toEqual(['compare', 'inspect']);
    expect(v.insertionLens).toEqual(session.frontend.panels[2].insertionLens);
    expect(state.fullViewPanelId).toBe('panel-variants');
  });

  it('no focused panel: Compare, then Graph, then Evidence, then the panels', () => {
    const { state } = migrate({ panels: [variants({ tab: 'snps' }), lens()], graphQuant: { open: GRAPH_OPEN }, graphSelection: GRAPH_SELECTION,
      graphInspect: true, differencesSession: { selectionSnapshot: DIFF_SELECTION } });
    const v = state.panels[0].variants;
    expect(v.tab).toBe('compare');
    expect([...v.dots].sort()).toEqual(['find', 'inspect']);
    expect(v.inspect).toEqual({ view: 'graph' });
  });

  it('a 3.2.1 state (stamped) is never mapped again, so a later reload keeps the tab the user chose', () => {
    const state = { panels: [variants({ tab: 'find', findKind: 'svs' })], graphQuant: { open: GRAPH_OPEN }, [VARIANTS_LAYOUT_KEY]: 'tabs' };
    expect(migrateVariantsState(state).state).toBe(state);
    expect(migrateVariantsState({ ...state, [VARIANTS_LAYOUT_KEY]: 'classic' }).changed).toBe(true);
  });
});

describe('idempotence', () => {
  const cases: [string, Rec][] = [
    ['lens only', { panels: [dataset, lens()] }],
    ['both, lens focused', { panels: [variants({ tab: 'svs' }), lens()], fullViewPanelId: 'panel-insertion-lens' }],
    ['both, nothing focused', { panels: [variants({ tab: 'combos' }), lens()] }],
    ['3.0 panel', { panels: [variants({ tab: 'snps', selected: ['a'] }, { insertionLens: LENS })] }],
    ['graph quant', { panels: [dataset], graphQuant: { open: GRAPH_OPEN } }],
    ['graph selection', { panels: [dataset], graphSelection: GRAPH_SELECTION, graphInspect: true }],
    ['difference', { panels: [dataset], differencesSession: { selectionSnapshot: DIFF_SELECTION } }],
    ['3.1.1 fixture', fixture('311-variants-lens.json').frontend],
    ['3.2.0 fixture', fixture('320-variants-lens-graph.json').frontend],
    ['3.0.1 fixture', fixture('301-variants.json').frontend],
  ];
  it.each(cases)('%s: migrating twice changes nothing', (_name, state) => {
    const once = migrate(state).state;
    const twice = migrateVariantsState(plain(once));
    expect(twice.changed).toBe(false);
    expect(twice.state).toEqual(once);
  });

  it('history snapshots are migrated too', () => {
    const { state } = migrate({ panels: [dataset], historySnapshots: [{ label: 'x', state: { panels: [variants({ tab: 'snps' }), lens()] } }] });
    expect(only(state.historySnapshots[0].state).map((p: Rec) => p.contentType)).toEqual(['variants']);
    expect(migrateVariantsState(state).changed).toBe(false);
  });
});

describe('restore wiring', () => {
  const restore = (frontend: Rec) => applyImportedState({ success: true, datasets: [], overlays: [], has_fasta: false, frontend: plain(frontend),
    viewport: { chrom: 'chrT', start: 100, end: 900 } } as never);
  const store = () => useBrowserStore.getState();

  it('the 3.1.1 fixture opens as one Variants panel at Inspect › Reads with Find dotted (the hub workspace off too)', () => {
    for (const hub of [true, false]) {
      setHubWorkspaceEnabled(hub, false);
      restore(fixture('311-variants-lens.json').frontend);
      expect(store().panels.map(p => p.contentType), `hub ${hub}`).toEqual(['dataset', 'variants']);
      const v = store().panels[1];
      expect(v.variants).toMatchObject({ tab: 'inspect', inspect: { view: 'reads' }, findKind: 'svs', dots: ['find'], focus: { id: 'I:400:70' } });
      expect(store().fullViewPanelId).toBe('panel-variants');
    }
  });

  it('classic layout: no merge (both panels restore as in 3.2.0); the wiring function is a no-op', () => {
    setVariantsClassic(true, false);
    const frontend = fixture('311-variants-lens.json').frontend;
    expect(migrateVariantsIfOn(frontend)).toBe(frontend);
    expect(migrateSavedState(frontend)).toBe(frontend);
    restore(frontend);
    expect(store().panels.map(p => p.contentType)).toEqual(['dataset', 'variants', INSERTION_LENS_PANEL]);
    expect(store().panels[1].variants).toMatchObject({ tab: 'svs' });
  });

  it('after a migrated load, a hub hit link (var.sv) still lands in the one panel at Inspect with the hit as the focus', () => {
    restore(fixture('320-variants-lens-graph.json').frontend);
    const focus = { kind: 'sv', source: 'sample-a', id: 'I:400:70', datasetId: 'sample-a', chrom: 'chrT', start: 400, end: 401 };
    expect(openVariantsHitLink({ focus })).toBe(true);
    const vs = store().panels.filter(p => p.contentType === 'variants');
    expect(vs).toHaveLength(1);
    expect(store().panels.some(p => p.contentType === INSERTION_LENS_PANEL)).toBe(false);
    expect(vs[0].variants).toMatchObject({ tab: 'inspect', inspect: { view: 'reads' }, focus: { id: 'I:400:70', datasetId: 'sample-a' } });
    expect(vs[0].insertionLens).toMatchObject({ ref: 400, len: 70 });
  });

  it('undo snapshots and crash recovery run it through the registered whole-state migration', () => {
    const r = migrateSavedState(plain({ panels: [dataset, lens()] }));
    expect(only(r).map((p: Rec) => p.contentType)).toEqual(['variants']);
  });
});

describe('3.2.0 readers (sessionLegacyPanels dual-write)', () => {
  /** FiberBrowser 3.2.0's own 3.0 migration (b4bb4c0fe, insertion/register.tsx), frozen: no 3.2.1 guard. */
  function release320Split(panel: Rec): Rec | Rec[] | null {
    if (panel.contentType !== 'variants') return null;
    const { insertionLens, insertionIdentify, variants: vs, ...rest } = panel;
    if (insertionLens == null && insertionIdentify == null) return null;
    const onLens = vs?.tab === 'lens' || (!vs?.tab && insertionLens != null);
    const l = { ...rest, contentType: 'insertion-lens', ...(insertionLens != null ? { insertionLens } : {}), ...(insertionIdentify != null ? { insertionIdentify } : {}) };
    const { tab: _tab, ...variantsState } = vs ?? {};
    const hasVariants = Object.keys(variantsState).length > 0;
    const snps = { ...rest, contentType: 'variants', ...(hasVariants ? { variants: variantsState } : {}) };
    if (onLens) return hasVariants ? [l, { ...snps, id: `${String(panel.id)}-variants`, collapsed: true }] : l;
    return [snps, { ...l, id: `${String(panel.id)}-lens`, collapsed: true }];
  }
  const as320 = (panels: Rec[]) => panels.flatMap(p => { const r = release320Split(p); return r == null ? [p] : Array.isArray(r) ? r : [r]; });

  const host = () => variants({ tab: 'inspect', inspect: { view: 'reads' }, findKind: 'svs', dots: ['find'], focus: { kind: 'sv', id: 'I:400:70' } },
    { insertionLens: LENS, insertionIdentify: IDENTIFY });

  it('a save whose Inspect holds an insertion carries a minimized lens panel (marked) after Variants; 3.2.0 shows one lens', () => {
    const saved = legacyVariantsPanelsForSave({ panels: [dataset, host()] });
    expect(saved.panels.map((p: Rec) => [p.id, p.contentType, p.collapsed, p[VARIANTS_LEGACY_MARK] ?? false])).toEqual([
      ['p-ds', 'dataset', false, false], ['panel-variants', 'variants', false, false], ['panel-insertion-lens', INSERTION_LENS_PANEL, true, true]]);
    expect(saved.panels[1].insertionLens).toBeUndefined();
    expect(saved.panels[2]).toMatchObject({ insertionLens: LENS, insertionIdentify: IDENTIFY });
    // 3.2.0 restores it: Variants unsplit, one lens panel with the insertion.
    const in320 = as320(saved.panels);
    expect(in320.map((p: Rec) => p.contentType)).toEqual(['dataset', 'variants', 'insertion-lens']);
    // Without the dual-write, 3.2.0 would split the lens off itself (the reason the Variants copy moves).
    expect(as320([host()]).map((p: Rec) => p.contentType)).toEqual(['variants', 'insertion-lens']);
    // No insertion (a seek, nothing): nothing written.
    const plainVariants = { panels: [variants({ tab: 'find' })] };
    expect(legacyVariantsPanelsForSave(plainVariants)).toBe(plainVariants);
  });

  it('a 3.2.1 reload merges it back: same panel, tab, dots and focus; repeated save/load never duplicates', () => {
    let state: Rec = { panels: [dataset, host()], [VARIANTS_LAYOUT_KEY]: 'tabs' };
    for (let i = 0; i < 3; i++) {
      const saved = legacyVariantsPanelsForSave(plain(state));
      expect(saved.panels.filter((p: Rec) => p.contentType === INSERTION_LENS_PANEL)).toHaveLength(1);
      state = migrateVariantsState(saved).state;
      expect(state.panels).toEqual([dataset, host()]);
    }
  });

  it('the legacy panel decides no tab and adds no dot; the Variants panel\'s own lens wins over it', () => {
    const stale = { ...LENS, ref: 999 };
    const { state } = migrate({ panels: [variants({ tab: 'find', findKind: 'snps' }, { insertionLens: LENS }),
      lens({ collapsed: false, insertionLens: stale, [VARIANTS_LEGACY_MARK]: true })], fullViewPanelId: 'panel-insertion-lens' });
    expect(only(state)).toHaveLength(1);
    expect(state.panels[0].insertionLens).toEqual(LENS);
    expect(state.panels[0].variants.tab).toBe('find');
    expect(state.panels[0].variants.dots).toBeUndefined();
  });

  it('the app\'s save: collectFrontendState writes it with the layout stamp; off with sessionLegacyPanels off or classic', () => {
    useBrowserStore.setState({ panels: [dataset, host()] } as never);
    const saved = collectFrontendState() as Rec;
    expect(saved[VARIANTS_LAYOUT_KEY]).toBe('tabs');
    expect(saved.panels.map((p: Rec) => p.contentType)).toEqual(['dataset', 'variants', INSERTION_LENS_PANEL]);
    setHubFindParam('sessionLegacyPanels', false, false);
    expect((collectFrontendState() as Rec).panels.map((p: Rec) => p.contentType)).toEqual(['dataset', 'variants']);
    setHubFindParam('sessionLegacyPanels', true, false);
    setVariantsClassic(true, false);
    const classic = collectFrontendState() as Rec;
    expect(classic[VARIANTS_LAYOUT_KEY]).toBe('classic');
    expect(classic.panels.map((p: Rec) => p.contentType)).toEqual(['dataset', 'variants']);
  });

  it('save → load in the app round-trips (3.2.1 → 3.2.0 shape → 3.2.1)', () => {
    useBrowserStore.setState({ panels: [dataset, host()] } as never);
    const saved = plain(collectFrontendState()) as Rec;
    useBrowserStore.setState({ panels: [] } as never);
    applyImportedState({ success: true, datasets: [], overlays: [], has_fasta: false, frontend: saved, viewport: { chrom: 'chrT', start: 100, end: 900 } } as never);
    const panels = useBrowserStore.getState().panels;
    expect(panels.map(p => p.contentType)).toEqual(['dataset', 'variants']);
    expect(panels[1]).toMatchObject({ insertionLens: LENS, insertionIdentify: IDENTIFY, variants: { tab: 'inspect', dots: ['find'] } });
  });
});

describe('panel memory', () => {
  it('what the lens panel kept on this page moves to Variants once (not under the classic layout)', () => {
    useBrowserStore.setState({ datasets: [{ id: 'ds1', paths: ['/x.bam'], data_type: 'bam' }] } as never);
    setVariantsClassic(true, false);
    useBrowserStore.setState({ panels: [dataset, lens({ insertionIdentify: IDENTIFY })] } as never);
    useBrowserStore.setState({ panels: [dataset] } as never);
    expect(rememberedPanelFields(INSERTION_LENS_PANEL)).toMatchObject({ insertionLens: LENS });
    // Classic: it stays with the lens.
    expect(rememberedPanelFields('variants')).toBeNull();
    expect(rememberedPanelFields(INSERTION_LENS_PANEL)).not.toBeNull();
    setVariantsClassic(false, false);
    expect(rememberedPanelFields('variants')).toMatchObject({ insertionLens: LENS, insertionIdentify: IDENTIFY });
    expect(rememberedPanelFields(INSERTION_LENS_PANEL)).toBeNull();
    // Once: Variants keeps it, nothing comes back to the lens.
    expect(rememberedPanelFields('variants')).toMatchObject({ insertionLens: LENS });
  });
});

describe('the classic layout turned off in the page', () => {
  it('merges the open lens panel into Variants (the full view follows)', () => {
    setVariantsClassic(true, false);
    useBrowserStore.setState({ panels: [dataset, variants({ tab: 'snps' }), lens()], fullViewPanelId: 'panel-insertion-lens' } as never);
    expect(mergeLivePanels()).toBe(true);
    const s = useBrowserStore.getState();
    expect(s.panels.map(p => p.contentType)).toEqual(['dataset', 'variants']);
    expect(s.panels[1].variants).toMatchObject({ tab: 'inspect', dots: ['find'] });
    expect(s.fullViewPanelId).toBe('panel-variants');
    expect(mergeLivePanels()).toBe(false);
  });
});
