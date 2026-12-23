/**
 * The hub's tab in sessions (HUB_32 P3): `featureHub.ui.tab` takes any registered id and round-trips; a 3.1.1 session
 * with tab 'hits' opens on All feature sets ('sets'); its other tabs keep their ids; a 3.1.1 session without a tab
 * opens on the default; a malformed id is dropped.
 */
import '../testSetup';
import { describe, expect, it } from 'vitest';
import { EMPTY_HUB, normalizeHub } from './hubState';
import { resolveHubTab } from './tabRegistry';
import { registerCoreHubTabs } from './coreTabs';

registerCoreHubTabs();
const roundTrip = (hub: unknown) => normalizeHub(JSON.parse(JSON.stringify(normalizeHub(JSON.parse(JSON.stringify(hub))))));

describe('featureHub.ui.tab', () => {
  it('round-trips every registered id, the Overview and an id registered later', () => {
    for (const tab of ['sets', 'combos', 'assoc', 'overlay', 'overview', 'footprints']) {
      expect(roundTrip({ ...EMPTY_HUB, ui: { ...EMPTY_HUB.ui, tab } }).ui.tab).toBe(tab);
    }
  });

  it('a 3.1.1 session with tab "hits" opens on All feature sets, flag on or off', () => {
    const saved311 = { scans: [], anchors: [], selected: [], assocRuns: [],
      ui: { hiddenSets: [], typeFilter: '', minPrevalence: null, sort: { key: 'locus', dir: 'asc' }, compare: null, tab: 'hits' } };
    const hub = roundTrip(saved311);
    expect(hub.ui.tab).toBe('sets');
    expect(resolveHubTab(hub.ui.tab, { flag: false })).toBe('sets');
    expect(resolveHubTab(hub.ui.tab, { flag: true })).toBe('sets');
  });

  it('a 3.1.1 session on Associate keeps it; one without a tab opens on the default (hit list off, Overview on)', () => {
    expect(roundTrip({ ui: { tab: 'assoc' } }).ui.tab).toBe('assoc');
    const none = roundTrip({ ui: { hiddenSets: [] } });
    expect(none.ui.tab).toBeUndefined();
    expect(resolveHubTab(none.ui.tab, { flag: false })).toBe('sets');
    expect(resolveHubTab(none.ui.tab, { flag: true })).toBe('overview');
  });

  it('an unknown id is kept but shows the fallback; a malformed one is dropped', () => {
    const later = roundTrip({ ui: { tab: 'a-later-tab' } });
    expect(later.ui.tab).toBe('a-later-tab');
    expect(resolveHubTab(later.ui.tab, { flag: true })).toBe('overview');
    expect(resolveHubTab(later.ui.tab, { flag: false })).toBe('sets');
    expect(roundTrip({ ui: { tab: '<script>' } }).ui.tab).toBeUndefined();
    expect(roundTrip({ ui: { tab: 7 } }).ui.tab).toBeUndefined();
  });
});
