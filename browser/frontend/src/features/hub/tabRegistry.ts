/**
 * The Feature hub's tab registry (3.2, HUB_32 P3). Every hub tab registers here: the core ones (All feature sets,
 * Combinations, Associate, Overlay) from features/hub/register.ts, the Find tabs (Footprint classes, NFR families,
 * Nucleosomes, State rules) and plugin packs' tabs later, through the same call.
 *
 * - `section` places it in the full-window navigation (FIND, SETS, COMPARE, APPLY; 'overview' is the landing page).
 * - `component` gets {@link HubTabProps}: the host it is drawn in ('hub' full window or 'docked' beside the reads)
 *   and the body's size; the shell wraps it in `data-panel-content-type="hub-<id>"` and `data-testid="hub-tab-<id>"`.
 * - `metaLocus`: 'ok', or `{ refuse }` with the reason shown when the view is on a meta-locus contig (the tab is
 *   disabled there, never hidden).
 * - `classic`: the tab as the 3.1.1 docked hub showed it (label, tab key, order). Only these show while the hub
 *   workspace flag is off, so the docked hub looks exactly as it did.
 *
 * This module imports no components: tabs are registered with lazy components by their owners.
 */
import { createElement, isValidElement, useSyncExternalStore, type ComponentType, type ReactNode } from 'react';

export type HubSection = 'overview' | 'find' | 'sets' | 'compare' | 'apply';
export const HUB_SECTIONS: readonly HubSection[] = ['overview', 'find', 'sets', 'compare', 'apply'];
export const HUB_SECTION_LABELS: Record<HubSection, string> = { overview: 'Overview', find: 'Find', sets: 'Sets', compare: 'Compare', apply: 'Apply' };

export interface HubTabProps {
  /** Where the body is drawn: the full-window hub workspace, or the docked panel beside the reads. */
  host: 'hub' | 'docked';
  /** The body's size in CSS px (null until measured). */
  width: number | null;
  height: number | null;
  /** Full window (the workspace) or docked. */
  isFullView: boolean;
}

export type HubMetaLocus = 'ok' | { refuse: string };

export interface HubTabDef {
  id: string;
  section: HubSection;
  label: string;
  /** The colour landmark (the Find panels' colours carry over to their tabs). */
  colour: string;
  icon?: ComponentType<{ size?: number; className?: string }> | ReactNode;
  order: number;
  component: ComponentType<HubTabProps>;
  /** A plugin pack's tab: shown only while its pack is registered (the registrant owns that). */
  pack?: string;
  metaLocus: HubMetaLocus;
  /** One line for the Overview's card and the navigation's title. */
  description?: string;
  /** The Overview's card body for a Find tab (cheap: store state and the hits already fetched; never starts a job). */
  overviewCard?: ComponentType<{ host: 'hub' | 'docked' }>;
  /** As the 3.1.1 docked hub showed it (flag off): tab bar label, the tab's key there, and its place. */
  classic?: { label: string; key: string; order: number };
  /** A hosted panel body (a Find tab): the panel type it was. Its body sits in `data-panel-content-type="<type>"`
   * inside the tab, so tour selectors and tutorial anchors written for the panel keep resolving. */
  panelType?: string;
  /** As the panel's `bodyLayout`: 'fill' gives the body exactly the tab's height (it scrolls inside itself). */
  bodyLayout?: 'scroll' | 'fill';
  /** As the panel's `minUsableWidth`: narrower (docked), the tab offers the full window instead (its body stays mounted). */
  minUsableWidth?: number;
}

const ID_RE = /^[a-z][a-z0-9-]{0,47}$/;
const tabs = new Map<string, HubTabDef>();
let snapshot: HubTabDef[] = [];
const listeners = new Set<() => void>();

function publish(): void {
  snapshot = [...tabs.values()].sort((a, b) => HUB_SECTIONS.indexOf(a.section) - HUB_SECTIONS.indexOf(b.section)
    || a.order - b.order || a.id.localeCompare(b.id));
  listeners.forEach(l => l());
}

/** Register (or replace) a hub tab. Returns a function that removes it. */
export function registerHubTab(def: HubTabDef): () => void {
  if (!ID_RE.test(def.id) || def.id === 'overview') throw new Error(`Hub tab id must be lower-case letters, digits and dashes (not "overview"): ${def.id}`);
  if (!HUB_SECTIONS.includes(def.section) || def.section === 'overview') throw new Error(`Hub tab ${def.id}: section must be find, sets, compare or apply`);
  if (def.metaLocus !== 'ok' && !(def.metaLocus && typeof def.metaLocus.refuse === 'string' && def.metaLocus.refuse.trim())) {
    throw new Error(`Hub tab ${def.id}: metaLocus must be 'ok' or { refuse: '<reason>' }`);
  }
  tabs.set(def.id, def);
  publish();
  return () => { if (tabs.get(def.id) === def) { tabs.delete(def.id); publish(); } };
}

/** The registered tabs, in navigation order (section, then order). A stable array until the next change. */
export function getHubTabs(): HubTabDef[] { return snapshot; }
export function getHubTab(id: string | null | undefined): HubTabDef | undefined { return id ? tabs.get(id) : undefined; }

export function subscribeHubTabs(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** The registered tabs, re-rendering when one is added or removed. */
export function useHubTabs(): HubTabDef[] {
  return useSyncExternalStore(subscribeHubTabs, getHubTabs, getHubTabs);
}

/** For tests: forget every registered tab. */
export function resetHubTabsForTest(): void { tabs.clear(); publish(); }

// ------------------------------------------------------------------------------------------------ the stored tab

/** The 3.1.1 tab ids, as stored then: 'hits' became the All feature sets tab ('sets'). */
const RENAMED: Record<string, string> = { hits: 'sets' };

/** A session's `featureHub.ui.tab`, sanitised: any plausible id is kept (a tab registered later still opens); the old
 * 'hits' is 'sets'. Nothing else is decided here: which tab shows is {@link resolveHubTab}'s, at render time. */
export function normalizeHubTabId(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined;
  const t = value.trim().toLowerCase();
  if (!t) return undefined;
  const id = RENAMED[t] ?? t;
  return id === 'overview' || ID_RE.test(id) ? id : undefined;
}

export interface ResolveOptions {
  /** The hub workspace flag (the 3.2 shell): off shows the 3.1.1 tabs. */
  flag: boolean;
  /** The registered tabs (default: the registry's). */
  registered?: HubTabDef[];
  /** Drawn docked beside the reads (flag on: there is no Overview there). */
  docked?: boolean;
}

/** The 3.1.1 default tab (the hit list). */
export const CLASSIC_DEFAULT_TAB = 'sets';

/**
 * The tab to show for a stored id.
 * - Flag off: one of the classic tabs (Hits, Combinations, Associate, Overlay); anything else is the 3.1.1 default.
 * - Flag on, full window: a registered tab, else the Overview.
 * - Flag on, docked: a registered tab; the Overview (and anything unknown) shows the first Find tab, else All feature
 *   sets (the docked strip has no Overview, mock 07). The stored id is never rewritten.
 */
export function resolveHubTab(stored: string | null | undefined, opts: ResolveOptions): string {
  const registered = opts.registered ?? getHubTabs();
  const id = normalizeHubTabId(stored);
  const def = id ? registered.find(t => t.id === id) : undefined;
  if (!opts.flag) return def?.classic ? def.id : CLASSIC_DEFAULT_TAB;
  if (def) return def.id;
  if (!opts.docked) return 'overview';
  return registered.find(t => t.section === 'find')?.id ?? registered.find(t => t.id === CLASSIC_DEFAULT_TAB)?.id ?? registered[0]?.id ?? 'overview';
}

/** What the tab bar of the flag-off (3.1.1) docked hub lists: the classic tabs in their old order. */
export function classicHubTabs(registered: HubTabDef[] = getHubTabs()): HubTabDef[] {
  return registered.filter(t => t.classic).sort((a, b) => a.classic!.order - b.classic!.order);
}

/** The value stored for a chosen tab: with the flag off the default tab stays unset, as 3.1.1 wrote it. */
export function storedHubTab(id: string, flag: boolean): string | undefined {
  if (!flag && id === CLASSIC_DEFAULT_TAB) return undefined;
  return id;
}

// ------------------------------------------------------------------------------------------------ the meta-locus

/** Why a tab is disabled on the current view (a meta-locus contig and a tab that refuses it), or null. */
export function hubTabRefusal(def: Pick<HubTabDef, 'metaLocus'> | undefined, onMeta: boolean): string | null {
  if (!def || !onMeta || def.metaLocus === 'ok') return null;
  return def.metaLocus.refuse;
}

/** A tab's icon as an element (registered as an element or as an icon component). */
export function hubTabIcon(def: Pick<HubTabDef, 'icon'>, size = 14): ReactNode {
  const I = def.icon;
  if (I == null || typeof I === 'boolean') return null;
  if (isValidElement(I) || typeof I === 'string' || typeof I === 'number') return I as ReactNode;
  return createElement(I as ComponentType<{ size?: number }>, { size });
}
