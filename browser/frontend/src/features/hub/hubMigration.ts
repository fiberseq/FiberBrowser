/**
 * Sessions and snapshots with the Find panels open (HUB_32 P4b, hub workspace flag on only).
 *
 * A pure function over a saved frontend record (a session's `frontend`, a history snapshot's `state`, a crash-recovery
 * snapshot): it sees the panels, the hub's state, the full view and the hidden tiles together, which a per-panel
 * migration cannot.
 * - Every `footprint-analysis`, `accessibility` and `nucleosomes` panel becomes the one docked `feature-hub` panel. It
 *   takes the place of the hub panel the session already has, or of the first migrated panel (its layout fields).
 * - The tab shown: the session's focused panel (its full view) if it is one of them, else the right-most migrated
 *   panel. The others get a dot on their tab. The full-window hub is never opened by a migration (owner Q3).
 * - Each nucleosome panel becomes one analysis of the Nucleosomes tab with its settings, keeping the panel id as the
 *   analysis id (`legacyPanelId`), so `browser:nuc-geometry:<legacyPanelId>` (selections, saved geometries,
 *   association runs) still resolves.
 * - Lab pack absent: `accessibility` panels are left alone (the pack-state filter drops them, as before).
 * - `feature-hub` in the hidden tiles is shown again, with a notice: otherwise every Find entry point would be gone.
 * - The Transcription panel (`transcription-state`, removed in 3.2 P8) migrates the same way to Find › State rules: the
 *   hub panel takes its place, the tab is `state-rules` when it is the focused or right-most of the migrated panels,
 *   and `stateRules` gets the panel's gene as a picked-gene TSS anchor (stateRules/migration.ts
 *   migrateTranscriptionPanel). A notice says so, and what did not carry over.
 * - Idempotent: a 3.2 save carries a legacy panel for the active Find tab (marked `hubLegacy`, written for 3.1.x by
 *   {@link legacyFindPanelsForSave}); loading it again merges it into the hub, whose own state wins.
 */
import { create } from 'zustand';
import type { NucPanelState } from '../nucleosomes/types';
import { isAnalysisPanel } from '../../plugins/registry';
import { hubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { hubFindParams } from './findParams';
import { FIND_TABS, FIND_TAB_OF_PANEL, normalizeHubFind, nucAnalysisIds, type FindTabId, type HubFindState, type NucAnalysis } from './findState';
import { migrateTranscriptionPanel } from '../stateRules/migration';

type Rec = Record<string, unknown>;
type Panel = Rec & { id: string; contentType: string };

export const HUB_PANEL = 'feature-hub';
/** The legacy panel a 3.2 save writes for 3.1.x readers. */
export const LEGACY_MARK = 'hubLegacy';

export const HIDDEN_HUB_NOTICE = 'The Feature hub tile was hidden: it is shown again, because Footprints, NFRs and Nucleosomes are its tabs now.';

/** The retired Transcription panel (3.2 P8) and the hub tab that replaces it. */
export const TRANSCRIPTION_PANEL = 'transcription-state';
export const STATE_RULES_TAB = 'state-rules';
export const TRANSCRIPTION_NOTICE = 'The Transcription panel was removed in FiberBrowser 3.2: this session opens Find › State rules in the Feature hub instead.';

/** The hub tab each migrated panel type lands on. */
const TAB_OF_PANEL: Record<string, string> = { ...FIND_TAB_OF_PANEL, [TRANSCRIPTION_PANEL]: STATE_RULES_TAB };

export interface FindMigrationOptions {
  /** The NFR pack is in this build (its tab exists). */
  nfrPack: boolean;
}

export interface FindMigrationResult<T> {
  state: T;
  /** Something changed. */
  changed: boolean;
  /** Lines for the user (the hidden hub tile shown again). */
  notices: string[];
}

const isPanel = (p: unknown): p is Panel => Boolean(p && typeof p === 'object' && typeof (p as Panel).id === 'string' && typeof (p as Panel).contentType === 'string');

/** Layout fields a hub panel takes from the panel whose place it takes (everything but identity and content). */
function layoutOf(p: Panel): Rec {
  const { id: _id, contentType: _ct, nucleosomes: _n, datasetId: _d, subTracks: _s, [LEGACY_MARK]: _l, ...rest } = p;
  return rest;
}

function hubPanelFrom(at: Panel, used: Set<string>): Panel {
  let id = 'panel-feature-hub';
  for (let n = 2; used.has(id); n++) id = `panel-feature-hub-${n}`;
  return { ...layoutOf(at), id, contentType: HUB_PANEL, datasetId: null, subTracks: [], collapsed: false };
}

/**
 * Migrate one saved state (session frontend or snapshot). With nothing to migrate the same object comes back.
 * `historySnapshots` (a session's undo history) are migrated too.
 */
export function migrateFindState<T extends Rec>(state: T, opts: FindMigrationOptions): FindMigrationResult<T> {
  if (!state || typeof state !== 'object') return { state, changed: false, notices: [] };
  const notices: string[] = [];
  let out: Rec = state;
  let changed = false;

  // The hidden hub tile comes back (the Find tiles are gone with the flag on: it is their way in).
  if (Array.isArray(out.hiddenStripPanels) && out.hiddenStripPanels.includes(HUB_PANEL)) {
    out = { ...out, hiddenStripPanels: out.hiddenStripPanels.filter(t => t !== HUB_PANEL) };
    notices.push(HIDDEN_HUB_NOTICE);
    changed = true;
  }

  const panels: unknown[] = Array.isArray(out.panels) ? out.panels : [];
  const migratable = (p: unknown): p is Panel => isPanel(p) && p.contentType in TAB_OF_PANEL && (opts.nfrPack || p.contentType !== FIND_TABS.nfrs);
  const found = panels.filter(migratable);
  if (found.length) {
    changed = true;
    const used = new Set(panels.filter(isPanel).map(p => p.id));
    const existingHub = panels.find((p): p is Panel => isPanel(p) && p.contentType === HUB_PANEL);
    // Live panels (not the 3.1.x shadow of a 3.2 save) decide the tab and take the hub's place.
    const live = found.filter(p => p[LEGACY_MARK] !== true);
    // A minimized hub opens when a live Find panel was open (its content would land in a minimized panel otherwise).
    const hub = existingHub ? (existingHub.collapsed && live.some(p => !p.collapsed) ? { ...existingHub, collapsed: false } : existingHub)
      : hubPanelFrom(found[0], used);
    const nextPanels: unknown[] = [];
    let placed = Boolean(existingHub);
    for (const p of panels) {
      if (migratable(p)) {
        if (!placed) { nextPanels.push(hub); placed = true; }
        continue;
      }
      nextPanels.push(p === existingHub ? hub : p);
    }

    // The hub's state: the tab shown, the dots, the nucleosome analyses.
    const featureHub = (out.featureHub && typeof out.featureHub === 'object' ? out.featureHub : {}) as Rec;
    const ui = (featureHub.ui && typeof featureHub.ui === 'object' ? featureHub.ui : {}) as Rec;
    const find: HubFindState = normalizeHubFind(featureHub.find) ?? {};
    const focusedId = typeof out.fullViewPanelId === 'string' ? out.fullViewPanelId : null;
    const focused = live.find(p => p.id === focusedId);
    const shown = focused ?? live[live.length - 1];
    let tab = typeof ui.tab === 'string' ? ui.tab : undefined;
    let dots = find.dots ?? [];
    if (shown) {
      tab = TAB_OF_PANEL[shown.contentType];
      const others = [...new Set(live.map(p => TAB_OF_PANEL[p.contentType]))].filter(t => t !== tab);
      dots = [...new Set([...dots, ...others])].filter(t => t !== tab);
    }

    const nucPanels = found.filter(p => p.contentType === FIND_TABS.nucleosomes);
    let nucleosomes = find.nucleosomes;
    if (nucPanels.length) {
      const analyses: NucAnalysis[] = [...(nucleosomes?.analyses ?? [])];
      const known = new Set([...nucAnalysisIds(find), ...analyses.map(a => a.legacyPanelId).filter((x): x is string => Boolean(x))]);
      const fresh = nucPanels.filter(p => !known.has(p.id));
      fresh.forEach(p => {
        analyses.push({ id: p.id, label: nucLabel(analyses.length, fresh.length), config: (p.nucleosomes && typeof p.nucleosomes === 'object' ? p.nucleosomes : {}) as NucPanelState,
          legacyPanelId: p.id });
      });
      // The analysis shown: the focused (or right-most) nucleosome panel's if it is a live one, else the hub's own.
      const liveNuc = live.filter(p => p.contentType === FIND_TABS.nucleosomes);
      const pick = (focused?.contentType === FIND_TABS.nucleosomes ? focused : liveNuc[liveNuc.length - 1])?.id;
      const active = pick && analyses.some(a => a.id === pick) ? pick : nucleosomes?.active ?? analyses[analyses.length - 1]?.id ?? null;
      nucleosomes = { active, analyses };
    }

    // The Transcription panel's gene becomes a State rules anchor (its own states have no generic equivalent).
    const transcription = found.find(p => p.contentType === TRANSCRIPTION_PANEL);
    if (transcription) {
      const m = migrateTranscriptionPanel({
        relativeGene: (out.relativeGene ?? null) as { id?: string; name?: string | null } | null,
        relativeTSS: typeof out.relativeTSS === 'number' ? out.relativeTSS : null,
        transcriptionStateFilters: (out.transcriptionStateFilters ?? null) as Record<string, unknown> | null,
        panelOpen: true,
      }, (out.stateRules && typeof out.stateRules === 'object' ? out.stateRules : undefined) as never);
      out = { ...out, stateRules: m.config };
      notices.push(TRANSCRIPTION_NOTICE, ...m.notes);
    }

    const nextFind: HubFindState = { ...find, ...(nucleosomes ? { nucleosomes } : {}) };
    if (dots.length) nextFind.dots = dots; else delete nextFind.dots;
    out = {
      ...out,
      panels: nextPanels,
      featureHub: { ...featureHub, ui: { ...ui, ...(tab ? { tab } : {}) }, find: nextFind },
      ...(focused ? { fullViewPanelId: hub.id } : found.some(p => p.id === focusedId) ? { fullViewPanelId: null } : {}),
    };
    // Panel selections (shift-click) keep only panels still there.
    const sup = out.supplementalUiState as Rec | undefined;
    if (sup && Array.isArray(sup.selectedPanelIds)) {
      const gone = new Set(found.map(p => p.id));
      out = { ...out, supplementalUiState: { ...sup, selectedPanelIds: sup.selectedPanelIds.filter(id => !gone.has(id as string)) } };
    }
    if (Array.isArray(out.selectedPanelIds)) {
      const gone = new Set(found.map(p => p.id));
      out = { ...out, selectedPanelIds: (out.selectedPanelIds as unknown[]).filter(id => !gone.has(id as string)) };
    }
  }

  // A session's undo history.
  if (Array.isArray(out.historySnapshots)) {
    let any = false;
    const snaps = out.historySnapshots.map(raw => {
      const snap = raw as { state?: Rec };
      if (!snap?.state) return raw;
      const r = migrateFindState(snap.state, opts);
      if (!r.changed) return raw;
      any = true;
      return { ...snap, state: r.state };
    });
    if (any) { out = { ...out, historySnapshots: snaps }; changed = true; }
  }
  return { state: (changed ? out : state) as T, changed, notices };
}

/** A migrated panel's analysis name: one panel is "This view"; several are numbered as they were laid out. */
function nucLabel(existing: number, freshCount: number): string {
  return existing === 0 && freshCount === 1 ? 'This view' : `Nucleosomes ${existing + 1}`;
}

/** The tab a hub shows that is a Find tab (null: another tab). */
const findTabOf = (tab: unknown): FindTabId | null => (typeof tab === 'string' && tab in FIND_TABS ? tab as FindTabId : null);

/** As 3.1.x keeps a nucleosome panel's tab: the hub's split of Charts is Charts there. */
function legacyNucConfig(config: NucPanelState): NucPanelState {
  const view = config.regularity?.view;
  if (view !== 'regularity' && view !== 'patches' && view !== 'spacing') return config;
  return { ...config, regularity: { ...config.regularity, view: 'charts' } };
}

/**
 * For FiberBrowser 3.1.x readers (`sessionLegacyPanels`, default on): a saved session's panels with a legacy panel
 * for the docked hub's active Find tab, right after the hub panel (marked `hubLegacy`; 3.1.x opens it as its panel).
 * The nucleosome panel's id is the active analysis's id, so its geometry set id is the same in both builds.
 */
export function legacyFindPanelsForSave(saved: Rec, opts: FindMigrationOptions): Rec {
  if (!Array.isArray(saved.panels)) return saved;
  const panels = saved.panels as unknown[];
  const hubAt = panels.findIndex(p => isPanel(p) && p.contentType === HUB_PANEL);
  if (hubAt < 0) return saved;
  const featureHub = (saved.featureHub ?? {}) as { ui?: { tab?: unknown }; find?: unknown };
  const tab = findTabOf(featureHub.ui?.tab);
  if (!tab || (tab === 'nfrs' && !opts.nfrPack)) return saved;
  const type = FIND_TABS[tab];
  if (panels.some(p => isPanel(p) && p.contentType === type)) return saved;
  const hub = panels[hubAt] as Panel;
  const used = new Set(panels.filter(isPanel).map(p => p.id));
  let entry: Panel;
  if (tab === 'nucleosomes') {
    const find = normalizeHubFind(featureHub.find);
    const nuc = find?.nucleosomes;
    const a = nuc?.analyses.find(x => x.id === nuc.active) ?? nuc?.analyses[0];
    if (!a) return saved;
    entry = { ...layoutOf(hub), id: a.id, contentType: type, datasetId: null, subTracks: [], collapsed: false, nucleosomes: legacyNucConfig(a.config), [LEGACY_MARK]: true };
  } else {
    let id = `panel-${type}`;
    for (let n = 2; used.has(id); n++) id = `panel-${type}-${n}`;
    entry = { ...layoutOf(hub), id, contentType: type, datasetId: null, subTracks: [], collapsed: false, [LEGACY_MARK]: true };
  }
  if (used.has(entry.id)) return saved;
  return { ...saved, panels: [...panels.slice(0, hubAt + 1), entry, ...panels.slice(hubAt + 1)] };
}

// ------------------------------------------------------------------------------------------------ notices

/** Notices from migrations (the hidden hub tile shown again): the restore message says them, and the hub's status line
 * keeps them until dismissed. */
export const useFindNotices = create<{ notices: string[] }>(() => ({ notices: [] }));
/** The notices for the restore message (they stay on the hub's status line until dismissed). */
export function findMigrationNotices(): string[] { return useFindNotices.getState().notices; }
export function addFindMigrationNotices(n: string[]): void {
  if (n.length) useFindNotices.setState(s => ({ notices: [...new Set([...s.notices, ...n])] }));
}
export function dismissFindMigrationNotices(): void { useFindNotices.setState({ notices: [] }); }

// ------------------------------------------------------------------------------------------------ wiring

/** This build's options (the NFR pack is registered when its panel type is). */
export const findMigrationOptions = (): FindMigrationOptions => ({ nfrPack: isAnalysisPanel('accessibility') });

/**
 * A restored session, snapshot or crash-recovery state, migrated when the hub workspace flag is on (off: unchanged,
 * the 3.1.1 behaviour). Its notices go to the restore message.
 */
export function migrateFindIfOn<T extends Rec>(state: T): T {
  if (!hubWorkspaceEnabled() || !state || typeof state !== 'object') return state;
  const r = migrateFindState(state, findMigrationOptions());
  addFindMigrationNotices(r.notices);
  return r.state;
}

/** A session being saved: the legacy Find panel for 3.1.x readers (flag on and `sessionLegacyPanels` on). */
export function legacyFindPanelsIfOn<T extends Rec>(saved: T): T {
  if (!hubWorkspaceEnabled() || !hubFindParams().sessionLegacyPanels) return saved;
  return legacyFindPanelsForSave(saved, findMigrationOptions()) as T;
}

/**
 * This viewer's own hidden tiles (remembered on this computer, not in a session): with the flag on, a hidden hub tile
 * is shown again, with the notice. Called at start-up and whenever the flag turns on.
 */
export function showHiddenHubTile(st: { hiddenStripPanels: Set<string>; setHiddenStripPanels: (t: string[]) => void }): boolean {
  if (!hubWorkspaceEnabled() || !st.hiddenStripPanels?.has(HUB_PANEL)) return false;
  st.setHiddenStripPanels([...st.hiddenStripPanels].filter(t => t !== HUB_PANEL));
  addFindMigrationNotices([HIDDEN_HUB_NOTICE]);
  return true;
}
