import { datasetPanelView } from '../../utils/panelScope';
/**
 * The Variants panel (3.2.1): one panel, four tabs that follow the questions.
 * - Find (what varies here): one pooled table over every open BAM and lifted dataset in view (FindTab.tsx): kind chips,
 *   the SNP scan with Filters ▸, the shared evidence policy under Evidence ▸, Δ and q between datasets.
 * - Inspect (one variant): Reads (the insertion lens, lime), Graph (stone), Sequence (Identify), Evidence.
 * - Genotype (split reads): the selected SNPs' and SVs' genotype groups (3.2.0's Combinations and SV combo).
 * - Compare (carriers vs non-carriers, V6): the graph Quantify card docked, and native SVs / lift differences (CompareTab.tsx).
 * `?variants_classic=1` lays it out as 3.2.0 did: SNPs / Combinations / SVs, the lens a panel of its own.
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { forgetPanelMemory, restorePanelFields } from '../panelMemory';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import type { AlleleGrouping, Snp, SnpScan } from './api';
import { getDatasetDisplayLabel } from '../../utils/datasetLabels';
import { AnalysisButton, AnalysisPanelShell, AnalysisSelect } from '../../components/controls/shared';
import { useElementWidth } from '../../hooks/useElementWidth';
import { usePreviewsEnabled } from '../../utils/previewFeatures';
import { InsertionLensPanel, type LensTab } from '../insertion/InsertionLensPanel';
import { VARIANTS_LENS_HOST, isSeek, noteLensRestored } from '../insertion/insertionLensTarget';
import { useVariantsClassic } from './variantsClassicFlag';
import { useEvidenceSubject } from './inspectEvidence';
import { VariantCard } from './inspect/VariantCard';
import { InspectGraphView } from './inspect/InspectGraphView';
import { InspectEvidenceView } from './inspect/InspectEvidenceView';
import { SnpFocus } from './inspect/SnpFocus';
import { CompareTab } from './compare/CompareTab';
import { AlleleSequence, SequenceInputLine } from './inspect/AlleleSequence';
import { focusIdentity, useAlleleIdentify } from './inspect/alleleIdentify';
import { useInspectData } from './inspect/useInspectData';
import { describeFocus, lensIsFocus } from './inspect/inspectModel';
import { sameChrom } from '../../utils/chromAliases';
import { openInsertionLens } from '../insertion/insertionLensTarget';
import { targetForCluster } from '../insertion/insertionLensModel';
import { svClusterOfFeature } from './svFeatures';
import { DockedGraphInspector } from '../differences/DifferenceInspector';
import { HowItWorks } from '../../components/ui/HowItWorks';
import { APP_COMMAND_INFO, hasAppCommand, runAppCommand, type AppCommandName } from '../../utils/appCommands';
import { selectionTitle } from './variantSplit';
import { readPopulationNow, runGenotypeAction, useGenotypeStore } from './genotypeActions';
import { fetchGrouping } from './alleleActions';
import { GenotypeTab } from './GenotypeTab';
import { genotypeOptions } from './genotypeModel';
import { GenotypeSplitHost } from './GenotypeSplitHost';
import { panelForDataset } from './useSnpScan';
import { svScanTarget } from './scanTarget';
import { CombosTab } from './CombosTab';
import { SnpTab } from './SnpTab';
import { SvTab } from './SvTab';
import { FindTab } from './FindTab';
import { poolDatasets } from './findModel';
import { chooseDataset, scanIsCurrent, useSnpScan, variantDatasets } from './useSnpScan';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { FiberhmmLayerControls } from '../fiberhmmLayers/FiberhmmLayerControls';
import {
  normalizeVariantsState, scanFor, showVariantsPlace, snpLabel, updateVariantsState, useEffectiveEvidencePolicy, useVariantsPanelState, useVariantsStore,
  type ClassicVariantsTab, type FindKind, type InspectView, type NormalizedVariantsState, type VariantsTab,
} from './variantsState';

/** The classic (3.2.0) layout's tabs. */
const CLASSIC_TABS: { key: ClassicVariantsTab; label: string }[] = [
  { key: 'snps', label: 'SNPs' },
  { key: 'combos', label: 'Combinations' },
  { key: 'svs', label: 'SVs' },
];

const TABS: { key: VariantsTab; label: string; title: string }[] = [
  { key: 'find', label: 'Find', title: 'What varies here: SNPs, SVs and insertions in view' },
  { key: 'inspect', label: 'Inspect', title: 'One variant: its reads (the insertion lens), graph, sequence and evidence' },
  { key: 'genotype', label: 'Genotype', title: 'The reads split by genotype at the selected variants: genotype groups' },
  { key: 'compare', label: 'Compare', title: 'Carriers vs non-carriers' },
];

const INSPECT_VIEWS: { key: InspectView; label: string; title: string; colour?: string }[] = [
  { key: 'reads', label: 'Reads', title: 'Its carrier reads in insertion coordinates (the insertion lens)', colour: '#4d7c0f' },
  { key: 'graph', label: 'Graph', title: 'The paths through its graph bubble', colour: '#57534e' },
  { key: 'reads+graph', label: 'Reads + Graph', title: 'Its carrier reads (the lens) and the paths through its graph bubble together' },
  { key: 'sequence', label: 'Sequence', title: 'What the inserted sequence is (Identify)' },
  { key: 'evidence', label: 'Evidence', title: 'Its evidence read by read' },
];

/**
 * Docked narrower than this, Inspect › Reads and Sequence offer the full view instead (as the hub's tabs do): the
 * lens draws reads across the flanks and the insert. A parameter (design §6 names ~560 px for lens + graph together).
 */
export const INSPECT_MIN_USABLE_WIDTH = 320;

/** Which lens tab a Variants place shows (null: the lens is not on show). Find › Insertions is Find's pooled table (V3). */
function lensTabOf(state: Pick<NormalizedVariantsState, 'tab' | 'inspect'>): LensTab | null {
  if (state.tab === 'inspect' && (state.inspect.view === 'reads' || state.inspect.view === 'reads+graph')) return 'lens';
  if (state.tab === 'inspect' && state.inspect.view === 'sequence') return 'identify';
  return null;
}

/** The Variants place a lens tab is (the lens's own links: Identify ›, Insertions in view, Open). */
function placeOfLensTab(tab: LensTab): { tab: VariantsTab; findKind?: FindKind; view?: InspectView } {
  if (tab === 'insertions') return { tab: 'find', findKind: 'insertions' };
  return { tab: 'inspect', view: tab === 'identify' ? 'sequence' : 'reads' };
}

/** A row of segmented buttons (Find's kinds, Inspect's views). */
function Segmented<K extends string>({ value, options, onChange, testId, attr }: {
  value: K; options: { key: K; label: string; title?: string; colour?: string }[]; onChange: (key: K) => void; testId: string; attr: string;
}) {
  return (
    <div className="inline-flex flex-wrap items-center overflow-hidden rounded-md border border-slate-200 dark:border-slate-700" role="group" data-testid={testId}>
      {options.map(o => {
        const on = o.key === value;
        return (
          <button key={o.key} type="button" title={o.title} aria-pressed={on} {...{ [attr]: o.key }} data-testid={`${testId}-${o.key}`}
            onClick={() => onChange(o.key)}
            className={`flex items-center gap-1 border-r border-slate-200 px-2 py-0.5 text-[11px] font-medium last:border-r-0 dark:border-slate-700 ${
              on ? 'bg-slate-800 text-white dark:bg-slate-100 dark:text-slate-900' : 'bg-white text-ink-secondary hover:bg-slate-50 dark:bg-transparent dark:hover:bg-white/5'}`}>
            {o.colour && <span className="inline-block h-2 w-2 rounded-sm" style={{ background: o.colour }} aria-hidden="true" />}
            {o.label}
          </button>
        );
      })}
    </div>
  );
}

/** A command this page can run (registered, and available here: no Library on a public server). */
function commandOffered(name: AppCommandName): boolean {
  return hasAppCommand(name) && (APP_COMMAND_INFO[name]?.available?.() ?? true);
}

/** What the panel's calls and patterns are and are not (folded: one line until opened). */
const VARIANTS_LIMITATIONS = [
  'Allele combinations are local read-supported patterns: reads that span the selected sites, grouped by the alleles they carry. They are not a phasing of the genome, and reads that miss a site fall in "Not informative" (or carry "?" with partial on).',
  'The H1/H2 labels of a two-pattern diploid result are local too: they name the two patterns in this view, not haplotypes shared with any other locus.',
  'SNP calls come from the reads in view (no population prior): low depth, strand bias and, on DAF-seq data, deamination-like changes are flagged, not removed.',
  'Splits of more than 8 groups ask first, and at most 16 open.',
];

function VariantsLimitationsNote() {
  return (
    <div className="w-full" data-testid="variants-limitations">
      <HowItWorks summary="Known limitations" testId="variants-limitations-details">
        <ul className="list-disc space-y-0.5 pl-4">
          {VARIANTS_LIMITATIONS.map(text => <li key={text}>{text}</li>)}
        </ul>
      </HowItWorks>
    </div>
  );
}

export function VariantsPanel({ isFullView }: { isFullView?: boolean }) {
  const classic = useVariantsClassic();
  const raw = useVariantsPanelState();
  const state = useMemo(() => normalizeVariantsState(raw), [raw]);
  // Opened again: its last tab, scan and selection (audit VAR-7), and (3.2.1) the insertion Inspect › Reads showed,
  // while the dataset it scanned is open. Clear forgets.
  useEffect(() => {
    if (raw) return;
    if (restorePanelFields('variants')) {
      const lens = useBrowserStore.getState().panels.find(p => p.contentType === VARIANTS_LENS_HOST)?.insertionLens;
      if (lens && !isSeek(lens)) noteLensRestored();
    }
    // Once, when the panel opens.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const hostsLens = useBrowserStore(s => {
    const p = s.panels.find(x => x.contentType === VARIANTS_LENS_HOST);
    return Boolean(p?.insertionLens || p?.insertionIdentify);
  });
  const clearAnalysis = () => {
    forgetPanelMemory('variants');
    reset();
    useEvidenceSubject.getState().set(null);
    useGenotypeStore.setState({ table: null });
    useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.contentType === 'variants'
      ? { ...p, variants: undefined, ...(classic ? {} : { insertionLens: undefined, insertionIdentify: undefined }) } : p)) }));
  };
  const tab: VariantsTab = state.tab;
  const classicTab: ClassicVariantsTab = state.classicTab;

  const { panels, datasets } = useBrowserStore(useShallow(s => ({ panels: s.panels, datasets: s.datasets })));
  const choices = useMemo(() => variantDatasets(panels, datasets), [panels, datasets]);
  const datasetId = chooseDataset(state.datasetId, choices);
  // The SNP scan runs (Auto) where its calls are shown: SNPs and Combinations (classic), Find › SNPs and Genotype.
  const scanActive = classic ? classicTab === 'snps' || classicTab === 'combos'
    : (tab === 'find' && (state.findKind === 'snps' || state.findKind === 'all' || state.findKind === 'indels')) || tab === 'genotype';
  const { target, status, scanNow, cancel, reset, duplicates, scanKey } = useSnpScan({
    datasetId, params: state.params, autoScan: state.autoScan, active: scanActive,
  });
  const store = useVariantsStore(useShallow(s => ({ scans: s.scans, latest: s.latest, panelMeta: s.panelMeta })));
  const scan = useMemo(() => {
    // (The selected panel's own scan when it shows some of the reads: a split panel's or group-filtered panel's; Round 38 M8.)
    const hasScopedPanel = Boolean(target && (target.readIds !== undefined || target.filterGroups?.length || target.excludeReadIds?.length));
    const s = status.kind === 'done' ? status.scan : scanFor(datasetId, store, raw, hasScopedPanel ? target?.panelKey : undefined);
    return s && s.dataset_id === datasetId ? s : null;
  }, [status, datasetId, store, raw, target]);

  // Is the scan of the view on screen? (Its region is the view's, as useSnpScan asks for it.)
  const view = useBrowserStore(useShallow(s => { const v = datasetPanelView(s, datasetId); return { chrom: v.chrom, start: v.start, end: v.end, genome: v.genome }; }));
  // (On every tab: the SVs tab said "Last SNP scan:" of a scan of this very view, round 3: R14d.)
  const scanIsView = Boolean(scan && (!scan.clientKey || scan.clientKey === scanKey) && scan.region.chrom === view.chrom
    && Math.abs(scan.region.start - Math.floor(view.start)) <= 1 && Math.abs(scan.region.end - Math.ceil(view.end)) <= 1);

  // (With the scan's calls: which allele of each SNP is the reference, for the split panels' SNP channel.)
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const say = (text: string) => {
    setNotice(text);
    window.setTimeout(() => setNotice(n => (n === text ? null : n)), 6000);
  };

  const shownScan = scan;
  // Combinations group only a scan read under the population shown now (Max gap, Hide read, subsets, filters, the
  // Spanning view): with Auto off, a stale scan and its groups are not actionable until it is scanned again (#14).
  const scanCurrent = useBrowserStore(b => (scan ? scanIsCurrent(scan, b, scan.dataset_id) : false));
  useReadActionsStore(s => s.excludedReadIds);
  const combosScan = scanCurrent ? scan : null;
  /** Selected SNPs: one splits ref / alt, several by their combination (the one genotype action, V5). `own`: the SNPs'
   * own scan (Inspect on a pooled SNP of another dataset reads its dataset's scan, Codex r1 MED), else the shown one. */
  const groupSelected = async (ids: string[], then: 'split' | 'group', own?: SnpScan | null) => {
    const scan = own ?? shownScan;
    if (!scan || !ids.length) return;
    // Only a scan read under the population shown now (and with Spanning, of this view): else scan again first
    // (Codex 321 r2 #8; Find's SNP menu and the SNP tab both come here).
    if (!scanIsCurrent(scan, useBrowserStore.getState(), scan.dataset_id)) {
      say('Scan again first: the read settings or the view changed since this scan.');
      return;
    }
    const describe = (id: string) => {
      const s = scan.snps.find(x => x.id === id);
      return s ? snpLabel(s, scan.region.chrom) : id;
    };
    setBusy(true);
    try {
      const t = scan.target ?? { datasetId: scan.dataset_id, chrom: scan.region.chrom, start: scan.region.start, end: scan.region.end };
      // The classic layout reads the groups as 3.2.0 did (/api/variants/alleles); both apply them through the one action.
      const population = readPopulationNow([scan.dataset_id], scan.target?.genome ?? null);   // (as asked: #15)
      const grouping = classic ? await fetchGrouping(scan, state.params, duplicates, {
        source: 'selected', snps: ids, partial: state.combo.partial, minFraction: state.combo.minFraction,
        autoPhase: state.combo.autoPhase, asCombination: ids.length > 1,
      }) : undefined;
      const out = await runGenotypeAction({ ...(grouping ? { grouping } : {}), population,
        action: then, origin: 'snps', snpIds: ids, datasets: [scan.dataset_id], title: selectionTitle(ids, describe), snps: scan.snps,
        view: { chrom: t.chrom, start: t.start, end: t.end, ...(t.readIds ? { readIds: { [scan.dataset_id]: t.readIds } } : {}),
          ...(t.genome ? { genome: t.genome } : {}) },
        options: { source: 'selected', requireAll: !state.combo.partial, minFraction: state.combo.minFraction, labelH1H2: state.combo.autoPhase },
        params: state.params, panelFor: ds => panelForDataset(useBrowserStore.getState().panels, ds)?.id,
      });
      if (out.message) say(out.ok ? out.message : `Could not group the reads: ${out.message}`);
    } finally {
      setBusy(false);
    }
  };
  /** Combinations' (classic) grouping, through the one genotype action. */
  const actOnGrouping = (grouping: AlleleGrouping, title: string, then: 'split' | 'group') => {
    void runGenotypeAction({ action: then, origin: 'combos', grouping, title, snps: scan?.snps,
      panelFor: ds => panelForDataset(useBrowserStore.getState().panels, ds)?.id })
      .then(out => { if (out.message) say(out.message); });
  };

  // Find (3.2.1) pools the datasets: the header names them instead of the one-dataset picker (kept on the other tabs).
  // (On the selected panel's reference, as Find pools them.)
  const poolGenome = useBrowserStore(s => (datasetId ? svScanTarget(s, datasetId).genome ?? null : null));
  const pool = useMemo(() => poolDatasets(panels, datasets, d => getDatasetDisplayLabel(d as never), poolGenome), [panels, datasets, poolGenome]);
  // Find and Genotype (selected variants, haplotypes) pool the open datasets; Genotype's informative SNPs and HP tags
  // read the one dataset the picker names.
  const genotypeSource = genotypeOptions(raw).source;
  const pooledHeader = !classic && (tab === 'find' || (tab === 'genotype' && genotypeSource !== 'informative' && genotypeSource !== 'hp'));
  const header = (
    <div className="flex flex-wrap items-center gap-2 px-3 pt-2 text-[12px]">
      <VariantsLimitationsNote />
      {pooledHeader && pool.length > 0 ? (
        // Find pools every open dataset (3.2.1 V3): the scope line names them, in place of the dataset picker.
        <span className="w-full break-words text-ink-muted" data-testid="variants-scope" data-pooled={pool.length}
          title="Find lists the variants of every open BAM and lifted dataset in this view (the selected panel's region)">
          Pooled: <span className="font-medium text-ink">{pool.map(d => d.label).join(', ')}</span>
          {' '}· this view {view.chrom}:{Math.max(1, Math.floor(view.start) + 1).toLocaleString()}–{Math.ceil(view.end).toLocaleString()}
        </span>
      ) : choices.length > 1 ? (
        <AnalysisSelect label="Dataset" value={datasetId} onChange={v => updateVariantsState({ datasetId: String(v) })}
          options={choices.map(d => ({ value: d.id, label: getDatasetDisplayLabel(d) }))} />
      ) : choices.length === 1 ? (
        <span className="text-ink-muted">{getDatasetDisplayLabel(choices[0])}</span>
      ) : (
        // The one empty-state wording (round 3, R12), with the ways to do it.
        <span className="flex w-full flex-wrap items-center gap-1.5" data-testid="variants-empty">
          <span className="text-ink-muted">Open a BAM or choose one in the Library</span>
          {commandOffered('open-file') && (
            <AnalysisButton onClick={() => runAppCommand('open-file')} data-testid="variants-empty-open">Open…</AnalysisButton>
          )}
          {commandOffered('library') && (
            <AnalysisButton variant="soft" onClick={() => runAppCommand('library')} data-testid="variants-empty-library">Library</AnalysisButton>
          )}
        </span>
      )}
      {choices.length > 0 && !(pooledHeader && pool.length > 0) && (
        <span className="text-ink-muted" data-testid="variants-scope"
          title="Uses this dataset's selected panel: its region, reference and read group. With no selection, uses its active panel.">
          · selected panel region
        </span>
      )}
      {scan && (
        // The SNP scan's region and time, named for what it is: of this region (current), or the last one, of another
        // view (round 2, N16; round 3, R14d: "Last SNP scan" read as stale while it was current).
        <span className="text-ink-muted tabular-nums" data-testid="variants-region" data-stale={scanIsView ? undefined : 'true'}
          title={scanIsView ? 'The region the SNPs were found in (this view)' : 'The SNPs and combinations are from this earlier scan of another view; the SNPs tab scans this view'}>
          · {scanIsView ? 'SNP scan for this region: ' : 'Last SNP scan (another view): '}{scan.region.chrom}:{(scan.region.start + 1).toLocaleString()}–{scan.region.end.toLocaleString()}
          {scan.cached ? ' (cached)' : scan.elapsed_ms ? ` (${(scan.elapsed_ms / 1000).toFixed(1)} s)` : ''}
        </span>
      )}
      {datasetId && <FiberhmmLayerControls datasetId={datasetId} />}
      {raw && (scan || state.selected.length > 0 || (!classic && hostsLens)) && (
        <button type="button" className="ml-auto text-[11px] text-ink-secondary underline decoration-dotted" onClick={clearAnalysis}
          data-testid="variants-clear" title={classic ? 'Clear the scan, the selection and the combinations (closing the panel keeps them for its next open)'
            : 'Clear the scan, the selection, the genotype groups and the inspected insertion (closing the panel keeps them for its next open)'}>
          Clear
        </button>
      )}
    </div>
  );

  // The one genotype action's split dialog (also an app-wide host, for the actions run with Variants closed).
  const splitDialog = <GenotypeSplitHost inPanel />;
  const combos = (
    <CombosTab state={state} scan={combosScan} duplicates={duplicates} params={state.params} busy={busy} notice={notice}
      onSplit={(grouping, title) => actOnGrouping(grouping, title, 'split')}
      onGroup={(grouping, title) => actOnGrouping(grouping, title, 'group')} />
  );

  if (classic) {
    // The 3.2.0 layout, exactly (`?variants_classic=1`).
    return (
      <AnalysisPanelShell
        tabs={CLASSIC_TABS}
        activeTab={classicTab}
        onTabChange={t => showVariantsPlace({ tab: t })}
        theme="rose"
        className="flex flex-col h-full"
        tabBarClassName="px-2"
        bodyMode="fill"
        isFullView={isFullView}
        header={header}
      >
        <div data-testid="variants-panel" data-tab={classicTab} data-layout="classic">
          {classicTab === 'snps' && (
            <SnpTab state={state} scan={scan} status={status} onScan={scanNow} onCancel={cancel} busy={busy} notice={notice}
              onSplit={ids => void groupSelected(ids, 'split')} onGroup={ids => void groupSelected(ids, 'group')} />
          )}
          {classicTab === 'combos' && combos}
          {classicTab === 'svs' && <SvTab datasetId={datasetId} params={state.params} duplicates={duplicates} />}
        </div>
        {splitDialog}
      </AnalysisPanelShell>
    );
  }

  return (
    <VariantsTabs state={state} isFullView={isFullView} header={header} datasetId={datasetId} duplicates={duplicates} scan={scan}
      onGroupSnps={(ids, own) => void groupSelected(ids, 'group', own)}
      find={(
        <FindTab state={state} datasetId={datasetId} scan={scan} status={status} onScan={scanNow} onCancel={cancel} duplicates={duplicates}
          busy={busy} notice={notice} onSnp={(ids, then) => void groupSelected(ids, then)} />
      )}
      genotype={(
        <div data-testid="variants-genotype">
          <GenotypeTab state={state} raw={raw} scan={scan} datasetId={datasetId} />
        </div>
      )}
      combos={null}
      splitDialog={splitDialog}
    />
  );
}

/** The 3.2.1 layout: Find · Inspect · Genotype · Compare. */
function VariantsTabs({ state, isFullView, header, datasetId, duplicates, scan, onGroupSnps, find, genotype, combos, splitDialog }: {
  state: NormalizedVariantsState; isFullView?: boolean; header: React.ReactNode; datasetId: string; duplicates: boolean;
  scan: import('./api').SnpScan | null; onGroupSnps: (ids: string[], scan: import('./api').SnpScan) => void;
  find: React.ReactNode; genotype: React.ReactNode; combos: React.ReactNode; splitDialog: React.ReactNode;
}) {
  const tab = state.tab;
  const previews = usePreviewsEnabled();
  const [bodyRef, bodyWidth] = useElementWidth(0, 1000);
  const panelId = useBrowserStore(s => s.panels.find(p => p.contentType === VARIANTS_LENS_HOST)?.id ?? null);
  const hasLens = useBrowserStore(s => Boolean(s.panels.find(p => p.contentType === VARIANTS_LENS_HOST)?.insertionLens));
  const lensTab = lensTabOf(state);
  const focus = state.focus;
  const focusKind = focus?.kind as string | undefined;
  const snpFocus = focusKind === 'var-snp';
  const focusInfo = focus ? describeFocus(focus) : null;
  const view = state.inspect.view;
  // A graph allele chosen as Identify's input (Graph › Identify this allele): Sequence identifies it instead of the lens consensus.
  // Bound to the focus it was chosen for (Codex audit 63 D-16): another focus never shows it.
  const focusKey = focusIdentity(focus);
  const alleleInput = useAlleleIdentify(s => (s.input && (s.input.focusKey == null || s.input.focusKey === focusKey) ? s.input : null));
  const alleleShown = tab === 'inspect' && view === 'sequence' && Boolean(alleleInput);
  // Docked too narrow for the lens: offer the full view (its body stays mounted, hidden).
  const tooNarrow = !isFullView && lensTab !== null && lensTab !== 'insertions' && bodyWidth > 0 && bodyWidth < INSPECT_MIN_USABLE_WIDTH;
  // The lens shows only the focus's own insertion (Codex audit 63 D-16): one kept from an earlier focus is hidden.
  const lensState = useBrowserStore(s => (s.panels.find(p => p.contentType === VARIANTS_LENS_HOST)?.insertionLens ?? null) as
    { datasetId: string; chrom: string; ref?: number | null; len?: number | null; seek?: boolean } | null);
  // The lens stays mounted while it holds an insertion (its reads load once), shown where its tab is.
  const lensMounted = lensTab !== null || hasLens;
  const onLensTab = useCallback((t: LensTab) => showVariantsPlace(placeOfLensTab(t)), []);
  // The focus's pooled row and carriers (the card), while Inspect is shown.
  // (The effective policy: the shared tiers + the read track's duplicate / QC-fail toggles, as Find asks.)
  const requestPolicy = useEffectiveEvidencePolicy(state.policy);
  const data = useInspectData(focus, requestPolicy, tab === 'inspect' && !snpFocus, previews);
  const lensOfFocus = !lensState || lensIsFocus(lensState, focus, data.row, sameChrom);
  const lensShown = lensTab !== null && !tooNarrow && !alleleShown && !(tab === 'inspect' && snpFocus && view === 'reads') && lensOfFocus;
  const focusInsertion = focus && !snpFocus && focus.datasetId && focus.chrom ? svClusterOfFeature(focus) : null;
  const graphInspected = useBrowserStore(s => Boolean((s as { graphInspect?: boolean }).graphInspect && (s as { graphSelection?: unknown }).graphSelection));
  // Graph and Reads + Graph are Preview views; Reads + Graph when the focus is an insertion (the lens) the graph can show.
  const graphApplies = previews && Boolean(focus) && !snpFocus;
  const bothApply = graphApplies && focusInfo?.kind === 'ins' && (focusInfo.source === 'sv' || Boolean(data.row?.seen_as.includes('sv')))
    && (focusInfo.source === 'graph' || Boolean(data.row?.seen_as.includes('graph')));
  const views = INSPECT_VIEWS.filter(v => (v.key === 'graph' ? previews : v.key === 'reads+graph' ? bothApply || view === 'reads+graph' && previews : true));
  // Previews off: Graph (and Reads + Graph) are hidden; Inspect shows Reads, and a line says why.
  const shownView: InspectView = !previews && (view === 'graph' || view === 'reads+graph') ? 'reads' : view;
  const tabs = TABS.map(t => ({ key: t.key, label: state.dots?.includes(t.key) && t.key !== tab ? `${t.label} •` : t.label }));
  const dots = state.dots;
  useEffect(() => {
    if (dots?.includes(tab)) updateVariantsState({ dots: dots.filter(d => d !== tab).length ? dots.filter(d => d !== tab) : undefined });
  }, [tab, dots]);

  return (
    <AnalysisPanelShell
      tabs={tabs}
      activeTab={tab}
      onTabChange={t => showVariantsPlace({ tab: t })}
      theme="rose"
      className="flex flex-col h-full"
      tabBarClassName="px-2"
      bodyMode="fill"
      isFullView={isFullView}
      header={header}
    >
      <div ref={bodyRef} data-testid="variants-panel" data-tab={tab} data-dots={(state.dots ?? []).filter(d => d !== tab).join(' ')} data-find-kind={state.findKind} data-inspect-view={state.inspect.view} data-layout="tabs">
        {tab === 'find' && find}

        {tab === 'inspect' && (
          <div className="flex flex-col gap-1.5 px-3 pt-2 text-[12px]" data-testid="variants-inspect" data-focus-kind={focusKind ?? ''}>
            {focus ? (
              <div data-testid="variants-focus" data-focus={focus.id}>
                {snpFocus
                  ? <SnpFocus key={focusKey ?? ''} focus={focus} scan={scan} state={state} duplicates={duplicates} onGroup={onGroupSnps} />
                  : <VariantCard key={focusKey ?? ''} focus={focus} data={data} policy={state.policy} />}
              </div>
            ) : (
              <div className="text-[11px] text-ink-muted" data-testid="variants-inspect-no-focus">
                No variant inspected yet: click a row in Find, ⌘-click (or right-click › Inspect) a difference or the SV row on the reads, or Inspect on a graph insertion.
              </div>
            )}
            <div className="flex flex-wrap items-center gap-2">
              <Segmented value={views.some(v => v.key === shownView) ? shownView : 'reads'} options={views}
                onChange={v => showVariantsPlace({ tab: 'inspect', view: v })} testId="variants-inspect-view" attr="data-inspect-view" />
            </div>
            {!previews && (
              <div className="rounded border border-amber-200 bg-amber-50 px-2 py-1 text-[11px] text-amber-900 dark:border-amber-800/50 dark:bg-amber-900/20 dark:text-amber-100"
                data-testid="variants-inspect-previews-off" role="note">
                <span className="font-semibold">Previews off:</span> Graph and "Open as a panel (insert expanded)" are hidden (they are Preview
                features). Settings › Show preview features shows them.
              </div>
            )}
            {tooNarrow && (
              <div data-testid="variants-inspect-too-narrow" className="flex flex-col items-center gap-2 p-3 text-center text-[11px] text-ink-muted">
                <span>Too narrow for the reads here.</span>
                <button type="button" className="rounded px-2 py-1 text-white hover:opacity-90" style={{ backgroundColor: '#db2777' }}
                  onClick={() => panelId && useBrowserStore.getState().setFullViewPanel(panelId)} data-testid="variants-inspect-full-view">Full view ⤢</button>
              </div>
            )}
            {lensTab !== null && !lensOfFocus && !snpFocus && !alleleShown && (
              <div className="flex flex-wrap items-center gap-2 text-[11px] text-ink-muted" data-testid="variants-lens-other-focus">
                <span>{focusInsertion?.t === 'I' ? 'The lens holds another insertion.' : 'Reads and Sequence show an insertion\'s reads: this variant is not one of a dataset\'s insertions.'}</span>
                {focusInsertion?.t === 'I' && (
                  <AnalysisButton variant="soft" theme="rose" data-testid="variants-lens-open-focus"
                    onClick={() => openInsertionLens(targetForCluster({ ref: focusInsertion.ref, len: focusInsertion.len }, focus!.datasetId!, focus!.chrom!))}>
                    Open its reads</AnalysisButton>
                )}
              </div>
            )}
            {shownView === 'reads' && snpFocus && (
              <div className="text-[11px] text-ink-muted" data-testid="variants-snp-reads-note">A SNP's reads: "Reads at the site by allele" above groups them in their panel.</div>
            )}
            {shownView === 'graph' && (focus && !snpFocus ? <InspectGraphView focus={focus} data={data} /> : graphInspected ? (
              <div data-testid="variants-inspect-graph"><DockedGraphInspector /></div>
            ) : (
              <div className="text-[11px] text-ink-muted" data-testid="variants-inspect-graph" data-empty="true">
                Inspect a graph insertion (right-click › Inspect on the graph), or a variant in Find, to see the paths through it.
              </div>
            ))}
            {shownView === 'evidence' && <InspectEvidenceView key={focusKey ?? ''} focus={focus} snp={snpFocus} state={state} duplicates={duplicates} row={data.row} />}
            {shownView === 'sequence' && <SequenceInputLine />}
            {alleleShown && <AlleleSequence />}
          </div>
        )}

        {/* The lens (Inspect › Reads and Sequence, Find › Insertions): one instance, kept while it holds an insertion. */}
        {lensMounted && (
          <div hidden={!lensShown} data-testid="variants-lens" data-lens-tab={lensShown ? lensTab : undefined}
            className={`${lensShown ? '' : 'hidden'} ${lensTab === 'lens' ? 'border-l-2 border-[#4d7c0f] ml-3' : ''}`}>
            <InsertionLensPanel host={VARIANTS_LENS_HOST} embedded tab={lensShown ? lensTab! : 'lens'} onTab={onLensTab} />
          </div>
        )}

        {tab === 'inspect' && shownView === 'reads+graph' && focus && !snpFocus && (
          <div className="px-3 pt-2 text-[12px]" data-testid="variants-inspect-reads-graph"><InspectGraphView focus={focus} data={data} /></div>
        )}

        {tab === 'genotype' && <>{genotype}{combos}</>}

        {tab === 'compare' && <CompareTab state={state} />}
      </div>
      {splitDialog}
    </AnalysisPanelShell>
  );
}

export default VariantsPanel;
