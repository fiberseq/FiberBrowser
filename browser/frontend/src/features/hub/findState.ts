/**
 * The Find tabs' session state inside the Feature hub (`featureHub.find`, HUB_32 P4):
 * - `nucleosomes`: the Nucleosomes tab's analyses. The 3.1.1 panel was non-singleton so several could show different
 *   scopes; the tab keeps a list instead, each with its own settings (the old `panels[].nucleosomes`) and id. The id is
 *   what the nucleosome code keys on (jobs, geometry runs, `browser:nuc-geometry:<id>` set ids), so a migrated panel's
 *   analysis keeps the panel's id (`legacyPanelId`) and every selection, saved geometry and association run that named
 *   it still resolves. New analyses are `hub-<n>`.
 * - `dots`: Find tabs a migration brought in besides the one shown (a dot on their tab until opened).
 */
import type { NucPanelState } from '../nucleosomes/types';

/** The Find tabs' ids and the panel types they host (findTabs.ts registers them). */
export const FIND_TABS = {
  footprints: 'footprint-analysis',
  nfrs: 'accessibility',
  nucleosomes: 'nucleosomes',
} as const;
export type FindTabId = keyof typeof FIND_TABS;
export const FIND_TAB_OF_PANEL: Record<string, FindTabId> = Object.fromEntries(
  Object.entries(FIND_TABS).map(([tab, panel]) => [panel, tab as FindTabId]),
) as Record<string, FindTabId>;

export interface NucAnalysis {
  id: string;
  label: string;
  config: NucPanelState;
  /** The 3.1.x nucleosome panel this analysis came from (its id is kept as the analysis id). */
  legacyPanelId?: string;
}

export interface HubNucAnalyses {
  active: string | null;
  analyses: NucAnalysis[];
}

export interface HubFindState {
  nucleosomes?: HubNucAnalyses;
  dots?: string[];
}

const ID_RE = /^[A-Za-z0-9][A-Za-z0-9:._-]{0,127}$/;

export function normalizeNucAnalyses(v: unknown): HubNucAnalyses | undefined {
  const o = v as { active?: unknown; analyses?: unknown } | null | undefined;
  if (!o || typeof o !== 'object' || !Array.isArray(o.analyses)) return undefined;
  const seen = new Set<string>();
  const analyses = o.analyses.flatMap(raw => {
    const a = raw as Record<string, unknown> | null;
    if (!a || typeof a !== 'object' || typeof a.id !== 'string' || !ID_RE.test(a.id) || seen.has(a.id)) return [];
    seen.add(a.id);
    return [{ id: a.id, label: typeof a.label === 'string' && a.label.trim() ? a.label.trim().slice(0, 80) : a.id,
      config: (a.config && typeof a.config === 'object' ? a.config : {}) as NucPanelState,
      ...(typeof a.legacyPanelId === 'string' && a.legacyPanelId ? { legacyPanelId: a.legacyPanelId } : {}) }];
  });
  const active = typeof o.active === 'string' && seen.has(o.active) ? o.active : analyses[0]?.id ?? null;
  return { active, analyses };
}

export function normalizeHubFind(v: unknown): HubFindState | undefined {
  if (!v || typeof v !== 'object') return undefined;
  const o = v as Record<string, unknown>;
  const nucleosomes = normalizeNucAnalyses(o.nucleosomes);
  const dots = Array.isArray(o.dots) ? [...new Set(o.dots.filter((x): x is string => typeof x === 'string' && /^[a-z][a-z0-9-]{0,47}$/.test(x)))] : [];
  if (!nucleosomes && !dots.length) return undefined;
  return { ...(nucleosomes ? { nucleosomes } : {}), ...(dots.length ? { dots } : {}) };
}

/** The next free `hub-<n>` id. */
export function nextHubAnalysisId(analyses: ReadonlyArray<{ id: string }>): string {
  let n = 1;
  const ids = new Set(analyses.map(a => a.id));
  while (ids.has(`hub-${n}`)) n++;
  return `hub-${n}`;
}

/** Every analysis id (their geometry runs stay while the analysis is listed, shown or not). */
export function nucAnalysisIds(find: HubFindState | undefined | null): string[] {
  return find?.nucleosomes?.analyses.map(a => a.id) ?? [];
}

/** The active analysis (null: none yet). */
export function activeNucAnalysis(find: HubFindState | undefined | null): NucAnalysis | null {
  const n = find?.nucleosomes;
  if (!n) return null;
  return n.analyses.find(a => a.id === n.active) ?? n.analyses[0] ?? null;
}
