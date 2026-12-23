import { beforeEach, describe, expect, it, vi } from 'vitest';
import { registerInsertionFeatures } from '../features/register';
import { useBrowserStore } from '../stores/browserStore';
import { ensureBuiltinPanelsRegistered } from '../stores/__tests__/helpers';
import { applyJupyterStateToBrowser } from './jupyterStateBridge';
import { mergeLayerColors, paritySnapshot } from './jupyterParityBridge';
import { useWorkspaceStore } from '../features/plots/workspace';
import { executeNotebookAction, metaLocusSpecFromAction } from '../actions/notebookActions';
import { setPreviewsEnabled } from '../utils/previewFeatures';

registerInsertionFeatures();

const DEFAULT_ID = '__default_metaprofile__';
const track = () => useBrowserStore.getState().compositeTracks.find(c => c.id === DEFAULT_ID)!;
const shown = () => track().sources.filter(s => s.visible).map(s => (s.ref as { ruleId: string }).ruleId).sort();
const apply = (settings_update: Record<string, unknown>) => applyJupyterStateToBrowser({ settings_update } as never);

beforeEach(() => {
  localStorage.clear();
  ensureBuiltinPanelsRegistered();
  useBrowserStore.setState({
    datasets: [{ id: 'ds1', label: 'Dataset 1', data_type: 'bam', available_layers: { nuc: true, tf: true, fire: true } }] as never,
    compositeTracks: [], enabledModTypes: { nuc: true, tf: true },
    minFootprints: 5, minFpQuality: 0, showDuplicateReads: false, showQcFailReads: false,
    layerColorOverrides: {}, userLayerColors: {},
  } as never);
  useWorkspaceStore.setState({ view: 'browser' });
});

describe('notebook read filters', () => {
  it('min_footprints -1 is "All reads, including uncalled"; quality and the toggles apply', () => {
    apply({ min_footprints: -1, min_fp_quality: 300, show_duplicate_reads: true, show_qc_fail_reads: true });
    const s = useBrowserStore.getState();
    expect(s.minFootprints).toBe(-1);
    expect(s.minFpQuality).toBe(255);
    expect(s.showDuplicateReads).toBe(true);
    expect(s.showQcFailReads).toBe(true);
    const snap = paritySnapshot();
    expect(snap).toMatchObject({ min_footprints: -1, min_fp_quality: 255, show_duplicate_reads: true, show_qc_fail_reads: true });
  });

  it('leaves settings the update does not name alone', () => {
    apply({ show_qc_fail_reads: true });
    expect(useBrowserStore.getState().minFootprints).toBe(5);
    expect(useBrowserStore.getState().showDuplicateReads).toBe(false);
  });
});

describe('default metaprofile follow mode', () => {
  it('set_metaprofile_layers makes it manual; follow=true makes it follow the layer toggles again', () => {
    useBrowserStore.getState().seedDefaultMetaprofile();
    apply({ enabled_meta_profiles: { tf: false } });
    expect(track().followActiveLayers).toBe(false);
    expect(shown()).toEqual(['nuc']);
    expect(paritySnapshot().metaprofile_follow_active_layers).toBe(false);

    apply({ metaprofile_follow_active_layers: true });
    expect(track().followActiveLayers).toBe(true);
    expect(shown()).toEqual(['nuc', 'tf']);
    expect(paritySnapshot().metaprofile_follow_active_layers).toBe(true);
  });

  it('calls queued between two polls apply one by one, in order (settings_updates)', () => {
    useBrowserStore.getState().seedDefaultMetaprofile();
    // TF source off -> follow on -> nuc layer off: following, TF visible again, nuc hidden by its layer.
    applyJupyterStateToBrowser({ settings_updates: [
      { enabled_meta_profiles: { tf: false } },
      { metaprofile_follow_active_layers: true },
      { enabled_mod_types: { nuc: false } },
    ] } as never);
    expect(track().followActiveLayers).toBe(true);
    expect(shown()).toEqual(['tf']);
    // nuc off -> follow off -> TF off: frozen with TF shown (the layer went off after the freeze).
    applyJupyterStateToBrowser({ settings_updates: [
      { enabled_mod_types: { nuc: true } },
      { enabled_mod_types: { nuc: false } },
      { metaprofile_follow_active_layers: false },
      { enabled_mod_types: { tf: false } },
    ] } as never);
    expect(track().followActiveLayers).toBe(false);
    expect(shown()).toEqual(['tf']);
  });

  it('a merged summary with the follow-first hint freezes before its layer toggles', () => {
    useBrowserStore.getState().seedDefaultMetaprofile();
    apply({ metaprofile_follow_active_layers: false, enabled_mod_types: { nuc: false }, metaprofile_follow_first: true });
    expect(track().followActiveLayers).toBe(false);
    expect(shown()).toEqual(['nuc', 'tf']);
  });

  it('follow=false keeps the current sources', () => {
    useBrowserStore.getState().seedDefaultMetaprofile();
    apply({ metaprofile_follow_active_layers: false });
    expect(track().followActiveLayers).toBe(false);
    expect(shown()).toEqual(['nuc', 'tf']);
  });
});

describe('layer colours from a notebook', () => {
  it('merges the session colours (aliases canonical, null forgets, bad colours skipped)', () => {
    apply({ layer_color_overrides: { msp: '#ABC', nuc: '#112233', tf: 'not-a-colour' } });
    expect(useBrowserStore.getState().layerColorOverrides).toEqual({ fire: '#aabbcc', nuc: '#112233' });
    apply({ layer_color_overrides: { nuc: null } });
    expect(useBrowserStore.getState().layerColorOverrides).toEqual({ fire: '#aabbcc' });
    apply({ replace_layer_color_overrides: true, layer_color_overrides: { tf: '#000000' } });
    expect(useBrowserStore.getState().layerColorOverrides).toEqual({ tf: '#000000' });
    expect(paritySnapshot().layer_color_overrides).toEqual({ tf: '#000000' });
  });

  it('sets the saved defaults separately from the session', () => {
    apply({ user_layer_colors: { nuc: '#123456' } });
    expect(useBrowserStore.getState().userLayerColors).toEqual({ nuc: '#123456' });
    expect(useBrowserStore.getState().layerColorOverrides).toEqual({});
    expect(paritySnapshot().user_layer_colors).toEqual({ nuc: '#123456' });
  });

  it('mergeLayerColors replace starts from none', () => {
    expect(mergeLayerColors({ nuc: '#111111' }, { tf: '#222222' }, true)).toEqual({ tf: '#222222' });
  });
});

describe('Quantify a window, Plots and the workspace', () => {
  it('window_quant merges the window, spec and axis and reports them back', () => {
    apply({ window_quant: { window: { chrom: 'chr2L', from: 100, to: 200 }, spec: { comparison: 'datasets', measures: ['nuc'] }, axis: { mode: 'relative', anchor: 'centre' }, open_in: 'track' } });
    const wq = useBrowserStore.getState().windowQuant;
    expect(wq.window).toMatchObject({ chrom: 'chr2L', from: 100, to: 200 });
    expect(wq.spec.comparison).toBe('datasets');
    expect(wq.spec.measures).toEqual(['nuc']);
    expect(wq.axis).toMatchObject({ mode: 'relative', anchor: 'centre' });
    expect(wq.openIn).toBe('track');
    // A later spec patch keeps the rest.
    apply({ window_quant: { spec: { stat: 'area' } } });
    expect(useBrowserStore.getState().windowQuant.spec.comparison).toBe('datasets');
    expect((paritySnapshot().window_quant as { spec: { stat: string } }).spec.stat).toBe('area');
  });

  it('plot opens Plots with that plot in the builder (normalised); workspace switches back', () => {
    apply({ plot: { type: 'metaprofile', name: 'From Python', groupBy: 'cluster' } });
    expect(useWorkspaceStore.getState().view).toBe('plots');
    const current = (useBrowserStore.getState() as unknown as { plotsWorkspace: { current: { type: string; name: string; groupBy: string } } }).plotsWorkspace.current;
    expect(current).toMatchObject({ type: 'metaprofile', name: 'From Python', groupBy: 'cluster' });
    expect(paritySnapshot().workspace).toBe('plots');
    apply({ workspace: 'browser' });
    expect(useWorkspaceStore.getState().view).toBe('browser');
    apply({ workspace: 'nowhere' });
    expect(useWorkspaceStore.getState().view).toBe('browser');
  });

  it("set_workspace('hub') opens the full-window hub by default (3.2), with no error; the escape hatch says why not", async () => {
    const { setHubWorkspaceEnabled } = await import('../features/plots/hubWorkspaceFlag');
    const setError = vi.fn();
    useBrowserStore.setState({ setError } as never);
    try {
      expect(paritySnapshot().workspace).toBe('browser');
      apply({ workspace: 'hub' });
      expect(useWorkspaceStore.getState().view).toBe('hub');
      expect(paritySnapshot().workspace).toBe('hub');
      expect(setError).not.toHaveBeenCalled();
      apply({ workspace: 'browser' });
      setHubWorkspaceEnabled(false, false);
      apply({ workspace: 'hub' });
      expect(useWorkspaceStore.getState().view).toBe('browser');
      expect(setError).toHaveBeenCalledWith(expect.stringMatching(/turned off.*hub_workspace=0/));
    } finally { setHubWorkspaceEnabled(true, false); useWorkspaceStore.setState({ view: 'browser' }); }
  });

  it('a multi-source PlotSpec from Python keeps its sources (one line per source)', () => {
    apply({ plot: { type: 'metaprofile', sources: ['nuc', 'tf'] } });
    const current = (useBrowserStore.getState() as unknown as { plotsWorkspace: { current: { sources: string[] } } }).plotsWorkspace.current;
    expect(current.sources).toEqual(['nuc', 'tf']);
  });

  it('open_in null closes the Quantify card', () => {
    apply({ window_quant: { open_in: 'track' } });
    expect(useBrowserStore.getState().windowQuant.openIn).toBe('track');
    apply({ window_quant: { open_in: null } });
    expect(useBrowserStore.getState().windowQuant.openIn).toBeNull();
  });

  it('a replayed snapshot restores the BED region sets before its plot', () => {
    apply({ plots_region_sets: [{ id: 'set1', path: '/data/sites.bed', name: 'sites', regions: [['chr1', 10, 20, '+', 'a']] }],
            plot: { type: 'metaprofile', where: 'bed', bed: { setIds: ['set1'] } } });
    const ws = (useBrowserStore.getState() as unknown as { plotsWorkspace: { regionSets: Array<{ id: string }> } }).plotsWorkspace;
    expect(ws.regionSets.map(s => s.id)).toContain('set1');
  });

  it('reversed sets Reverse (Flip to gene direction) and reports it', () => {
    useBrowserStore.setState({ isReversed: false } as never);
    apply({ reversed: true });
    expect(useBrowserStore.getState().isReversed).toBe(true);
    apply({ reversed: true });
    expect(useBrowserStore.getState().isReversed).toBe(true);   // not a toggle
    expect(paritySnapshot().reversed).toBe(true);
    apply({ reversed: false });
    expect(useBrowserStore.getState().isReversed).toBe(false);
  });

  it('hub_tab sets the Feature hub tab (hits is sets; flag off keeps the default unset) and the hub reports itself', async () => {
    const { registerCoreHubTabs } = await import('../features/hub/coreTabs');
    const { setHubWorkspaceEnabled } = await import('../features/plots/hubWorkspaceFlag');
    const { EMPTY_HUB } = await import('../features/hub/hubState');
    registerCoreHubTabs();
    useBrowserStore.setState({ featureHub: EMPTY_HUB, selectedFeatures: [] } as never);
    setHubWorkspaceEnabled(true, false);
    try {
      apply({ hub_tab: 'assoc' });
      expect(useBrowserStore.getState().featureHub.ui.tab).toBe('assoc');
      apply({ hub_tab: 'hits' });
      expect(useBrowserStore.getState().featureHub.ui.tab).toBe('sets');
      const hub = paritySnapshot().hub as { tab: string; active: string; workspace_flag: boolean; tabs: Array<{ id: string; meta_locus: string }> };
      expect(hub.tab).toBe('sets');
      expect(hub.active).toBe('sets');
      expect(hub.workspace_flag).toBe(true);
      // P4: the Find tabs first (Footprint classes, Nucleosomes; NFR families comes with the lab pack).
      expect(hub.tabs.map(t => t.id)).toEqual(['footprints', 'nucleosomes', 'state-rules', 'sets', 'combos', 'assoc', 'differential', 'quantify', 'overlay']);
      // The Nucleosomes analyses (BrowserClient.list_nuc_analyses), each with its geometry set id.
      useBrowserStore.getState().setFeatureHub({ find: { nucleosomes: { active: 'n1', analyses: [{ id: 'n1', label: 'Old', config: {}, legacyPanelId: 'n1' }] } } } as never);
      const nuc = (paritySnapshot().hub as { nuc_analyses: { active: string; analyses: Array<Record<string, unknown>> } }).nuc_analyses;
      expect(nuc.active).toBe('n1');
      expect(nuc.analyses).toEqual([{ id: 'n1', label: 'Old', set_id: 'browser:nuc-geometry:n1', settings: {}, legacy_panel_id: 'n1' }]);
      expect(hub.tabs.find(t => t.id === 'combos')!.meta_locus).toBe('ok');
      expect(hub.tabs.find(t => t.id === 'sets')!.meta_locus).toMatch(/real genome coordinates/);
      apply({ hub_tab: 'not a tab!' });
      expect(useBrowserStore.getState().featureHub.ui.tab).toBe('sets');
      setHubWorkspaceEnabled(false, false);
      apply({ hub_tab: 'sets' });
      expect(useBrowserStore.getState().featureHub.ui.tab).toBeUndefined();
    } finally { setHubWorkspaceEnabled(true, false); }
  });
});

describe('the one selection from Python (select_classes, get_feature_selection, clear_feature_selection)', () => {
  it('feature_selection replaces, adds and removes refs and hub hits; the hub snapshot reports it', async () => {
    const { EMPTY_HUB, registerHubProvider } = await import('../features/hub/hubState');
    const fp = (ds: string) => ({ kind: 'fp-class', source: 'job1', id: 'fam3', dataset_id: ds, chrom: 'chrT', start: 2000, end: 2040 });
    registerHubProvider({ id: 'test-peaks', sets: () => [{
      setId: 'browser:peaks:r1', typeId: 'peaks.peak', type: { typeId: 'peaks.peak', module: 'peaks', label: 'Peak', plural: 'Peaks', provides: ['hit', 'state'], anchor: 'centre', zeroWidth: false, scores: [] },
      frame: { kind: 'linear', chrom: 'chrT' }, datasets: ['ds1'], groups: [], coverage: { territory: 'view' }, status: 'complete',
      provenance: { producer: 'browser', module: 'peaks', inputs: [], units: 'view' },
      source: { kind: 'inline', hits: [{ setId: 'browser:peaks:r1', hitId: 'p1', typeId: 'peaks.peak', frame: { kind: 'linear', chrom: 'chrT' }, chrom: 'chrT', start: 100, end: 200, anchor: 150, scores: {}, stateSpec: { kind: 'open' } }] },
    }] as never });
    useBrowserStore.setState({ featureHub: EMPTY_HUB, selectedFeatures: [], selectedPeaks: new Set([4]), chrom: 'chrT', start: 0, end: 5000 } as never);
    try {
      apply({ feature_selection: { mode: 'replace', refs: [fp('ds1'), fp('ds2')] } });
      expect(useBrowserStore.getState().selectedFeatures.map(r => r.datasetId)).toEqual(['ds1', 'ds2']);
      apply({ feature_selection: { mode: 'add', refs: [{ set_id: 'browser:peaks:r1', hit_id: 'p1' }, { set_id: 'nowhere', hit_id: 'x' }] } });
      const hub = paritySnapshot().hub as { selected_hits: number; selection: Record<string, any> };
      expect(hub.selected_hits).toBe(2);
      expect(hub.selection.classes.map((c: { short: string }) => c.short)).toEqual(['FPfam3', 'p1']);
      expect(hub.selection.classes[0].refs.map((r: { dataset_id: string }) => r.dataset_id)).toEqual(['ds1', 'ds2']);
      expect(hub.selection.hits.map((h: { hit_id: string }) => h.hit_id)).toEqual(['fp-class:job1:fam3', 'p1']);
      expect(hub.selection.refs[2].hub_hit.setId).toBe('browser:peaks:r1');
      expect([hub.selection.peaks, hub.selection.unresolved]).toEqual([1, 1]);
      // A ref read back goes in again as it is; remove takes it out.
      apply({ feature_selection: { mode: 'remove', refs: [hub.selection.refs[2]] } });
      expect(useBrowserStore.getState().selectedFeatures.map(r => r.kind)).toEqual(['fp-class', 'fp-class']);
      // The server's merged summary: ordered ops.
      apply({ feature_selection: { ops: [{ mode: 'replace', refs: [fp('ds1')] }, { mode: 'add', refs: [fp('ds2')] }, { mode: 'remove', refs: [fp('ds1')] }] } });
      expect(useBrowserStore.getState().selectedFeatures.map(r => r.datasetId)).toEqual(['ds2']);
      apply({ feature_selection: { mode: 'replace', refs: [] } });
      expect(useBrowserStore.getState().selectedFeatures).toEqual([]);
      expect(useBrowserStore.getState().selectedPeaks.size).toBe(1);   // peaks are a selection of their own
    } finally { registerHubProvider({ id: 'test-peaks', sets: () => [] }); }
  });
});

describe('notebook actions: meta-locus and Plots', () => {
  it('reads the meta-locus spec from an action, with defaults and checks', () => {
    expect(metaLocusSpecFromAction({ type: 'open_meta_locus' })).toEqual({ error: expect.stringContaining('bed_path') });
    expect(metaLocusSpecFromAction({ type: 'open_meta_locus', bed_path: '/data/tss.bed', anchor: 'middle' })).toEqual({ error: expect.stringContaining('anchor') });
    expect(metaLocusSpecFromAction({ type: 'open_meta_locus', bed_path: '/data/tss.bed', flank_bp: 2000.4, dataset_ids: ['ds1', 3] }))
      .toEqual({ bed_path: '/data/tss.bed', anchor: 'centre', flank_bp: 2000, dataset_ids: ['ds1'] });
  });

  it('meta-locus actions need Preview features (enable_preview turns them on)', async () => {
    setPreviewsEnabled(false);
    expect(await executeNotebookAction({ type: 'meta_locus_more_reads' })).toContain('Preview');
    expect(await executeNotebookAction({ type: 'meta_locus_more_reads', enable_preview: true })).toContain('no meta-locus is open');
  });

  it('queued browser actions reach the notebook actions', async () => {
    const { executeBrowserActions } = await import('../actions/browserActions');
    const [message] = await executeBrowserActions([{ type: 'plots_keep' }]);
    expect(message).toContain('no result yet');
  });

  it('plots_keep without a drawn plot says so; other types are not notebook actions', async () => {
    expect(await executeNotebookAction({ type: 'plots_keep' })).toContain('no result yet');
    expect(await executeNotebookAction({ type: 'zoom_view' })).toBeNull();
  });
});
