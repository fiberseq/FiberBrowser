/**
 * Session migration of the Find panels into the hub (HUB_32 P4b): each type, combinations, two nucleosome panels
 * (two analyses, both set ids resolve), the focus tie-break, idempotence (with the legacy dual-write), the lab pack
 * absent, the hidden hub tile, the undo history, and that the full window is never opened.
 */
import { describe, expect, it } from 'vitest';
import { HIDDEN_HUB_NOTICE, LEGACY_MARK, TRANSCRIPTION_NOTICE, legacyFindPanelsForSave, migrateFindState } from './hubMigration';
import { normalizeHub } from './hubState';
import { geoSetId } from '../nucleosomes/geoHub';

type Rec = Record<string, any>;
const ds = (id: string, layoutRow = 0): Rec => ({ id, contentType: 'dataset', datasetId: id, subTracks: [], collapsed: false, linkGroup: null, layoutRow });
const panel = (id: string, contentType: string, extra: Rec = {}): Rec => ({ id, contentType, datasetId: null, subTracks: [], collapsed: false, linkGroup: null, layoutRow: 0, ...extra });
const ON = { nfrPack: true };
const types = (s: Rec) => s.panels.map((p: Rec) => p.contentType);

describe('each Find panel type becomes the docked hub at its tab', () => {
  for (const [type, tab] of [['footprint-analysis', 'footprints'], ['accessibility', 'nfrs'], ['nucleosomes', 'nucleosomes']] as const) {
    it(type, () => {
      const r = migrateFindState({ panels: [ds('d1'), panel('p1', type, { width: 420, dock: 'side' })], featureHub: { ui: {} } }, ON);
      expect(r.changed).toBe(true);
      expect(types(r.state)).toEqual(['dataset', 'feature-hub']);
      const hub = r.state.panels[1];
      // It takes the migrated panel's place and layout, and is never the full window.
      expect(hub).toMatchObject({ id: 'panel-feature-hub', width: 420, dock: 'side', collapsed: false });
      expect(r.state.featureHub.ui.tab).toBe(tab);
      expect(r.state.fullViewPanelId).toBeUndefined();
      expect(r.state.featureHub.find.dots).toBeUndefined();
    });
  }
});

describe('the Transcription panel (removed in 3.2 P8) becomes Find › State rules', () => {
  it('a session with the panel open: the docked hub at State rules, the gene as a picked TSS anchor, and a notice', () => {
    const r = migrateFindState({ panels: [ds('d1'), panel('tx', 'transcription-state', { width: 380 })], featureHub: { ui: {} },
      relativeGene: { id: 'G1', name: 'GENEX' }, relativeTSS: 47_515_000, transcriptionStateFilters: { paused: true, elongating: false } }, ON);
    expect(r.changed).toBe(true);
    expect(types(r.state)).toEqual(['dataset', 'feature-hub']);
    expect(r.state.panels[1]).toMatchObject({ id: 'panel-feature-hub', width: 380, collapsed: false });
    expect(r.state.featureHub.ui.tab).toBe('state-rules');
    expect(r.state.stateRules).toMatchObject({ anchorMode: 'picked', kinds: ['tss'], pickedGenes: ['GENEX'] });
    expect(r.notices[0]).toBe(TRANSCRIPTION_NOTICE);
    expect(r.notices.join(' ')).toMatch(/GENEX TSS/);
    expect(r.notices.join(' ')).toMatch(/1 Transcription state filter was not carried over/);
    // Never the full window; idempotent.
    expect(r.state.fullViewPanelId).toBeUndefined();
    const again = migrateFindState(r.state, ON);
    expect(again.changed).toBe(false);
  });

  it('without a gene: the genes in view as anchors; with Footprints focused, Footprints shows and State rules gets a dot', () => {
    const r = migrateFindState({ panels: [ds('d1'), panel('fp', 'footprint-analysis'), panel('tx', 'transcription-state')], featureHub: { ui: {} },
      fullViewPanelId: 'fp', stateRules: { anchorMode: 'genes' } }, ON);
    expect(types(r.state)).toEqual(['dataset', 'feature-hub']);
    expect(r.state.featureHub.ui.tab).toBe('footprints');
    expect(r.state.featureHub.find.dots).toEqual(['state-rules']);
    expect(r.state.stateRules.anchorMode).toBe('genes');
    expect(r.notices).toEqual([TRANSCRIPTION_NOTICE]);
  });
});

describe('combinations', () => {
  it('several panels: one hub at the first one\'s place; the right-most is shown, the others get a dot', () => {
    const r = migrateFindState({ panels: [panel('fp', 'footprint-analysis', { width: 300 }), ds('d1'), panel('nfr', 'accessibility'), panel('nuc', 'nucleosomes')],
      featureHub: { ui: { tab: 'combos' } } }, ON);
    expect(types(r.state)).toEqual(['feature-hub', 'dataset']);
    expect(r.state.panels[0].width).toBe(300);
    expect(r.state.featureHub.ui.tab).toBe('nucleosomes');
    expect(r.state.featureHub.find.dots).toEqual(['footprints', 'nfrs']);
  });

  it('an existing hub panel keeps its place; the migrated panels go', () => {
    const r = migrateFindState({ panels: [ds('d1'), panel('fp', 'footprint-analysis'), panel('panel-feature-hub', 'feature-hub', { width: 500 })], featureHub: { ui: {} } }, ON);
    expect(r.state.panels.map((p: Rec) => p.id)).toEqual(['d1', 'panel-feature-hub']);
    expect(r.state.panels[1].width).toBe(500);
    expect(r.state.featureHub.ui.tab).toBe('footprints');
  });

  it('a minimized hub opens when a live Find panel was open; a minimized Find panel leaves it minimized', () => {
    const r = migrateFindState({ panels: [ds('d1'), panel('h', 'feature-hub', { collapsed: true }), panel('fp', 'footprint-analysis')], featureHub: { ui: {} } }, ON);
    expect(r.state.panels[1]).toMatchObject({ id: 'h', collapsed: false });
    const m = migrateFindState({ panels: [ds('d1'), panel('h', 'feature-hub', { collapsed: true }), panel('fp', 'footprint-analysis', { collapsed: true })], featureHub: { ui: {} } }, ON);
    expect(m.state.panels[1]).toMatchObject({ id: 'h', collapsed: true });
  });

  it('focus tie-break: the focused (full view) panel wins over the right-most; the full view moves to the docked hub', () => {
    const r = migrateFindState({ panels: [ds('d1'), panel('fp', 'footprint-analysis'), panel('nuc', 'nucleosomes')], fullViewPanelId: 'fp',
      featureHub: { ui: {} }, supplementalUiState: { selectedPanelIds: ['fp', 'd1'] } }, ON);
    expect(r.state.featureHub.ui.tab).toBe('footprints');
    expect(r.state.featureHub.find.dots).toEqual(['nucleosomes']);
    expect(r.state.fullViewPanelId).toBe('panel-feature-hub');
    expect(r.state.supplementalUiState.selectedPanelIds).toEqual(['d1']);
  });

  it('a focused panel of another type leaves the right-most rule', () => {
    const r = migrateFindState({ panels: [ds('d1'), panel('nfr', 'accessibility'), panel('fp', 'footprint-analysis')], fullViewPanelId: 'd1', featureHub: { ui: {} } }, ON);
    expect(r.state.featureHub.ui.tab).toBe('footprints');
    expect(r.state.fullViewPanelId).toBe('d1');
  });
});

describe('nucleosome panels become analyses', () => {
  it('two panels: two analyses with their settings and ids, both geometry set ids resolve', () => {
    const a = { regularity: { view: 'charts', cohort: 'spanning' } }, b = { parameters: { min_nuc: 90 }, hidden: ['x'] };
    const r = migrateFindState({ panels: [ds('d1'), panel('panel-nucleosomes-1', 'nucleosomes', { nucleosomes: a }), panel('panel-nucleosomes-2', 'nucleosomes', { nucleosomes: b })],
      featureHub: { ui: {} } }, ON);
    const nuc = r.state.featureHub.find.nucleosomes;
    expect(nuc.analyses).toEqual([
      { id: 'panel-nucleosomes-1', label: 'Nucleosomes 1', config: a, legacyPanelId: 'panel-nucleosomes-1' },
      { id: 'panel-nucleosomes-2', label: 'Nucleosomes 2', config: b, legacyPanelId: 'panel-nucleosomes-2' },
    ]);
    expect(nuc.active).toBe('panel-nucleosomes-2');
    expect(nuc.analyses.map((x: Rec) => geoSetId(x.id))).toEqual(['browser:nuc-geometry:panel-nucleosomes-1', 'browser:nuc-geometry:panel-nucleosomes-2']);
    // The session normaliser keeps them.
    expect(normalizeHub(r.state.featureHub).find?.nucleosomes).toEqual(nuc);
  });

  it('one panel is "This view"; the focused nucleosome panel is the active analysis', () => {
    const one = migrateFindState({ panels: [panel('n1', 'nucleosomes')], featureHub: { ui: {} } }, ON);
    expect(one.state.featureHub.find.nucleosomes).toEqual({ active: 'n1', analyses: [{ id: 'n1', label: 'This view', config: {}, legacyPanelId: 'n1' }] });
    const two = migrateFindState({ panels: [panel('n1', 'nucleosomes'), panel('n2', 'nucleosomes')], fullViewPanelId: 'n1', featureHub: { ui: {} } }, ON);
    expect(two.state.featureHub.find.nucleosomes.active).toBe('n1');
  });

  it('a 3.1.1 session\'s geometry selection and association run still name a listed analysis', () => {
    const setId = 'browser:nuc-geometry:panel-nucleosomes-1700000000000';
    const r = migrateFindState({ panels: [ds('d1'), panel('panel-nucleosomes-1700000000000', 'nucleosomes')], featureHub: { ui: {},
      selected: [{ setId, hitId: 'geo:G1', typeId: 'nuc.geometry', chrom: 'chr1', start: 1, end: 9 }],
      assocRuns: [{ id: 'r1', definition: { a: { setId } } }] } }, ON);
    const ids = r.state.featureHub.find.nucleosomes.analyses.map((a: Rec) => geoSetId(a.id));
    expect(ids).toContain(r.state.featureHub.selected[0].setId);
    expect(ids).toContain(r.state.featureHub.assocRuns[0].definition.a.setId);
  });
});

describe('idempotence and the legacy dual-write', () => {
  it('migrating twice changes nothing more', () => {
    const once = migrateFindState({ panels: [ds('d1'), panel('fp', 'footprint-analysis'), panel('n1', 'nucleosomes')], featureHub: { ui: {} } }, ON).state;
    const twice = migrateFindState(once, ON);
    expect(twice.changed).toBe(false);
    expect(twice.state).toBe(once);
  });

  it('a 3.2 save carries the active Find tab as a legacy panel for 3.1.x; loading it again merges it back, the hub winning', () => {
    const live = migrateFindState({ panels: [ds('d1'), panel('n1', 'nucleosomes', { nucleosomes: { regularity: { view: 'spacing' } } }), panel('fp', 'footprint-analysis')],
      fullViewPanelId: 'n1', featureHub: { ui: {} } }, ON).state;
    expect(live.featureHub.ui.tab).toBe('nucleosomes');
    const saved = legacyFindPanelsForSave(live, ON);
    expect(saved.panels.map((p: Rec) => [p.id, p.contentType, p[LEGACY_MARK] ?? false])).toEqual([['d1', 'dataset', false], ['panel-feature-hub', 'feature-hub', false], ['n1', 'nucleosomes', true]]);
    // 3.1.x keeps a nucleosome panel's tab as Charts.
    expect(saved.panels[2].nucleosomes.regularity.view).toBe('charts');
    // The user changed the analysis in 3.2 before saving: on re-load the hub's copy wins and the tab stays.
    const edited = { ...saved, featureHub: { ...saved.featureHub, ui: { ...saved.featureHub.ui, tab: 'sets' } } };
    const back = migrateFindState(edited, ON).state;
    expect(types(back)).toEqual(['dataset', 'feature-hub']);
    expect(back.featureHub.ui.tab).toBe('sets');                         // the shadow never changes the tab
    expect(back.featureHub.find.nucleosomes.analyses).toHaveLength(1);
    expect(back.featureHub.find.nucleosomes.analyses[0].config.regularity.view).toBe('spacing');
    // Saving again writes one legacy panel, not two.
    expect(legacyFindPanelsForSave(legacyFindPanelsForSave(live, ON), ON).panels.filter((p: Rec) => p[LEGACY_MARK])).toHaveLength(1);
  });

  it('writes no legacy panel without a docked hub on a Find tab', () => {
    const s = { panels: [ds('d1'), panel('h', 'feature-hub')], featureHub: { ui: { tab: 'sets' } } };
    expect(legacyFindPanelsForSave(s, ON)).toBe(s);
    const fp = legacyFindPanelsForSave({ ...s, featureHub: { ui: { tab: 'footprints' } } }, ON);
    expect(fp.panels[2]).toMatchObject({ id: 'panel-footprint-analysis', contentType: 'footprint-analysis', [LEGACY_MARK]: true });
    expect(legacyFindPanelsForSave({ panels: [ds('d1')], featureHub: { ui: { tab: 'footprints' } } }, ON).panels).toHaveLength(1);
  });
});

describe('the lab pack absent', () => {
  it('leaves NFR panels alone (the pack filter drops them) and writes no NFR legacy panel', () => {
    const r = migrateFindState({ panels: [ds('d1'), panel('nfr', 'accessibility'), panel('fp', 'footprint-analysis')], featureHub: { ui: {} } }, { nfrPack: false });
    expect(types(r.state)).toEqual(['dataset', 'accessibility', 'feature-hub']);
    expect(r.state.featureHub.ui.tab).toBe('footprints');
    expect(r.state.featureHub.find.dots).toBeUndefined();
    const s = { panels: [panel('h', 'feature-hub')], featureHub: { ui: { tab: 'nfrs' } } };
    expect(legacyFindPanelsForSave(s, { nfrPack: false })).toBe(s);
  });
});

describe('the hidden hub tile', () => {
  it('is shown again, with a notice', () => {
    const r = migrateFindState({ panels: [ds('d1')], hiddenStripPanels: ['feature-hub', 'read-stats'] }, ON);
    expect(r.state.hiddenStripPanels).toEqual(['read-stats']);
    expect(r.notices).toEqual([HIDDEN_HUB_NOTICE]);
    const none = migrateFindState({ panels: [ds('d1')], hiddenStripPanels: ['read-stats'] }, ON);
    expect(none.changed).toBe(false);
    expect(none.notices).toEqual([]);
  });
});

describe('the undo history', () => {
  it('each snapshot is migrated too', () => {
    const r = migrateFindState({ panels: [ds('d1')], historySnapshots: [{ id: 1, state: { panels: [ds('d1'), panel('n1', 'nucleosomes')], featureHub: { ui: {} } } }, { id: 2 }] }, ON);
    expect(r.changed).toBe(true);
    expect(types(r.state.historySnapshots[0].state)).toEqual(['dataset', 'feature-hub']);
    expect(r.state.historySnapshots[0].state.featureHub.find.nucleosomes.analyses[0].id).toBe('n1');
    expect(r.state.historySnapshots[1]).toEqual({ id: 2 });
  });
});

// ------------------------------------------------------------------------------------------------ wiring (flag, store)
import '../testSetup';
import { afterEach } from 'vitest';
import { setHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { setHubFindParam } from './findParams';
import { findMigrationNotices, dismissFindMigrationNotices, legacyFindPanelsIfOn, migrateFindIfOn, showHiddenHubTile } from './hubMigration';
import { useBrowserStore } from '../../stores/browserStore';
import { registerNucleosomePanel } from '../nucleosomes/register';
import { useNucGeoRuns } from '../nucleosomes/geoRuns';
import { EMPTY_HUB } from './hubState';

describe('wiring: only with the hub workspace flag on', () => {
  afterEach(() => { setHubWorkspaceEnabled(true, false); setHubFindParam('sessionLegacyPanels', true, false); dismissFindMigrationNotices(); });
  const session = () => ({ panels: [ds('d1'), panel('n1', 'nucleosomes')], featureHub: { ui: {} }, hiddenStripPanels: ['feature-hub'] });

  it('flag off: sessions restore as in 3.1.1 and saves write no legacy panel', () => {
    setHubWorkspaceEnabled(false, false);
    const s = session();
    expect(migrateFindIfOn(s)).toBe(s);
    const saved = { panels: [panel('h', 'feature-hub')], featureHub: { ui: { tab: 'footprints' } } };
    expect(legacyFindPanelsIfOn(saved)).toBe(saved);
  });

  it('flag on: migrates and says why the hub tile came back; sessionLegacyPanels off writes no legacy panel', () => {
    setHubWorkspaceEnabled(true, false);
    const out = migrateFindIfOn(session()) as Rec;
    expect(types(out)).toEqual(['dataset', 'feature-hub']);
    expect(findMigrationNotices()).toEqual([HIDDEN_HUB_NOTICE]);
    const saved = { panels: [panel('h', 'feature-hub')], featureHub: { ui: { tab: 'footprints' } } };
    expect((legacyFindPanelsIfOn(saved) as Rec).panels).toHaveLength(2);
    setHubFindParam('sessionLegacyPanels', false, false);
    expect(legacyFindPanelsIfOn(saved)).toBe(saved);
  });

  it('the viewer\'s own hidden hub tile comes back with the flag on', () => {
    setHubWorkspaceEnabled(true, false);
    let hidden = new Set(['feature-hub', 'read-stats']);
    const st = { get hiddenStripPanels() { return hidden; }, setHiddenStripPanels: (t: string[]) => { hidden = new Set(t); } };
    expect(showHiddenHubTile(st)).toBe(true);
    expect([...hidden]).toEqual(['read-stats']);
    expect(showHiddenHubTile(st)).toBe(false);
  });

  it('a 3.1.1 session\'s nucleosome geometries keep resolving: the migrated analysis keeps its run (not pruned) and set id', () => {
    registerNucleosomePanel();
    setHubWorkspaceEnabled(true, false);
    const legacy = 'panel-nucleosomes-1700000000000';
    const out = migrateFindIfOn({ panels: [ds('d1'), panel(legacy, 'nucleosomes')], featureHub: { ...EMPTY_HUB, ui: {} } }) as Rec;
    useNucGeoRuns.getState().setRun({ panelId: legacy, request: {} as never, result: { geometries: [] } as never, datasets: ['d1'], seriesDataset: {}, origin: null, updatedAt: 1 });
    useBrowserStore.setState({ panels: out.panels, featureHub: normalizeHub(out.featureHub) } as never);
    // A panel change prunes runs of closed panels: the hub's analysis is listed, so its run stays.
    useBrowserStore.setState(s => ({ panels: [...s.panels] }));
    expect(Object.keys(useNucGeoRuns.getState().runs)).toEqual([legacy]);
    expect(geoSetId(useBrowserStore.getState().featureHub.find!.nucleosomes!.analyses[0].id)).toBe(`browser:nuc-geometry:${legacy}`);
    // Removing the analysis drops it (as closing its panel did).
    useBrowserStore.getState().setFeatureHub({ find: { nucleosomes: { active: null, analyses: [] } } });
    expect(useNucGeoRuns.getState().runs).toEqual({});
  });
});
