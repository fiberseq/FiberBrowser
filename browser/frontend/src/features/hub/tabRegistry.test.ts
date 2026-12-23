/**
 * The hub tab registry (HUB_32 P3): registration, getter and subscription; which tab shows for a stored id (flag
 * off: the 3.1.1 tabs; on: registered or the Overview; docked: no Overview); the old 'hits' id; the meta-locus
 * capability (Sets, Associate and Overlay refuse with a reason, Combinations works); the parity table covers every tab.
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { createElement } from 'react';
import {
  classicHubTabs, getHubTab, getHubTabs, hubTabRefusal, normalizeHubTabId, registerHubTab, resetHubTabsForTest,
  resolveHubTab, storedHubTab, subscribeHubTabs, type HubTabDef,
} from './tabRegistry';
import { META_REFUSALS, registerCoreHubTabs } from './coreTabs';
import { HUB_PARITY } from './hubParity';

const Body = () => createElement('div');
const def = (over: Partial<HubTabDef> = {}): HubTabDef => ({ id: 'footprints', section: 'find', label: 'Footprint classes', colour: '#10b981',
  order: 10, component: Body, metaLocus: 'ok', ...over });

beforeEach(() => { resetHubTabsForTest(); registerCoreHubTabs(); });
afterEach(() => resetHubTabsForTest());

describe('registry', () => {
  it('registers the core tabs in navigation order, with their 3.1.1 ids and labels', () => {
    expect(getHubTabs().map(t => [t.id, t.section, t.label])).toEqual([
      ['sets', 'sets', 'All feature sets'], ['combos', 'compare', 'Combinations'], ['assoc', 'compare', 'Associate'], ['overlay', 'apply', 'Overlay'],
    ]);
    expect(classicHubTabs().map(t => [t.classic!.key, t.classic!.label])).toEqual([['hits', 'Hits'], ['combos', 'Combinations'], ['assoc', 'Associate'], ['overlay', 'Overlay']]);
  });

  it('a Find tab registers before Sets; the getter is stable until a change; subscribers hear adds and removals', () => {
    const before = getHubTabs();
    expect(getHubTabs()).toBe(before);
    let heard = 0;
    const off = subscribeHubTabs(() => { heard += 1; });
    const remove = registerHubTab(def());
    expect(getHubTabs()[0].id).toBe('footprints');
    expect(getHubTabs()).not.toBe(before);
    expect(getHubTab('footprints')?.colour).toBe('#10b981');
    remove();
    expect(getHubTab('footprints')).toBeUndefined();
    expect(heard).toBe(2);
    off();
  });

  it('refuses bad ids, the overview id, the overview section and a meta-locus refusal without a reason', () => {
    expect(() => registerHubTab(def({ id: 'Bad Id' }))).toThrow();
    expect(() => registerHubTab(def({ id: 'overview' }))).toThrow();
    expect(() => registerHubTab(def({ section: 'overview' }))).toThrow();
    expect(() => registerHubTab(def({ metaLocus: { refuse: ' ' } }))).toThrow();
  });

  it('lazy core bodies never replace bodies registered first (the shell\'s own)', () => {
    resetHubTabsForTest();
    const own = { sets: Body, combos: Body, assoc: Body, overlay: Body };
    registerCoreHubTabs(own);
    registerCoreHubTabs();
    expect(getHubTabs().every(t => t.component === Body)).toBe(true);
  });
});

describe('the stored tab', () => {
  it('normalises ids: hits is sets, any plausible id is kept, garbage dropped', () => {
    expect(normalizeHubTabId('hits')).toBe('sets');
    expect(normalizeHubTabId('assoc')).toBe('assoc');
    expect(normalizeHubTabId('quantify')).toBe('quantify');
    expect(normalizeHubTabId('overview')).toBe('overview');
    expect(normalizeHubTabId('')).toBeUndefined();
    expect(normalizeHubTabId(42)).toBeUndefined();
    expect(normalizeHubTabId('../etc')).toBeUndefined();
  });

  it('flag off: the 3.1.1 tabs, anything else (unset, overview, unknown, a later tab) is the hit list', () => {
    registerHubTab(def());
    for (const [stored, shown] of [[undefined, 'sets'], ['hits', 'sets'], ['sets', 'sets'], ['combos', 'combos'], ['assoc', 'assoc'],
      ['overlay', 'overlay'], ['overview', 'sets'], ['quantify', 'sets'], ['footprints', 'sets']] as const) {
      expect(resolveHubTab(stored, { flag: false }), String(stored)).toBe(shown);
    }
  });

  it('flag on, full window: a registered tab, else the Overview', () => {
    expect(resolveHubTab(undefined, { flag: true })).toBe('overview');
    expect(resolveHubTab('hits', { flag: true })).toBe('sets');
    expect(resolveHubTab('assoc', { flag: true })).toBe('assoc');
    expect(resolveHubTab('quantify', { flag: true })).toBe('overview');
    expect(resolveHubTab('overview', { flag: true })).toBe('overview');
  });

  it('flag on, docked: no Overview there: the first Find tab, else All feature sets', () => {
    expect(resolveHubTab(undefined, { flag: true, docked: true })).toBe('sets');
    expect(resolveHubTab('overview', { flag: true, docked: true })).toBe('sets');
    expect(resolveHubTab('combos', { flag: true, docked: true })).toBe('combos');
    registerHubTab(def());
    expect(resolveHubTab('overview', { flag: true, docked: true })).toBe('footprints');
  });

  it('stores the flag-off default unset (as 3.1.1 wrote it), everything else by id', () => {
    expect(storedHubTab('sets', false)).toBeUndefined();
    expect(storedHubTab('sets', true)).toBe('sets');
    expect(storedHubTab('combos', false)).toBe('combos');
    expect(storedHubTab('overview', true)).toBe('overview');
  });
});

describe('meta-locus capability', () => {
  it('Sets, Associate and Overlay are disabled on the meta contig with their reason; Combinations works; off the meta contig all work', () => {
    const t = (id: string) => getHubTab(id);
    expect(hubTabRefusal(t('sets'), true)).toBe(META_REFUSALS.sets);
    expect(hubTabRefusal(t('assoc'), true)).toBe(META_REFUSALS.assoc);
    expect(hubTabRefusal(t('overlay'), true)).toBe(META_REFUSALS.overlay);
    expect(hubTabRefusal(t('combos'), true)).toBeNull();
    for (const id of ['sets', 'assoc', 'overlay', 'combos']) expect(hubTabRefusal(t(id), false)).toBeNull();
    expect(META_REFUSALS.sets).toMatch(/real genome coordinates/);
  });
});

describe('HUB_PARITY', () => {
  it('has a row for the Overview and every registered hub tab, each naming methods, a twin or a refusal', () => {
    const ids = ['overview', ...getHubTabs().map(t => t.id)];
    const missing = ids.filter(id => !HUB_PARITY[id]);
    expect(missing, 'add these to features/hub/hubParity.json').toEqual([]);
    for (const id of ids) {
      const row = HUB_PARITY[id];
      expect(Boolean(row.methods?.length || row.twin || row.refusal), id).toBe(true);
    }
  });

  it('a tab registered without a row is caught', () => {
    registerHubTab(def({ id: 'no-row-tab' }));
    expect(getHubTabs().map(t => t.id).filter(id => !HUB_PARITY[id])).toEqual(['no-row-tab']);
  });
});
