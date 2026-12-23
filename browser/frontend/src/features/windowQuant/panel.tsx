/**
 * Quantify window as an analysis panel (3.1.2): its registration, its rail icon, and the one place that keeps the
 * panel and the saved `windowQuant.openIn` in step.
 *
 * `openIn === 'track'` means "the Quantify window panel is open" (minimized counts as open). Everything that opened
 * or closed the old floating card still works through openIn (the metaprofile's Quantify button, Python
 * open_quantify / set_window_quant(open_in=...), a 3.1.1 session saved with the card open): the sync opens or
 * closes the panel. The panel's own controls (×, rail tile, the strip chip, a session's panel list, undo) open or
 * close the panel: the sync sets openIn. Closing never clears the window, the measures or the axis, so the panel
 * reopens with its last inputs; Select window mode ends with it.
 */
import { lazy } from 'react';
import { registerAnalysisPanel } from '../../plugins/registry';
import { iconDefaults, type IconProps } from '../../components/ui/iconBase';
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { extendTrackMenu, openPanelItem, type TrackMenuContext } from '../../components/tracks/trackRegistry';
import { DEFAULT_METAPROFILE_ID } from '../../types';
import { setWorkspace } from '../plots/workspace';

export const QUANT_PANEL = 'quantify-window';
/** amber-700: Quantify's amber landmark (its card and buttons), apart from Transcription's amber-600 tile. */
export const QUANT_PANEL_COLOR = '#b45309';

/** A bar chart over a window bracket. */
export const QuantifyWindowIcon = ({ size, ...p }: IconProps) => (
  <svg {...iconDefaults(size)} {...p}>
    <path d="M4 4v16M20 4v16" />
    <path d="M8 18v-5M12 18V8M16 18v-8" />
  </svg>
);

const Panel = lazy(() => import('./WindowQuantPanel').then(m => ({ default: m.WindowQuantPanel })));

type Slice = Pick<BrowserState, 'panels' | 'windowQuant'>;
const panelOf = (s: Pick<BrowserState, 'panels'>) => s.panels.find(p => p.contentType === QUANT_PANEL);

/**
 * What to do after a change so the panel and openIn agree: 'open' / 'close' the panel, or set openIn ('track' /
 * null). openIn changed: it leads (the panel follows); otherwise the panel's presence leads.
 */
export function quantPanelSyncAction(prev: Slice, next: Slice): 'open' | 'close' | 'set-track' | 'set-null' | null {
  const was = prev.windowQuant?.openIn ?? null, now = next.windowQuant?.openIn ?? null;
  const hadPanel = !!panelOf(prev), hasPanel = !!panelOf(next);
  if (was !== now) {
    if (now === 'track' && !hasPanel) return 'open';
    if (now !== 'track' && hasPanel && (was === 'track' || hadPanel)) {
      // A session that brought the panel with openIn left out (or the cluster card moving here): the panel leads.
      return hadPanel ? 'close' : 'set-track';
    }
    return null;
  }
  if (hadPanel !== hasPanel) {
    if (hasPanel && now !== 'track') return 'set-track';
    if (!hasPanel && now === 'track') return 'set-null';
  }
  return null;
}

let syncing = false;

function applySync(st: BrowserState, prev: BrowserState): void {
  if (syncing) return;
  const action = quantPanelSyncAction(prev, st);
  if (!action) {
    // Minimized: Select window mode ends (no armed drag on the reads while the panel is out of sight).
    const p = panelOf(st), q = panelOf(prev);
    if (p?.collapsed && !q?.collapsed && st.quantSelecting) st.setQuantSelecting(false);
    return;
  }
  syncing = true;
  try {
    if (action === 'open') st.openAnalysisPanel(QUANT_PANEL);
    else if (action === 'close') { const p = panelOf(st); if (p) st.closeAnalysisPanel(p.id); }
    else if (action === 'set-track') st.setQuantOpen('track');
    else {
      st.setQuantOpen(null);
    }
    if (action === 'close' || action === 'set-null') useBrowserStore.getState().setQuantSelecting(false);
  } finally {
    syncing = false;
  }
}

/** Open the panel on one dataset panel's reads: the selection becomes that panel and its link group, unless it is
 *  exactly that already. Quantify reads the first selected panel's view, so a selection that also holds other panels
 *  (at another locus) would quantify those instead. */
export function openQuantifyFor(panelId: string): void {
  const st = useBrowserStore.getState();
  const panel = st.panels.find(p => p.id === panelId && p.contentType === 'dataset');
  if (panel) {
    const group = new Set(panel.linkGroup ? st.panels.filter(p => p.linkGroup === panel.linkGroup).map(p => p.id) : [panelId]);
    const same = st.selectedDatasets.size === group.size && [...group].every(id => st.selectedDatasets.has(id));
    if (!same) {
      st.clearDatasetSelection();
      useBrowserStore.getState().toggleDatasetSelection(panelId);
    }
  }
  // Opens it, restores it when minimized, or brings it forward from behind a drawer tab.
  useBrowserStore.getState().openAnalysisPanel(QUANT_PANEL);
}

/** Open (or bring forward) the panel and show the browser: the hub's Compare › Quantify links here for the windows,
 *  the x-axis and Select window, which act on the metaprofiles above the reads. */
export function openQuantifyWindowPanel(): void {
  setWorkspace('browser');
  useBrowserStore.getState().openAnalysisPanel(QUANT_PANEL);
}

let done = false;

export function registerQuantifyWindowPanel(): void {
  if (done) return;
  done = true;
  registerAnalysisPanel({
    contentType: QUANT_PANEL,
    label: 'Quantify window',
    shortLabel: 'Quantify',
    headerColor: QUANT_PANEL_COLOR,
    component: Panel,
    icon: QuantifyWindowIcon,
    description: 'Quantify each layer or footprint family in a window of the metaprofile, per dataset or cluster, with intervals; the metaprofile and its relative axis are turned on here',
    // Find, as 3.1's 'analysis' group mapped (Compare stays Contacts only, shown with a contact map).
    group: 'find',
    stripOrder: 5.8,
    // The Quantify card was never offered on public servers (it reads every panel's reads).
    hostOnly: true,
    minUsableWidth: 320,
    sessionKeys: ['windowQuant'],
    apiEndpoints: ['/api/reads/compact', '/api/features/states', '/api/jupyter/settings'],
  });
  // The metaprofile rows' right-click menu: one entry to the panel (the row itself carries no controls).
  // Opened from a panel's row, it quantifies that panel: the panel is selected first (the scope every analysis uses),
  // unless it is already in the selection.
  const item = () => [{
    ...openPanelItem(QUANT_PANEL, 'Quantify window…', 'Quantify this panel\'s reads in a window; the metaprofile\'s x-axis and relative axis'),
    panel: undefined,
    run: (ctx: TrackMenuContext) => openQuantifyFor(ctx.panel.id),
  }];
  extendTrackMenu('composite-', ctx => {
    const id = String(ctx.type).slice('composite-'.length);
    const c = useBrowserStore.getState().compositeTracks.find(x => x.id === id);
    return id === DEFAULT_METAPROFILE_ID || c?.sources.some(src => src.ref.kind === 'metaprofile') ? item() : [];
  });
  extendTrackMenu('meta', item);
  useBrowserStore.subscribe((st, prev) => {
    if (st.panels === prev.panels && st.windowQuant?.openIn === prev.windowQuant?.openIn) return;
    applySync(st, prev);
  });
  // A session already loaded (openIn saved as 'track') before this ran.
  const st = useBrowserStore.getState();
  if (st.windowQuant?.openIn === 'track' && !panelOf(st)) st.openAnalysisPanel(QUANT_PANEL);
}
