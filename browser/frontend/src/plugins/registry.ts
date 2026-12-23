import { isPublicServerPage } from '../utils/publicServerFlag';
import { previewHidden } from '../utils/previewFeatures';
import { declareContribution } from './packRegistry';
import type { AnalysisPanelPlugin } from './types';
import { RAIL_GROUP_LABELS, RAIL_GROUP_ORDER, railGroupOf, type RailGroup } from './railGroups';

const registry = new Map<string, AnalysisPanelPlugin>();

interface PanelLike {
  id: string;
  contentType: string;
  collapsed?: boolean;
}

/**
 * Panel types that were renamed: the old name opens, restores and remembers the new panel (sessions, snapshots,
 * remembered rail tiles and links from before the rename). Filled by `registerPanelAlias`.
 */
const panelAliases: Record<string, string> = {};
export const PANEL_ALIASES: Readonly<Record<string, string>> = panelAliases;

/** An old name of a panel type (its sessions, links and remembered tiles open the new one). */
export function registerPanelAlias(from: string, to: string): void {
  panelAliases[from] = to;
  declareContribution('panels', from);
}

/** The current name of a panel type (an old name is redirected). */
export function canonicalPanelType<T extends string>(contentType: T): T | string {
  return PANEL_ALIASES[contentType] ?? contentType;
}

/** Panel types that were retired and moved elsewhere: opening one runs its replacement (co-accessibility → Plots). */
interface RetiredPanel {
  open: () => unknown;
  /** Retired only while this holds (a feature flag); unset: always. */
  when?: () => boolean;
  /** While retired, its rail tile and strip chip stay (a shortcut to the replacement); unset: they go. */
  keepTile?: () => boolean;
  /** While retired, its ⌘K panel item goes too (the panel is removed, not moved); unset: the item stays and opens the
   *  replacement. */
  dropPaletteItem?: boolean;
  /** The panel type its replacement lives in, while retired: closing the retired type (a script's close_panel) closes
   *  that one, as opening it opened it (the insertion lens → Variants). Unset: closing it closes nothing. */
  closes?: string;
}
const retiredPanels = new Map<string, RetiredPanel>();
export function registerRetiredPanel(contentType: string, open: () => unknown, opts: Omit<RetiredPanel, 'open'> = {}): void {
  retiredPanels.set(contentType, { open, ...opts });
}
/** The replacement of a retired panel type (undefined: not retired, or not now). */
export const retiredPanelOpener = (contentType: string): (() => unknown) | undefined => {
  const r = retiredPanels.get(contentType);
  return r && (!r.when || r.when()) ? r.open : undefined;
};
/** The panel type a close of a retired panel type closes (undefined: not retired now, or it names none). */
export const retiredPanelCloses = (contentType: string): string | undefined => {
  const r = retiredPanels.get(contentType);
  return r && (!r.when || r.when()) ? r.closes : undefined;
};
/**
 * Panel types that keep opening as themselves but have no tile (rail, strip, eye menu) while `when` holds: the
 * standalone graph view in 3.2.1 (⌘K, links, scripts and Variants › Inspect open it). Their ⌘K item stays.
 */
const tilelessPanels = new Map<string, () => boolean>();
export function registerTilelessPanel(contentType: string, when: () => boolean = () => true): void {
  tilelessPanels.set(contentType, when);
}

/** A retired panel type whose launcher tile is gone (retired now, and no shortcut kept), or a tileless one. */
export const retiredPanelTileHidden = (contentType: string): boolean => {
  if (tilelessPanels.get(contentType)?.()) return true;
  const r = retiredPanels.get(contentType);
  return Boolean(r && (!r.when || r.when()) && !(r.keepTile?.()));
};

/** A retired panel type whose ⌘K item is gone too (retired now, and removed rather than moved). */
export const retiredPanelPaletteHidden = (contentType: string): boolean => {
  const r = retiredPanels.get(contentType);
  return Boolean(r?.dropPaletteItem && (!r.when || r.when()));
};

type MigratedPanel = Record<string, unknown> & { contentType: string };
/** A migration's answer: the panel as this build has it, the panels it becomes (one keeps its id), or null (no change). */
type PanelMigration = (panel: MigratedPanel) => MigratedPanel | MigratedPanel[] | null;
const panelMigrations: PanelMigration[] = [];

/**
 * A panel type's own older formats (a panel that moved to another type, say): `migrate` returns the panel as this
 * build has it, or null when it has nothing to change. Runs after the renames, wherever they run.
 */
export function registerPanelMigration(migrate: PanelMigration): void {
  panelMigrations.push(migrate);
}

type SavedState = Record<string, unknown>;
/** A whole saved state's older formats (panels that merge into one, say): the state as this build has it. */
type StateMigration = (state: SavedState) => SavedState;
const stateMigrations: StateMigration[] = [];

/**
 * A migration that needs the whole saved state (several panels at once, the full view, other session fields), as
 * 3.2.1's Insertion lens → Variants merge: undo snapshots and crash recovery run it (stores/historySlice.ts) before the
 * panel migrations. (Session import calls the feature's own function, api/session.ts.)
 */
export function registerStateMigration(migrate: StateMigration): void {
  if (!stateMigrations.includes(migrate)) stateMigrations.push(migrate);
}

/** A saved state with the registered whole-state migrations applied (none: the same object). */
export function migrateSavedState<T>(state: T): T {
  if (!state || typeof state !== 'object') return state;
  let out = state as unknown as SavedState;
  for (const m of stateMigrations) out = m(out);
  return out as unknown as T;
}

/**
 * Panels restored from a session, snapshot or crash recovery, with renamed types redirected (and the registered
 * migrations applied). Panel ids stay as they were: the full view, the selection and the drawer refer to panels by id.
 */
export function migratePanelAliases<T extends { contentType: string }>(panels: T[]): T[] {
  if (!Array.isArray(panels)) return panels;
  return panels.flatMap(panel => {
    const to = panel && typeof panel.contentType === 'string' ? PANEL_ALIASES[panel.contentType] : undefined;
    let out: T[] = [to ? { ...panel, contentType: to } : panel];
    for (const migrate of panelMigrations) {
      out = out.flatMap(p => {
        if (!p || typeof p.contentType !== 'string') return [p];
        const next = migrate(p as unknown as MigratedPanel);
        return next == null ? [p] : (Array.isArray(next) ? next : [next]) as unknown as T[];
      });
    }
    return out;
  });
}

export function registerAnalysisPanel(plugin: AnalysisPanelPlugin): void {
  if (registry.has(plugin.contentType)) {
    console.warn(`[plugins] Overwriting analysis panel "${plugin.contentType}"`);
  }
  // Default singleton to true
  if (plugin.singleton === undefined) {
    plugin.singleton = true;
  }
  registry.set(plugin.contentType, plugin);
  declareContribution('panels', plugin.contentType);
}

export function getAnalysisPanel(contentType: string): AnalysisPanelPlugin | undefined {
  return registry.get(contentType) ?? registry.get(canonicalPanelType(contentType));
}

export function getAllAnalysisPanels(): AnalysisPanelPlugin[] {
  return Array.from(registry.values());
}

export function isAnalysisPanel(contentType: string): boolean {
  return registry.has(contentType) || registry.has(canonicalPanelType(contentType));
}

export function normalizeAnalysisPanelContentTypes(contentTypes: Iterable<unknown>): string[] {
  const seen = new Set<string>();
  const normalized: string[] = [];
  for (const raw of contentTypes) {
    if (typeof raw !== 'string') continue;
    const contentType = canonicalPanelType(raw);
    if (!registry.has(contentType) || seen.has(contentType)) continue;
    seen.add(contentType);
    normalized.push(contentType);
  }
  return normalized;
}

export function getAnalysisPanelLabel(contentType: string, compact = false): string {
  const plugin = getAnalysisPanel(contentType);
  if (!plugin) return contentType;
  return compact ? (plugin.shortLabel || plugin.label) : plugin.label;
}

export function findOpenAnalysisPanel<T extends PanelLike>(
  panels: readonly T[],
  contentType: string,
): T | undefined {
  const type = canonicalPanelType(contentType);
  if (!registry.has(type)) return undefined;
  return panels.find(panel => canonicalPanelType(panel.contentType) === type && !panel.collapsed);
}

export function describePanelProvenance(contentType: string): string {
  const plugin = getAnalysisPanel(contentType);
  if (!plugin) return contentType;
  const parts = [plugin.description].filter(Boolean) as string[];
  if (plugin.settingsTargets?.length) {
    parts.push(`Settings: ${plugin.settingsTargets.join(', ')}`);
  }
  if (plugin.sessionKeys?.length) {
    parts.push(`Session: ${plugin.sessionKeys.join(', ')}`);
  }
  if (plugin.apiEndpoints?.length) {
    parts.push(`API: ${plugin.apiEndpoints.join(', ')}`);
  }
  return parts.join(' · ');
}

export interface SettingsTargetLink {
  label: string;
  sectionId?: string;
  subsectionId?: string;
  panelType?: string;
  title: string;
}

const SETTINGS_TARGET_LINKS: Record<string, Omit<SettingsTargetLink, 'label'>> = {
  'Analysis & Reproducibility': {
    sectionId: 'analysis',
    subsectionId: 'analysis.reproducibility',
    title: 'Open Settings > Analysis & Reproducibility',
  },
  'Labeling & Quality': {
    panelType: 'colormap',
    title: 'Open Labeling',
  },
  Clustering: {
    panelType: 'cluster-detail',
    title: 'Open Clusters panel',
  },
  'Cluster Detail': {
    panelType: 'cluster-detail',
    title: 'Open Clusters panel',
  },
  'Peak Detection': {
    panelType: 'cluster-features',
    sectionId: 'analysis',
    subsectionId: 'analysis.peaks',
    title: 'Open peak rules',
  },
  'Cluster Feature Rules': {
    panelType: 'cluster-features',
    title: 'Open Rules panel',
  },
  'Analysis Rules': {
    panelType: 'cluster-features',
    title: 'Open Rules panel',
  },
  'Footprint Analysis': {
    panelType: 'footprint-analysis',
    title: 'Open Footprints panel',
  },
  'Selected Genes': {
    panelType: 'transcription-state',
    title: 'Open selected genes (Find › State rules)',
  },
  'Read Selection': {
    panelType: 'read-stats',
    title: 'Open Read Stats panel',
  },
  Genome: {
    sectionId: 'genome',
    subsectionId: 'genome.reference',
    title: 'Open Settings > Reference & Tracks',
  },
  'DAF-C': {
    panelType: 'contact-map',
    title: 'Open Contacts panel',
  },
  'Primer Design': {
    panelType: 'primer-design',
    title: 'Open Primers panel',
  },
  'Capture Regions': {
    panelType: 'primer-design',
    title: 'Open Primers > Capture',
  },
  'Capture Design': {
    panelType: 'primer-design',
    title: 'Open Primers > Capture',
  },
  Session: {
    sectionId: 'file',
    subsectionId: 'file.session',
    title: 'Open Settings > Data & Sessions',
  },
  Tracks: {
    panelType: 'track-browser',
    sectionId: 'genome',
    subsectionId: 'genome.online',
    title: 'Open Tracks panel',
  },
  'Track Browser': {
    panelType: 'track-browser',
    title: 'Open Tracks panel',
  },
  Annotations: {
    panelType: 'annotations',
    title: 'Open Annotations panel',
  },
};

export function getSettingsTargetLink(label: string): SettingsTargetLink {
  const mapped = SETTINGS_TARGET_LINKS[label];
  if (mapped) return { label, ...mapped };
  return {
    label,
    sectionId: 'analysis',
    title: `Open settings related to ${label}`,
  };
}

export function getPanelSettingsLinks(contentType: string): SettingsTargetLink[] {
  const plugin = getAnalysisPanel(contentType);
  if (!plugin?.settingsTargets?.length) return [];
  const seen = new Set<string>();
  const links: SettingsTargetLink[] = [];
  for (const target of plugin.settingsTargets) {
    if (seen.has(target)) continue;
    seen.add(target);
    links.push(getSettingsTargetLink(target));
  }
  return links;
}

/** Full names of the launcher groups (the eye menu, the palette's keywords). */
export const GROUP_LABELS: Record<RailGroup, string> = RAIL_GROUP_LABELS;

export interface GroupedPlugins {
  group: RailGroup;
  label: string;
  plugins: AnalysisPanelPlugin[];
}

/**
 * The panels with a launcher, by group in rail order (find, reads, variants, compare, data, view, tools, other).
 * `launchers: 'tiles'` (default) leaves out the panels whose launcher is the Help menu (Tutorial): the rail, the strip
 * and the eye menu; `'all'` keeps them (the command palette).
 */
export function getGroupedAnalysisPanels(opts: { launchers?: 'tiles' | 'all' } = {}): GroupedPlugins[] {
  // The server marks public pages before any script runs (see utils/publicMode).
  const publicServer = isPublicServerPage();
  // A Preview feature's panel has no launcher (rail, strip, palette) while previews are off; a session's stays open.
  const all = getAllAnalysisPanels().filter(p => !(publicServer && p.hostOnly) && !previewHidden(p.preview)
    && (opts.launchers === 'all' || (p.launcher !== 'help' && !retiredPanelTileHidden(p.contentType))));
  const groups: GroupedPlugins[] = [];
  for (const g of RAIL_GROUP_ORDER) {
    const plugins = all
      .map((plugin, index) => ({ plugin, index }))
      .filter(({ plugin }) => railGroupOf(plugin.group) === g)
      .sort((a, b) => (a.plugin.stripOrder ?? 1e6) - (b.plugin.stripOrder ?? 1e6) || a.index - b.index)
      .map(({ plugin }) => plugin);
    if (plugins.length > 0) groups.push({ group: g, label: GROUP_LABELS[g], plugins });
  }
  return groups;
}

/** The launcher group a panel type is in (undefined: not registered). */
export function railGroupOfPanel(contentType: string): RailGroup | undefined {
  const plugin = getAnalysisPanel(contentType);
  return plugin ? railGroupOf(plugin.group) : undefined;
}
