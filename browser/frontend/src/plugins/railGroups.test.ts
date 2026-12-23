import { describe, expect, it } from 'vitest';
import {
  DEFAULT_RAIL_FOLD_PARAMS, RAIL_FOLDS_STORAGE_KEY, RAIL_GROUP_ORDER, defaultRailFolds, isRailGroupFolded, parseRailFolds,
  railGroupOf, readRailFolds, writeRailFolds,
} from './railGroups';
import './builtinPanels';
import '../features/hub/register';
import { getAllAnalysisPanels } from './registry';
import { registerSync } from '../lab/sync/register';

describe('rail groups: mapping', () => {
  it('keeps the seven groups in rail order, then Other', () => {
    expect(RAIL_GROUP_ORDER).toEqual(['find', 'reads', 'variants', 'compare', 'data', 'view', 'tools', 'other']);
  });

  it('maps the 3.1 group names and puts unknown or missing groups under Other', () => {
    expect(railGroupOf('analysis')).toBe('find');
    expect(railGroupOf('tracks')).toBe('data');
    expect(railGroupOf('view')).toBe('view');
    expect(railGroupOf('tools')).toBe('tools');
    expect(railGroupOf('variants')).toBe('variants');
    expect(railGroupOf(undefined)).toBe('other');
    expect(railGroupOf('something-new')).toBe('other');
  });

  it('every built-in registration names one of the seven groups (none lands in Other)', () => {
    const loose = getAllAnalysisPanels().filter(p => railGroupOf(p.group) === 'other' || !['find', 'reads', 'variants', 'compare', 'data', 'view', 'tools'].includes(p.group as string));
    expect(loose.map(p => p.contentType)).toEqual([]);
  });

  it('Synchronise regions sits in Find (owner, 3.2); Compare keeps only Contacts, shown with a contact map', () => {
    registerSync();
    const byType = new Map(getAllAnalysisPanels().map(p => [p.contentType, railGroupOf(p.group)]));
    expect(byType.get('sync-regions')).toBe('find');
    expect(getAllAnalysisPanels().filter(p => railGroupOf(p.group) === 'compare').map(p => p.contentType)).toEqual(['contact-map']);
  });
});

describe('rail groups: default folds', () => {
  it('at 900 px: Reads, Variants, Compare, View, Tools and Data fold (only Find stays open); at 960 px+ Data opens too', () => {
    expect([...defaultRailFolds(900)].sort()).toEqual(['compare', 'data', 'reads', 'tools', 'variants', 'view']);
    expect([...defaultRailFolds(959)].sort()).toEqual(['compare', 'data', 'reads', 'tools', 'variants', 'view']);
    expect([...defaultRailFolds(960)].sort()).toEqual(['compare', 'reads', 'tools', 'variants', 'view']);
    expect([...defaultRailFolds(1400)].sort()).toEqual(['compare', 'reads', 'tools', 'variants', 'view']);
    // Parameters: another threshold or set.
    expect([...defaultRailFolds(1000, { ...DEFAULT_RAIL_FOLD_PARAMS, shortHeightPx: 1100 })]).toContain('data');
  });

  it('the viewer\'s toggle beats the default; the open panel\'s group never folds while railAutoFold is on', () => {
    expect(isRailGroupFolded('view', { overrides: {}, heightPx: 900 })).toBe(true);
    expect(isRailGroupFolded('view', { overrides: { view: false }, heightPx: 900 })).toBe(false);
    expect(isRailGroupFolded('find', { overrides: { find: true }, heightPx: 900 })).toBe(true);
    expect(isRailGroupFolded('find', { overrides: {}, heightPx: 900 })).toBe(false);
    const open = new Set(['tools'] as const);
    expect(isRailGroupFolded('tools', { overrides: { tools: true }, heightPx: 900, openGroups: open })).toBe(false);
    expect(isRailGroupFolded('tools', { overrides: { tools: true }, heightPx: 900, openGroups: open,
      params: { ...DEFAULT_RAIL_FOLD_PARAMS, railAutoFold: false } })).toBe(true);
  });

  it('stored folds: per viewer in localStorage; malformed or blocked storage gives the defaults', () => {
    localStorage.clear();
    expect(readRailFolds()).toEqual({ folds: {}, autoFold: true });
    writeRailFolds({ folds: { view: false, data: true }, autoFold: false });
    expect(JSON.parse(localStorage.getItem(RAIL_FOLDS_STORAGE_KEY)!)).toMatchObject({ folds: { view: false, data: true }, autoFold: false });
    expect(readRailFolds()).toEqual({ folds: { view: false, data: true }, autoFold: false });
    expect(parseRailFolds('{not json')).toEqual({ folds: {}, autoFold: true });
    expect(parseRailFolds(JSON.stringify({ folds: { view: 'yes', nonsense: true, tools: false } }))).toEqual({ folds: { tools: false }, autoFold: true });
    const get = Storage.prototype.getItem;
    Storage.prototype.getItem = () => { throw new Error('blocked'); };
    try { expect(readRailFolds()).toEqual({ folds: {}, autoFold: true }); } finally { Storage.prototype.getItem = get; }
    const set = Storage.prototype.setItem;
    Storage.prototype.setItem = () => { throw new Error('blocked'); };
    try { expect(() => writeRailFolds({ folds: {}, autoFold: true })).not.toThrow(); } finally { Storage.prototype.setItem = set; }
    localStorage.clear();
  });
});
