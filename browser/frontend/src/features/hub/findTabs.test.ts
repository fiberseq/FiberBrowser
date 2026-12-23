/**
 * The hub's Find tabs (HUB_32 P4a): registered through registerHubTab with the panels' types; with the hub workspace
 * flag on their panel types are retired (openers open the docked hub at the tab, tiles go unless hubFindShortcuts),
 * with it off everything opens as in 3.1.1. The Nucleosomes tab's analyses; the hub's split of Charts.
 */
import '../testSetup';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { getGroupedAnalysisPanels, retiredPanelOpener } from '../../plugins/registry';
import { useBrowserStore } from '../../stores/browserStore';
import { setHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { useWorkspaceStore } from '../plots/workspace';
import { registerFeatureHub } from './register';
import { registerNucleosomePanel } from '../nucleosomes/register';
import { EMPTY_HUB, normalizeHub } from './hubState';
import { getHubTab, hubTabRefusal } from './tabRegistry';
import { FIND_META_REFUSALS, FIND_TABS, findPanelShown, hitLinkLabel, openHitLink, openHubFindTab } from './findTabs';
import { setHubFindParam } from './findParams';
import { addNucAnalysis, patchNucAnalysis, removeNucAnalysis, renameNucAnalysis, setActiveNucAnalysis } from './findTabBodies';
import { nucTabFor } from '../nucleosomes/NucleosomePanel';
import { activeNucAnalysis, nextHubAnalysisId, normalizeHubFind } from './findState';
import { HUB_PARITY } from './hubParity';

registerFeatureHub();
registerNucleosomePanel();

const tiles = () => getGroupedAnalysisPanels().flatMap(g => g.plugins.map(p => p.contentType));
const palette = () => getGroupedAnalysisPanels({ launchers: 'all' }).flatMap(g => g.plugins.map(p => p.contentType));

beforeEach(() => {
  useBrowserStore.setState({ featureHub: EMPTY_HUB, panels: [], chrom: 'chrT', start: 0, end: 1000 } as never);
  useWorkspaceStore.setState({ view: 'browser' });
});
afterEach(() => { setHubWorkspaceEnabled(false, false); setHubFindParam('hubFindShortcuts', false, false); });

describe('Find tabs: registration', () => {
  it('registers Footprint classes and Nucleosomes as Find tabs with their panel types, colours and fill behaviour', () => {
    const fp = getHubTab('footprints')!, nuc = getHubTab('nucleosomes')!;
    expect([fp.section, fp.panelType, fp.colour, fp.minUsableWidth]).toEqual(['find', 'footprint-analysis', '#10b981', 240]);
    expect([nuc.section, nuc.panelType, nuc.colour, nuc.bodyLayout, nuc.minUsableWidth]).toEqual(['find', 'nucleosomes', '#15803d', 'fill', 280]);
    expect(fp.classic).toBeUndefined();                      // never on the flag-off (3.1.1) docked hub
    // The lab pack registers NFR families (not loaded here: no pack, no tab).
    expect(getHubTab('nfrs')).toBeUndefined();
    // Each has a parity row naming its client methods.
    expect(HUB_PARITY.footprints.methods).toContain('find_classes');
    expect(HUB_PARITY.nfrs.methods).toContain('find_nfrs');
    expect(HUB_PARITY.nucleosomes.methods).toContain('list_nuc_analyses');
  });
});

describe('on a meta-locus (the e2e\'s record)', () => {
  it('Footprint classes runs (its meta path); Nucleosomes refuses with its reason (its job fails there)', () => {
    expect(hubTabRefusal(getHubTab('footprints'), true)).toBeNull();
    expect(hubTabRefusal(getHubTab('nucleosomes'), true)).toBe(FIND_META_REFUSALS.nucleosomes);
    expect(hubTabRefusal(getHubTab('nucleosomes'), false)).toBeNull();
    for (const why of Object.values(FIND_META_REFUSALS)) expect(why).toMatch(/^Not on a meta-locus: .*real genome coordinates.*Open a site/);
  });
});

describe('flag off: 3.1.1', () => {
  it('opens the panels, keeps their tiles', () => {
    setHubWorkspaceEnabled(false, false);
    for (const type of Object.values(FIND_TABS)) expect(retiredPanelOpener(type)).toBeUndefined();
    expect(tiles()).toEqual(expect.arrayContaining(['footprint-analysis', 'nucleosomes']));
    useBrowserStore.getState().openAnalysisPanel('nucleosomes' as never);
    expect(useBrowserStore.getState().panels.map(p => p.contentType)).toEqual(['nucleosomes']);
    expect(hitLinkLabel({ panel: 'nucleosomes' })).toBe('Open in its panel');
  });
});

describe('flag on: retired panel types', () => {
  beforeEach(() => setHubWorkspaceEnabled(true, false));

  it('openAnalysisPanel opens the docked hub at the tab, never the full window', () => {
    useBrowserStore.getState().openAnalysisPanel('footprint-analysis' as never);
    const st = useBrowserStore.getState();
    expect(st.panels.map(p => p.contentType)).toEqual(['feature-hub']);
    expect(st.featureHub.ui.tab).toBe('footprints');
    expect(useWorkspaceStore.getState().view).toBe('browser');
    expect(findPanelShown('footprint-analysis')).toBe(true);
    useBrowserStore.getState().openAnalysisPanel('nucleosomes' as never);
    expect(useBrowserStore.getState().panels.map(p => p.contentType)).toEqual(['feature-hub']);   // the same hub
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('nucleosomes');
    expect(findPanelShown('footprint-analysis')).toBe(false);
  });

  it('in the full-window hub only the tab changes', () => {
    useWorkspaceStore.setState({ view: 'hub' });
    openHubFindTab('nucleosomes');
    expect(useBrowserStore.getState().panels).toEqual([]);
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('nucleosomes');
  });

  it('their tiles go (⌘K keeps them); hubFindShortcuts keeps the tiles as shortcuts', () => {
    expect(tiles()).not.toContain('footprint-analysis');
    expect(tiles()).not.toContain('nucleosomes');
    expect(tiles()).toContain('feature-hub');
    expect(palette()).toEqual(expect.arrayContaining(['footprint-analysis', 'nucleosomes']));
    setHubFindParam('hubFindShortcuts', true, false);
    expect(tiles()).toEqual(expect.arrayContaining(['footprint-analysis', 'nucleosomes']));
    expect(retiredPanelOpener('nucleosomes')).toBeTypeOf('function');   // the shortcut still opens the tab
  });

  it('a geometry hit link opens the Nucleosomes tab at its analysis', () => {
    const a = addNucAnalysis('A'); const b = addNucAnalysis('B');
    expect(useBrowserStore.getState().featureHub.find?.nucleosomes?.active).toBe(b);
    openHitLink({ panel: 'nucleosomes', payload: { panelId: a, geometry: 'g1' } });
    const st = useBrowserStore.getState();
    expect(st.featureHub.ui.tab).toBe('nucleosomes');
    expect(st.featureHub.find?.nucleosomes?.active).toBe(a);
    expect(hitLinkLabel({ panel: 'nucleosomes' })).toBe('Open in its tab');
  });
});

describe('Nucleosomes analyses', () => {
  it('adds, switches, renames, patches and removes analyses (the last one stays); ids are hub-<n>', () => {
    const a = addNucAnalysis();
    const b = addNucAnalysis('Wide');
    expect([a, b]).toEqual(['hub-1', 'hub-2']);
    setActiveNucAnalysis(a);
    renameNucAnalysis(a, '  Narrow ');
    patchNucAnalysis(a, { parameters: { min_nuc: 90 } });
    let nuc = useBrowserStore.getState().featureHub.find!.nucleosomes!;
    expect(nuc.analyses.map(x => [x.id, x.label])).toEqual([['hub-1', 'Narrow'], ['hub-2', 'Wide']]);
    expect(activeNucAnalysis(useBrowserStore.getState().featureHub.find)?.config).toEqual({ parameters: { min_nuc: 90 } });
    removeNucAnalysis(a);
    nuc = useBrowserStore.getState().featureHub.find!.nucleosomes!;
    expect(nuc.analyses.map(x => x.id)).toEqual(['hub-2']);
    expect(nuc.active).toBe('hub-2');
    removeNucAnalysis('hub-2');
    expect(useBrowserStore.getState().featureHub.find!.nucleosomes!.analyses).toHaveLength(1);
    expect(nextHubAnalysisId([{ id: 'hub-1' }, { id: 'hub-3' }])).toBe('hub-2');
  });

  it('keeps the analyses through the session normaliser; drops junk', () => {
    const hub = normalizeHub({ ...EMPTY_HUB, find: { nucleosomes: { active: 'gone', analyses: [
      { id: 'panel-nucleosomes-1', label: 'Old', config: { hidden: ['x'] }, legacyPanelId: 'panel-nucleosomes-1' },
      { id: 'panel-nucleosomes-1', label: 'dup' }, { id: '' }, null, { id: 'hub-1' }] }, dots: ['nfrs', 'Bad Id', 3] } });
    expect(hub.find?.nucleosomes).toEqual({ active: 'panel-nucleosomes-1', analyses: [
      { id: 'panel-nucleosomes-1', label: 'Old', config: { hidden: ['x'] }, legacyPanelId: 'panel-nucleosomes-1' },
      { id: 'hub-1', label: 'hub-1', config: {} }] });
    expect(hub.find?.dots).toEqual(['nfrs']);
    expect(normalizeHub(EMPTY_HUB).find).toBeUndefined();
    expect(normalizeHubFind({ nucleosomes: 'x' })).toBeUndefined();
  });
});

describe('the hub splits Charts into Regularity, Patches and Spacing', () => {
  it('maps stored tabs between the panel and the hub', () => {
    expect(nucTabFor(undefined, true)).toBe('geometries');
    expect(nucTabFor('charts', true)).toBe('regularity');
    expect(nucTabFor('spacing', true)).toBe('spacing');
    expect(nucTabFor('patches', false)).toBe('charts');
    expect(nucTabFor('site', false)).toBe('site');
    expect(nucTabFor('charts', false)).toBe('charts');
  });
});
