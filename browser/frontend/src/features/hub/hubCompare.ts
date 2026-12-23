/**
 * The hub's Compare › Differential state (3.2, HUB_32 P5): the PlotSpec its DifferentialPlot draws (Differential left
 * the Plots builder; the code stays in features/plots/DifferentialPlot.tsx and the hub hosts it). A store extension of
 * its own, saved with the session as `frontend.hubCompare = { version: 1, diff }`; a session without it loads with
 * none (the tab then starts from the defaults: features = the selection, else every hub set in view).
 *
 * `openDifferentialInHub` is the one way in: the tab's own edits, a kept Gallery card's "Open in Hub", a 3.1.x
 * session's Plots differential and BrowserClient.open_plot(type="differential").
 */
import { registerStoreExtension } from '../../stores/storeExtensions';
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { newPlot, normalizePlot, type PlotSpec } from '../plots/plotModel';
import { hubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { setWorkspace } from '../plots/workspace';
import { useGallerySeed } from '../plots/galleryActions';
import type { DiffEntry } from '../plots/differentialData';
import { storedHubTab } from './tabRegistry';
import { hubSelection } from './hubSelectionStore';

export const HUB_DIFF_TAB = 'differential';
export const HUB_QUANT_TAB = 'quantify';

export interface HubCompareState { version: 1; diff: PlotSpec | null }

export const emptyHubCompare = (): HubCompareState => ({ version: 1, diff: null });

export function normalizeHubCompare(raw: unknown): HubCompareState {
  const r = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  const d = r.diff && typeof r.diff === 'object' ? r.diff as Record<string, unknown> : null;
  return { version: 1, diff: d ? asDifferential(d) : null };
}

/** A spec as the hub's Differential: type differential, the current view (it follows the browser), never pinned. */
export function asDifferential(raw: Partial<PlotSpec> | Record<string, unknown>): PlotSpec {
  const p = normalizePlot({ ...raw, type: 'differential' });
  return { ...p, type: 'differential', where: 'view', compare: 'off', pinned: null, groupBy: p.groupBy === 'none' ? 'dataset' : p.groupBy };
}

/** The tab's default: features = the selection when it has classes with per-read states, else every hub set in view. */
export function defaultHubDiff(s: BrowserState = useBrowserStore.getState()): PlotSpec {
  const selected = hubSelection(s).some(h => h.hasStates);
  return asDifferential(newPlot({ type: 'differential', name: 'Differential features', groupBy: 'dataset',
    diff: { ...newPlot({ type: 'differential' }).diff, features: selected ? 'hub-selection' : 'all' } }));
}

declare module '../../stores/browserStore' {
  interface BrowserState {
    hubCompare: HubCompareState;
    setHubDiff: (patch: Partial<PlotSpec> | null) => void;
  }
}

let registered = false;
export function registerHubCompareState(): void {
  if (registered) return;
  registered = true;
  registerStoreExtension({
    id: 'hubCompare',
    keys: ['hubCompare'],
    refreshFree: true,
    create: set => ({
      hubCompare: emptyHubCompare(),
      setHubDiff: (patch: Partial<PlotSpec> | null) => set(s => ({ hubCompare: { ...s.hubCompare,
        diff: patch === null ? null : asDifferential({ ...(s.hubCompare.diff ?? defaultHubDiff(s)), ...patch }) } })),
    }),
    serialize: (s: BrowserState) => ({ hubCompare: s.hubCompare }),
    restoreSnapshot: saved => ('hubCompare' in saved ? { hubCompare: normalizeHubCompare(saved.hubCompare) } : {}),
    importSession: frontend => ({ hubCompare: normalizeHubCompare(frontend?.hubCompare) }),
  });
}

export const HUB_DIFF_FLAG_OFF = 'Differential features is in the Feature hub (Compare › Differential) since 3.2. The Feature hub '
  + 'workspace is turned off: turn it back on in Settings › Read Display › Feature hub workspace to open it.';

/**
 * Open the hub's Differential with this spec (a kept card's plot, a notebook's open_plot) and, given, its stored
 * result (drawn until something changes). The spec is stored either way; with the hub workspace off the tab can't
 * show, and the reason is returned (null: opened).
 */
export function openDifferentialInHub(plot?: Partial<PlotSpec> | null, seed?: DiffEntry | null): string | null {
  const s = useBrowserStore.getState();
  if (plot) s.setHubDiff(plot);
  const spec = useBrowserStore.getState().hubCompare.diff;
  if (seed && spec) useGallerySeed.setState({ diffSeed: seed, seedFor: spec.id });
  const flag = hubWorkspaceEnabled();
  useBrowserStore.getState().setFeatureHub(h => ({ ui: { ...h.ui, offset: 0, tab: storedHubTab(HUB_DIFF_TAB, flag) } }));
  if (!flag) return HUB_DIFF_FLAG_OFF;
  setWorkspace('hub');
  return null;
}

/** Open the hub's Quantify tab (the class selection's "Quantify", the tray's shortcut). */
export function openQuantifyInHub(): string | null {
  const flag = hubWorkspaceEnabled();
  useBrowserStore.getState().setFeatureHub(h => ({ ui: { ...h.ui, offset: 0, tab: storedHubTab(HUB_QUANT_TAB, flag) } }));
  if (!flag) return 'The hub\'s Quantify tab needs the full-window hub. The Feature hub workspace is turned off: turn it back on in Settings › Read Display › Feature hub workspace.';
  setWorkspace('hub');
  return null;
}
