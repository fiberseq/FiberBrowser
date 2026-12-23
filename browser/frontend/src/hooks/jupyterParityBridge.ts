/**
 * The notebook link for settings added since 3.0 (API parity, 3.1.1): read filters (Min footprints with its
 * "All reads, including uncalled" choice, footprint quality, the duplicate and QC-fail toggles), the default
 * metaprofile's follow mode, layer colours (the session's and the saved defaults), Quantify a window, Plots and the
 * workspace. `applyParitySettings` applies a notebook's `settings_update`; `paritySnapshot` reports them back
 * (BrowserClient.get_browser_settings). Kept apart from jupyterStateBridge so each setting lives in one place.
 */
import { useBrowserStore, type BrowserState } from '../stores/browserStore';
import type { BrowserSettingsSnapshot, JupyterState } from '../api/jupyter';
import { DEFAULT_MIN_FOOTPRINTS, minFootprintsRelaxedApplies } from '../stores/uiSlice';
import { summarizeMinFootprintsHidden } from '../utils/minFootprintsSummary';
import { applyFollowActiveLayers, followsActiveLayers, isDefaultMetaprofile } from '../utils/defaultMetaprofile';
import { normalizeLayerColorMap, normalizeLayerHex, layerColorKey } from '../utils/layerColors';
import { useWorkspaceStore, openPlots, setWorkspace, type WorkspaceView } from '../features/plots/workspace';
import { openDifferentialInHub } from '../features/hub/hubCompare';
import { useGalleryStore } from '../features/plots/gallery';
import { metaLocusSessionPayload } from '../features/metaLocus/metaLocusStore';
import { normalizePlotsWorkspace } from '../features/plots/plotsState';
import { hubWorkspaceEnabled } from '../features/plots/hubWorkspaceFlag';
import { getHubTabs, normalizeHubTabId, resolveHubTab, storedHubTab } from '../features/hub/tabRegistry';
import { useHubData } from '../features/hub/hubData';
import { hubSelection } from '../features/hub/hubSelectionStore';
import { applyFeatureSelectionUpdate, selectionSnapshot } from '../features/hub/selectionParity';
import { classColumns } from '../features/classSelect/model';
import { isMetaChrom } from '../features/metaLocus/metaChrom';
import { applyGraphCarriersUpdate, graphQuantSnapshot } from '../features/graphPanel/carriers/actions';
import { applyConfigUpdate, configSnapshot, invalidateStateRuns, outcomePatch, replacedPatch, requestOpen, requestStateRulesRun, STATE_RULES_CLASSIC_REFUSAL, STATE_RULES_CONFIG_KEYS, peekStateRulesRunRequest, takeStateRulesRunRequest } from '../features/stateRules/config';
import { openStateRulesTab } from '../features/stateRules/register';
import { isMinimizedBarPosition, useMinimizedBarStore } from '../stores/minimizedBarStore';
import { applyVariantsUpdate, variantsSnapshot } from '../features/variants/variantsParity';

type SettingsUpdate = NonNullable<JupyterState['settings_update']>;
type ParityKeys =
  | 'min_footprints' | 'min_fp_quality' | 'show_duplicate_reads' | 'show_qc_fail_reads' | 'show_diagnostic_layers' | 'minimized_bar_position'
  | 'min_footprints_default' | 'min_footprints_auto_relax' | 'min_footprints_relaxed' | 'reads_hidden_by_min_footprints'
  | 'metaprofile_follow_active_layers' | 'layer_color_overrides' | 'user_layer_colors'
  | 'window_quant' | 'plots_workspace' | 'plots_gallery' | 'workspace' | 'meta_locus' | 'reversed' | 'hub' | 'graph_quant' | 'variants_state';
export type ParitySnapshot = Pick<BrowserSettingsSnapshot, ParityKeys>;

const WORKSPACES: readonly WorkspaceView[] = ['browser', 'plots', 'hub'];

/** Merge a notebook's colour map (null forgets a layer) into the current one; bad colours are skipped. */
export function mergeLayerColors(
  current: Record<string, string> | undefined,
  patch: Record<string, string | null> | null | undefined,
  replace = false,
): Record<string, string> {
  const next: Record<string, string> = replace ? {} : { ...(current ?? {}) };
  for (const [key, value] of Object.entries(patch ?? {})) {
    const k = layerColorKey(key);
    if (!k) continue;
    if (value === null) { delete next[k]; continue; }
    const hex = normalizeLayerHex(value);
    if (hex) next[k] = hex;
  }
  return normalizeLayerColorMap(next);
}

/** The default metaprofile with follow mode on or off (on: its layer sources follow the toggles again at once). */
export function setMetaprofileFollow(state: Pick<BrowserState, 'compositeTracks' | 'enabledModTypes' | 'datasets'>, on: boolean) {
  const idx = state.compositeTracks.findIndex(isDefaultMetaprofile);
  if (idx < 0) return state.compositeTracks;
  const track = state.compositeTracks[idx];
  if (followsActiveLayers(track) === on) return state.compositeTracks;
  const next = [...state.compositeTracks];
  next[idx] = { ...track, followActiveLayers: on };
  return on ? applyFollowActiveLayers(next, state.enabledModTypes, state.datasets) : next;
}

/** Apply the parity part of a notebook's settings update. */
export function applyParitySettings(update: SettingsUpdate): void {
  const store = useBrowserStore.getState();
  if (typeof update.min_footprints === 'number' && Number.isFinite(update.min_footprints)) {
    store.setMinFootprints(Math.max(-1, Math.round(update.min_footprints)));
  }
  if (typeof update.min_fp_quality === 'number' && Number.isFinite(update.min_fp_quality)) {
    store.setMinFpQuality(Math.max(0, Math.min(255, Math.round(update.min_fp_quality))));
  }
  if (typeof update.min_footprints_auto_relax === 'boolean') store.setMinFootprintsAutoRelax(update.min_footprints_auto_relax);
  if (typeof update.show_duplicate_reads === 'boolean') store.setShowDuplicateReads(update.show_duplicate_reads);
  if (typeof update.show_qc_fail_reads === 'boolean') store.setShowQcFailReads(update.show_qc_fail_reads);
  if (typeof update.show_diagnostic_layers === 'boolean') store.setShowDiagnosticLayers(update.show_diagnostic_layers);
  // Where the minimized-panels bar sits (BrowserClient.set_minimized_bar_position); an unknown value is ignored.
  if (isMinimizedBarPosition(update.minimized_bar_position)) useMinimizedBarStore.getState().setPosition(update.minimized_bar_position);
  if (typeof update.metaprofile_follow_active_layers === 'boolean' && !update.metaprofile_follow_first) {
    const s = useBrowserStore.getState();
    const next = setMetaprofileFollow(s, update.metaprofile_follow_active_layers);
    if (next !== s.compositeTracks) useBrowserStore.setState({ compositeTracks: next });
  }
  if (update.layer_color_overrides || update.replace_layer_color_overrides) {
    const s = useBrowserStore.getState();
    const next = mergeLayerColors(s.layerColorOverrides, update.layer_color_overrides, update.replace_layer_color_overrides === true);
    if (JSON.stringify(next) !== JSON.stringify(s.layerColorOverrides ?? {})) {
      s.pushSnapshot?.('Before layer colour change', { kind: 'labeling' });
      useBrowserStore.setState({ layerColorOverrides: next } as Partial<BrowserState>);
      useBrowserStore.getState().pushSnapshot?.('Layer colours from Python', { kind: 'labeling' });
    }
  }
  if (update.user_layer_colors) {
    const s = useBrowserStore.getState();
    // The store's persist hook writes the saved defaults back (analysis preferences, this origin's storage).
    useBrowserStore.setState({ userLayerColors: mergeLayerColors(s.userLayerColors, update.user_layer_colors) } as Partial<BrowserState>);
  }
  if (update.window_quant && typeof update.window_quant === 'object') {
    const wq = update.window_quant as Record<string, unknown>;
    const s = useBrowserStore.getState();
    if ('window' in wq) s.setQuantWindow?.((wq.window ?? null) as never);
    if (wq.spec && typeof wq.spec === 'object') s.updateQuantSpec?.(wq.spec as never);
    if (wq.axis && typeof wq.axis === 'object') s.setQuantAxis?.(wq.axis as never);
    // By presence: an explicit null (open_quantify(None)) closes the card.
    const openIn = 'open_in' in wq ? wq.open_in : wq.openIn;
    if (openIn === 'cluster' || openIn === 'track' || openIn === null) s.setQuantOpen?.(openIn);
  }
  if (Array.isArray(update.plots_region_sets)) {
    // A replayed snapshot's BED region sets, before its plot (a BED plot names its sets by id).
    const s = useBrowserStore.getState() as unknown as { plotsWorkspace?: unknown; setPlotsWorkspace?: (ws: unknown) => void };
    const ws = normalizePlotsWorkspace({ ...(s.plotsWorkspace as object ?? {}), regionSets: update.plots_region_sets });
    s.setPlotsWorkspace?.(ws);
  }
  if (update.plot && typeof update.plot === 'object') {
    // A spec naming only `sources` (several layers in one plot): `source` follows the first, as a chip click sets
    // them; otherwise the default `source` would win over the list (plotModel.plotSources).
    const plot = { ...(update.plot as Record<string, unknown>) };
    if (Array.isArray(plot.sources) && plot.sources.length && plot.source === undefined) plot.source = plot.sources[0];
    // 3.2: Differential features lives in the Feature hub (Compare › Differential): open_plot opens that tab.
    if (plot.type === 'differential') {
      const why = openDifferentialInHub(plot as never);
      if (why) useBrowserStore.getState().setError?.(why);
    } else openPlots(plot as never);
  }
  if (typeof update.workspace === 'string' && WORKSPACES.includes(update.workspace as WorkspaceView)) {
    setWorkspace(update.workspace as WorkspaceView);
    if (update.workspace !== useWorkspaceStore.getState().view) {
      // Only with the escape hatch on (?hub_workspace=0, or the setting turned off): say why the hub did not open; the
      // snapshot reports the view. In 3.2 the hub workspace is on, so set_workspace('hub') opens it.
      useBrowserStore.getState().setError?.('The feature hub workspace is turned off in this browser (?hub_workspace=0 or Settings › Read Display › Feature hub workspace): turn it back on to open the hub.');
    }
  }
  if (typeof update.reversed === 'boolean' && useBrowserStore.getState().isReversed !== update.reversed) {
    useBrowserStore.getState().toggleReversed();
  }
  if (typeof update.hub_tab === 'string') {
    // The Feature hub's tab (BrowserClient.set_hub_tab), stored as the hub stores a click (an unknown id falls back
    // when shown, as a session's does).
    const id = normalizeHubTabId(update.hub_tab);
    if (id) useBrowserStore.getState().setFeatureHub?.(h => ({ ui: { ...h.ui, offset: 0, tab: storedHubTab(id, hubWorkspaceEnabled()) } }));
  }
  if (update.state_rules && typeof update.state_rules === 'object') {
    // The State rules tab (BrowserClient.set_state_rules, HUB_32 P5b); `run` opens the tab and runs it.
    const s = useBrowserStore.getState();
    const u = update.state_rules as Record<string, unknown>;
    const runs = u.run === true || typeof u.run === 'string';
    if (!runs && s.stateRules) {
      // New settings without a run while a request still waits to run: that request would run settings its notebook
      // never asked for. It is dropped and reads back as replaced (audit 63 e2).
      // Named or anonymous (run=True): whatever waits in the queue.
      const waiting = peekStateRulesRunRequest();
      if (waiting !== null && STATE_RULES_CONFIG_KEYS.some(k => k in u)) {
        takeStateRulesRunRequest();
        if (waiting) s.setStateRules(cur => replacedPatch(cur, waiting, 'Replaced: the State rules settings changed before this run started; run again'));
      }
    }
    if (s.stateRules) s.setStateRules(cur => applyConfigUpdate(cur, u));
    if (runs) {
      // A run request (its id from set_state_rules) opens the tab where it can run, or is refused with a reason the
      // notebook reads back (get_state_rules()['run_request']; audit 63 C-21).
      const id = typeof u.run === 'string' ? u.run.slice(0, 200) : '';
      if (s.stateRules) {
        // An unfinished earlier request is replaced, by a named request or an anonymous run=True alike, accepted or
        // refused (audit 63 e4/e5): its notebook reads that back (never waits out its timeout), and a queued one is
        // dropped (it would otherwise run these new settings under its own id). A named one queued but not yet in
        // the slot is replaced too.
        const prev = useBrowserStore.getState().stateRules.runRequest;
        const queued = peekStateRulesRunRequest();
        if (queued !== null) takeStateRulesRunRequest();
        const old = new Set([requestOpen(prev) ? prev!.id : '', queued ?? '']);
        old.delete(id);
        old.delete('');
        s.setStateRules(cur => {
          let next = cur;
          for (const o of old) next = { ...next, ...replacedPatch(next, o) };
          return next;
        });
      }
      if (!hubWorkspaceEnabled()) {
        invalidateStateRuns();     // a run in flight never publishes under the replaced request (it ran older settings)
        // Its outcome too: a second refusal in one polling batch never hides the first (audit 63 e6).
        if (s.stateRules) s.setStateRules(cur => ({ runRequest: { id, status: 'refused', at: Date.now(), message: STATE_RULES_CLASSIC_REFUSAL },
          ...(id ? outcomePatch(cur, { id, status: 'refused', message: STATE_RULES_CLASSIC_REFUSAL }) : {}) }));
      } else {
        if (s.stateRules && id) s.setStateRules({ runRequest: { id, status: 'pending', at: Date.now() } });
        openStateRulesTab();
        requestStateRulesRun(id);
      }
    }
  }
  // The one selection (BrowserClient.select_classes / clear_feature_selection, HUB_32 P2).
  if (update.feature_selection && typeof update.feature_selection === 'object') applyFeatureSelectionUpdate(update.feature_selection);
  // Graph carriers (3.2): select / filter / clear / split / the graph Quantify card's settings.
  if (update.graph_carriers && typeof update.graph_carriers === 'object') applyGraphCarriersUpdate(update.graph_carriers);
  // The Variants panel (3.2.1): its place, focus and policy (set_variants_tab), and the genotype actions
  // (group_by_genotype, split_by_genotype) with the engine's reply the notebook computed.
  if (update.variants && typeof update.variants === 'object') {
    void applyVariantsUpdate(update.variants).then(why => { if (why) useBrowserStore.getState().setError?.(why); });
  }
}

/** The Feature hub as the notebook reads it back (BrowserClient.get_hub_state). */
export function hubSnapshot(state: BrowserState = useBrowserStore.getState()): Record<string, unknown> {
  const flag = hubWorkspaceEnabled();
  const fullWindow = useWorkspaceStore.getState().view === 'hub';
  const tab = state.featureHub?.ui?.tab ?? null;
  const tabs = getHubTabs();
  const data = useHubData.getState() as unknown as { providers?: Array<{ setId: string; typeId: string; type?: { plural?: string }; source?: { kind: string; hits?: unknown[] }; provenance?: { producer?: string } }> };
  return {
    tab,
    active: resolveHubTab(tab, { flag, registered: tabs, docked: !fullWindow }),
    workspace_flag: flag,
    full_window: fullWindow,
    on_meta_locus: isMetaChrom(state.chrom),
    tabs: tabs.map(t => ({ id: t.id, section: t.section, label: t.label, meta_locus: t.metaLocus === 'ok' ? 'ok' : t.metaLocus.refuse })),
    selected_hits: hubSelection(state).length,
    selected_classes: classColumns(state.selectedFeatures ?? []).length,
    selection: selectionSnapshot(state),
    state_rules: state.stateRules ? configSnapshot(state.stateRules) : null,
    sets: (data.providers ?? []).map(s => ({ set_id: s.setId, type_id: s.typeId, label: s.type?.plural ?? s.setId,
      count: s.source?.kind === 'inline' ? (s.source.hits?.length ?? 0) : null, producer: s.provenance?.producer ?? 'browser' })),
    nuc_analyses: nucAnalysesSnapshot(state),
  };
}

/** The hub's Nucleosomes analyses (3.2, BrowserClient.list_nuc_analyses): each with its geometry set id and settings;
 * every analysis looks at the view of the open datasets. */
export function nucAnalysesSnapshot(state: BrowserState): Record<string, unknown> {
  const nuc = state.featureHub?.find?.nucleosomes;
  return {
    active: nuc?.active ?? null,
    view: { chrom: state.chrom, start: Math.round(state.start), end: Math.round(state.end) },
    datasets: (state.datasets ?? []).map(d => d.id),
    analyses: (nuc?.analyses ?? []).map(a => ({ id: a.id, label: a.label, set_id: `browser:nuc-geometry:${a.id}`, settings: a.config,
      ...(a.legacyPanelId ? { legacy_panel_id: a.legacyPanelId } : {}) })),
  };
}

/** A merged summary (no ordered calls) asking for the follow switch before its toggles: apply it first. */
export function applyFollowFirst(update: SettingsUpdate): void {
  if (!update.metaprofile_follow_first || typeof update.metaprofile_follow_active_layers !== 'boolean') return;
  const s = useBrowserStore.getState();
  const next = setMetaprofileFollow(s, update.metaprofile_follow_active_layers);
  if (next !== s.compositeTracks) useBrowserStore.setState({ compositeTracks: next });
}

/** The default metaprofile's follow mode (null: no default metaprofile yet). */
export function metaprofileFollowFlag(state: Pick<BrowserState, 'compositeTracks'>): boolean | null {
  const track = state.compositeTracks.find(isDefaultMetaprofile);
  return track ? followsActiveLayers(track) : null;
}

/** The Gallery's cards without their data (names, kept or working, the plot they belong to). */
export function gallerySummary(): ParitySnapshot['plots_gallery'] {
  const g = useGalleryStore.getState() as unknown as { entries?: Array<{ id: string; name: string; status: string; plotId?: string | null }> };
  return (g.entries ?? []).map(e => ({ id: e.id, name: e.name, status: e.status, plot_id: e.plotId ?? null }));
}

/** What Min footprints hides over the read panels in view (the toolbar badge's numbers; null: not counted yet). */
export function hiddenSnapshot(state: Pick<BrowserState, 'signalCounts'>): ParitySnapshot['reads_hidden_by_min_footprints'] {
  const s = summarizeMinFootprintsHidden(state.signalCounts ?? {});
  return s ? { reads: s.reads, hidden: s.hidden, uncalled_hidden: s.uncalled, few_footprints_hidden: s.fewer, datasets: s.datasets } : null;
}

/** What the notebook reads back for the parity settings (stores other than the browser store read here). */
export function paritySnapshot(state: BrowserState = useBrowserStore.getState()): ParitySnapshot {
  return {
    min_footprints: state.minFootprints,
    min_fp_quality: state.minFpQuality,
    show_duplicate_reads: state.showDuplicateReads,
    show_qc_fail_reads: state.showQcFailReads,
    min_footprints_default: DEFAULT_MIN_FOOTPRINTS,
    min_footprints_auto_relax: state.minFootprintsAutoRelax,
    min_footprints_relaxed: minFootprintsRelaxedApplies(state.minFootprintsRelaxed, state.minFootprints) ? { ...state.minFootprintsRelaxed } : null,
    reads_hidden_by_min_footprints: hiddenSnapshot(state),
    show_diagnostic_layers: state.showDiagnosticLayers,
    minimized_bar_position: useMinimizedBarStore.getState().position,
    metaprofile_follow_active_layers: metaprofileFollowFlag(state),
    layer_color_overrides: { ...(state.layerColorOverrides ?? {}) },
    user_layer_colors: { ...(state.userLayerColors ?? {}) },
    window_quant: state.windowQuant ? { ...(state.windowQuant as unknown as Record<string, unknown>) } : undefined,
    plots_workspace: state.plotsWorkspace ? { ...(state.plotsWorkspace as unknown as Record<string, unknown>) } : undefined,
    plots_gallery: gallerySummary(),
    workspace: useWorkspaceStore.getState().view,
    meta_locus: metaLocusSessionPayload() as unknown as Record<string, unknown> | null,
    reversed: state.isReversed,
    hub: hubSnapshot(state),
    graph_quant: graphQuantSnapshot(),
    variants_state: variantsSnapshot(),
  };
}
