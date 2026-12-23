/**
 * The launcher groups (rail layout A, FiberBrowser 3.2): find | reads | variants | compare | data | view | tools, plus
 * "Other" for packs and Python plugins that name no group. The rail shows each group under a small header that folds
 * it to a strip of its tiles' colours; the classic strip and the eye menu use the same groups.
 *
 * Fold state is a per-viewer preference (localStorage `fiberbrowser_rail_folds`), never session state. Only the
 * viewer's own toggles are stored; the defaults follow the window height when read (see `defaultRailFolds`).
 */
import type { AnalysisPanelGroup, RailGroupKey } from './types';

export type { RailGroupKey } from './types';
/** A launcher group: one of the seven, or 'other' (no group, or one this build does not know). */
export type RailGroup = RailGroupKey | 'other';

export const RAIL_GROUP_ORDER: readonly RailGroup[] = ['find', 'reads', 'variants', 'compare', 'data', 'view', 'tools', 'other'];

/** Full names (the eye menu, the strip's tooltips, the headers' accessible names). */
export const RAIL_GROUP_LABELS: Record<RailGroup, string> = {
  find: 'Find', reads: 'Reads', variants: 'Variants', compare: 'Compare', data: 'Data', view: 'View', tools: 'Tools', other: 'Other',
};

/** The rail's short header captions (shown upper case). */
export const RAIL_GROUP_SHORT: Record<RailGroup, string> = {
  find: 'Find', reads: 'Reads', variants: 'Vars', compare: 'Comp', data: 'Data', view: 'View', tools: 'Tools', other: 'Other',
};

/** The 3.1 group names (packs written for 3.1 still set them): where each lands now. */
export const LEGACY_GROUP_MAP: Record<'analysis' | 'tracks', RailGroupKey> = {
  analysis: 'find',
  tracks: 'data',
};

const KEYS = new Set<string>(RAIL_GROUP_ORDER.filter(g => g !== 'other'));

/** The group a registration lands in: its own, the 3.1 name mapped, else Other. */
export function railGroupOf(group: AnalysisPanelGroup | string | undefined | null): RailGroup {
  if (!group) return 'other';
  if (KEYS.has(group)) return group as RailGroupKey;
  if (group in LEGACY_GROUP_MAP) return LEGACY_GROUP_MAP[group as keyof typeof LEGACY_GROUP_MAP];
  return 'other';
}

export const RAIL_FOLDS_STORAGE_KEY = 'fiberbrowser_rail_folds';

/** The tunables of the default folds and the auto-fold rule (each a parameter with this default). */
export interface RailFoldParams {
  /** Groups folded by default at any height. */
  alwaysFolded: readonly RailGroup[];
  /** Groups folded by default when the window is shorter than `shortHeightPx`. */
  foldedWhenShort: readonly RailGroup[];
  /** Below this window height (CSS px) the `foldedWhenShort` groups fold too. */
  shortHeightPx: number;
  /** The group of an open panel never folds (it shows that panel's ringed tile). */
  railAutoFold: boolean;
}

export const DEFAULT_RAIL_FOLD_PARAMS: RailFoldParams = {
  alwaysFolded: ['reads', 'variants', 'compare', 'view', 'tools'],
  foldedWhenShort: ['data'],
  shortHeightPx: 960,
  railAutoFold: true,
};

/** The groups folded by default at this window height (900 px: COMP, VIEW, TOOLS and DATA). */
export function defaultRailFolds(heightPx: number, params: Pick<RailFoldParams, 'alwaysFolded' | 'foldedWhenShort' | 'shortHeightPx'> = DEFAULT_RAIL_FOLD_PARAMS): Set<RailGroup> {
  const out = new Set<RailGroup>(params.alwaysFolded);
  if (heightPx < params.shortHeightPx) params.foldedWhenShort.forEach(g => out.add(g));
  return out;
}

/** The viewer's own toggles: true folded, false unfolded; a group not listed takes its default. */
export type RailFoldOverrides = Partial<Record<RailGroup, boolean>>;

/** Whether a group shows folded: the viewer's toggle or the default, unless it holds an open panel (auto-fold). */
export function isRailGroupFolded(
  group: RailGroup,
  opts: { overrides: RailFoldOverrides; heightPx: number; openGroups?: ReadonlySet<RailGroup>; params?: RailFoldParams },
): boolean {
  const params = opts.params ?? DEFAULT_RAIL_FOLD_PARAMS;
  if (params.railAutoFold && opts.openGroups?.has(group)) return false;
  const own = opts.overrides[group];
  return typeof own === 'boolean' ? own : defaultRailFolds(opts.heightPx, params).has(group);
}

/** The stored preference (anything malformed or unreadable: no toggles, auto-fold on). */
export interface StoredRailFolds { folds: RailFoldOverrides; autoFold: boolean }

export function parseRailFolds(raw: string | null): StoredRailFolds {
  const out: StoredRailFolds = { folds: {}, autoFold: DEFAULT_RAIL_FOLD_PARAMS.railAutoFold };
  if (!raw) return out;
  try {
    const v = JSON.parse(raw) as unknown;
    if (!v || typeof v !== 'object') return out;
    const r = v as Record<string, unknown>;
    const folds = r.folds && typeof r.folds === 'object' ? r.folds as Record<string, unknown> : {};
    for (const g of RAIL_GROUP_ORDER) if (typeof folds[g] === 'boolean') out.folds[g] = folds[g] as boolean;
    if (typeof r.autoFold === 'boolean') out.autoFold = r.autoFold;
  } catch { /* malformed: the defaults */ }
  return out;
}

export function readRailFolds(): StoredRailFolds {
  try { return parseRailFolds(localStorage.getItem(RAIL_FOLDS_STORAGE_KEY)); } catch { return parseRailFolds(null); }
}

export function writeRailFolds(value: StoredRailFolds): void {
  try { localStorage.setItem(RAIL_FOLDS_STORAGE_KEY, JSON.stringify({ v: 1, folds: value.folds, autoFold: value.autoFold })); } catch { /* per-viewer preference: kept for this page only */ }
}
