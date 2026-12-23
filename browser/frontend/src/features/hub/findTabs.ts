/**
 * The hub's Find tabs (3.2, HUB_32 P4a): Footprint classes, NFR families and Nucleosomes host the 3.1.1 panels' own
 * bodies (FootprintAnalysisPanel, AccessibilityPanel, NucleosomePanel), registered through registerHubTab. NFR
 * families is registered by the lab pack (lab/nfr/register.tsx), so a build without the pack has no tab.
 *
 * With the hub workspace flag on, the three panel types are retired: every opener (⌘K, openAnalysisPanel and the tour
 * reveals that go through it, hub hit links, copilot and Jupyter open_panel, app commands) opens the docked hub at the
 * tab, and their rail tiles go unless `hubFindShortcuts` is on. The plugins stay registered (sessions, links, copilot).
 * With the flag off nothing changes: the panels open as in 3.1.1.
 *
 * This module imports no panel components (lazy bodies only).
 */
import { createElement, lazy, type ComponentType } from 'react';
import { registerPanelMigration, registerRetiredPanel } from '../../plugins/registry';
import { LEGACY_MARK, showHiddenHubTile } from './hubMigration';
import { useBrowserStore } from '../../stores/browserStore';
import { Footprint } from '../../components/ui/Icons';
import { NucleosomeIcon } from '../nucleosomes/icon';
import { hubWorkspaceEnabled, onHubWorkspaceFlag } from '../plots/hubWorkspaceFlag';
import { useWorkspaceStore } from '../plots/workspace';
import { hubFindParams } from './findParams';
import { registerHubTab, type HubTabDef, type HubTabProps } from './tabRegistry';

import { FIND_TABS, FIND_TAB_OF_PANEL, type FindTabId } from './findState';
export { FIND_TABS, FIND_TAB_OF_PANEL, type FindTabId };

/** The colour landmarks (the panels' header colours). */
export const FIND_COLOURS: Record<FindTabId, string> = { footprints: '#10b981', nfrs: '#c026d3', nucleosomes: '#15803d' };

/**
 * Open the hub at a Find tab: the full-window hub shows it if that is open; otherwise the docked hub opens (or is
 * revealed) at the tab. Never opens the full window. `analysis`: the Nucleosomes analysis to show.
 */
export function openHubFindTab(tab: FindTabId, opts: { analysis?: string } = {}): void {
  const st = useBrowserStore.getState();
  st.setFeatureHub(h => {
    const nuc = h.find?.nucleosomes;
    const pick = tab === 'nucleosomes' && opts.analysis && nuc?.analyses.some(a => a.id === opts.analysis) ? opts.analysis : null;
    return {
      ui: { ...h.ui, offset: 0, tab },
      ...(pick && nuc ? { find: { ...h.find, nucleosomes: { ...nuc, active: pick } } } : {}),
    };
  });
  if (useWorkspaceStore.getState().view === 'hub') return;
  st.openAnalysisPanel('feature-hub' as never);
}

/** Panels that open a hit's link at a place of their own (Variants: Inspect, the hit as focus): true = handled. */
interface HitLinkOpener { open: (payload: unknown) => boolean; label?: (payload: unknown) => string | null }
const hitLinkOpeners = new Map<string, HitLinkOpener>();
export function registerHitLinkOpener(panel: string, opener: HitLinkOpener): void { hitLinkOpeners.set(panel, opener); }

/** A hub hit's "open in its panel" link: with the flag on a Find panel's link opens its tab (a nucleosome geometry's
 * at its analysis, the `panelId` it carries); otherwise the panel opens as before. */
export function openHitLink(link: { panel: string; payload?: unknown }): void {
  if (hitLinkOpeners.get(link.panel)?.open(link.payload)) return;
  const tab = FIND_TAB_OF_PANEL[link.panel];
  if (tab && hubWorkspaceEnabled()) {
    const analysis = (link.payload as { panelId?: unknown } | undefined)?.panelId;
    openHubFindTab(tab, typeof analysis === 'string' ? { analysis } : {});
    return;
  }
  useBrowserStore.getState().openAnalysisPanel(link.panel as never);
}

export const hitLinkLabel = (link: { panel: string; payload?: unknown }): string =>
  hitLinkOpeners.get(link.panel)?.label?.(link.payload)
  ?? (FIND_TAB_OF_PANEL[link.panel] && hubWorkspaceEnabled() ? 'Open in its tab' : 'Open in its panel');

/** A Find panel is on screen: its panel is open, or (flag on) the hub shows its tab (docked or full window). */
export function findPanelShown(panelType: string): boolean {
  const st = useBrowserStore.getState();
  if (st.panels.some(p => p.contentType === panelType && !p.collapsed)) return true;
  const tab = FIND_TAB_OF_PANEL[panelType];
  if (!tab || !hubWorkspaceEnabled() || st.featureHub?.ui?.tab !== tab) return false;
  return useWorkspaceStore.getState().view === 'hub' || st.panels.some(p => p.contentType === 'feature-hub' && !p.collapsed);
}

/** The panel type's opener while the flag is on (a hit link may carry the nucleosome analysis as `panelId`). */
function retire(tab: FindTabId): void {
  registerRetiredPanel(FIND_TABS[tab], () => openHubFindTab(tab), {
    when: () => hubWorkspaceEnabled(),
    keepTile: () => hubFindParams().hubFindShortcuts,
  });
}

/** Register one Find tab (and retire its panel type while the flag is on). Used by the lab pack for NFR families. */
export function registerFindTab(tab: FindTabId, def: Omit<HubTabDef, 'id' | 'section' | 'colour' | 'panelType'>): () => void {
  retire(tab);
  return registerHubTab({ ...def, id: tab, section: 'find', colour: FIND_COLOURS[tab], panelType: FIND_TABS[tab] });
}

const icon = (C: ComponentType<{ size?: number }>) => createElement(C, { size: 14 });

const FootprintsBody = lazy(() => import('./findTabBodies').then(m => ({ default: m.FootprintsHubTab as ComponentType<HubTabProps> })));
const NucleosomesBody = lazy(() => import('./findTabBodies').then(m => ({ default: m.NucleosomesHubTab as ComponentType<HubTabProps> })));

/**
 * The Find tabs on a meta-locus contig, as the meta-locus e2e recorded them (hub-find-tabs.spec.ts): Find footprint
 * classes has a meta path (the pooled oriented windows) and runs. Find NFR variants and the nucleosome analysis read the
 * BAMs at the view's coordinates, which a meta contig doesn't have, and failed there without a word in 3.1.1: the NFR
 * job's worker stops on "chromosome 'meta:…' is absent"; with the tab allowed, the nucleosome tab sat on "Computing the
 * regularity tiles" for 10 minutes with no nucleosome job started (probe run, 22 Nov). They say why instead.
 */
export const FIND_META_REFUSALS = {
  nfrs: 'Not on a meta-locus: Find NFR variants reads the BAMs at real genome coordinates, which the pooled sites don\'t have. Open a site (or go back to the real locus) to find NFR families.',
  nucleosomes: 'Not on a meta-locus: the nucleosome analysis decodes molecules at real genome coordinates, which the pooled sites don\'t have. Open a site (or go back to the real locus) to analyse nucleosomes.',
} as const;
export const FIND_META_LOCUS = {
  footprints: 'ok' as const,
  nfrs: { refuse: FIND_META_REFUSALS.nfrs },
  nucleosomes: { refuse: FIND_META_REFUSALS.nucleosomes },
};

let done = false;
export function registerFindHubTabs(): void {
  if (done) return;
  done = true;
  // Session migration (P4b): sessions and snapshots go through hubMigration.migrateFindIfOn where they are restored;
  // this per-panel fallback (other restore paths) drops a 3.1.x shadow panel a 3.2 save wrote, while the flag is on.
  registerPanelMigration(panel => (hubWorkspaceEnabled() && panel[LEGACY_MARK] === true && panel.contentType in FIND_TAB_OF_PANEL ? [] : null));
  // The viewer's own hidden hub tile comes back while the flag is on (the Find tiles are gone: it is their way in).
  const showTile = () => showHiddenHubTile(useBrowserStore.getState());
  setTimeout(showTile, 0);
  onHubWorkspaceFlag(on => { if (on) showTile(); });
  registerFindTab('footprints', { label: 'Footprint classes', icon: icon(Footprint), order: 10, component: FootprintsBody,
    metaLocus: FIND_META_LOCUS.footprints, minUsableWidth: 240,
    description: 'What is bound at a footprint: its classes per dataset, motif matches, saved classes and co-occupancy.' });
  registerFindTab('nucleosomes', { label: 'Nucleosomes', icon: icon(NucleosomeIcon), order: 30, component: NucleosomesBody,
    metaLocus: FIND_META_LOCUS.nucleosomes, minUsableWidth: 280, bodyLayout: 'fill',
    description: 'Single-fibre regularity, shared geometries, patches and spacing; several analyses, each with its own scope.' });
}
