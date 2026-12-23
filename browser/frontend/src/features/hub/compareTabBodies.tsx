/**
 * The hub's Compare › Differential and Compare › Quantify bodies (3.2, HUB_32 P5): hosts around the engines Plots and
 * the Quantify card already have.
 *
 * - Differential: features/plots/DifferentialPlot on the hub's own spec (hubCompare.ts), following the browser's view;
 *   features default to the selection (else every hub set in view); A against B by dataset, cluster or read groups;
 *   Keep puts the result in the Plots Gallery (a kept card opens back here).
 * - Quantify: the Quantify card (windowQuant/QuantifyCard) on the same `frontend.windowQuant` spec, full width, with
 *   Compare by (Selection, Datasets, Clusters, Clusters × datasets, Meta-locus pools) and Bounds as the mock's rows;
 *   comparison 'selection' groups by the selected classes (windowQuant/selection.ts). The windows, the x-axis and
 *   Select window live in the Quantify window panel (they act on the metaprofiles above the reads): a Windows row
 *   names them and links there, and a Metaprofile row is that panel's own Metaprofile section.
 */
import { isVariantStateRef } from '../../api/features';
import { useCallback, useMemo, useState, type ReactNode } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { useAnalysisSettingsKey } from '../../hooks/useAnalysisSettingsKey';
import { usePlotTargets } from '../plots/usePlotTargets';
import { useReadGroups, isReadGroupBy } from '../plots/readGroups';
import { DifferentialPlot, type DifferentialResult } from '../plots/DifferentialPlot';
import { DiffDisplay } from '../plots/PlotsWorkspace';
import { DIFF_FEATURES, normalizeDiffSettings, PLOT_GROUP_BY, groupAvailable, type PlotSpec } from '../plots/plotModel';
import { keepPlotEntry, recordResult, useGallerySeed } from '../plots/galleryActions';
import { MAX_STORED_DIFF_ROWS } from '../plots/gallery';
import { diffThumbnail } from '../plots/diffCharts';
import { QuantifyCard } from '../windowQuant/QuantifyCard';
import { MetaprofileDisplayControls } from '../windowQuant/WindowQuantPanel';
import { openQuantifyWindowPanel } from '../windowQuant/panel';
import { SelectionGroupByControl } from '../windowQuant/SelectionGroupBy';
import { selectionPlan } from '../windowQuant/selection';
import { selectionRefsInView } from '../windowQuant/selectionSource';
import { isMetaChrom, type QuantSpec } from '../windowQuant/spec';
import { selectionHits } from '../windowQuant/hits';
import { classColumns, CLASS_SELECT_DEFAULTS } from '../classSelect/model';
import { defaultHubDiff } from './hubCompare';
import { hubSelection } from './hubSelectionStore';
import type { HubTabProps } from './tabRegistry';
import type { PlotFreshness } from '../plots/follow';

const PILL = 'rounded-md border px-2 py-0.5 text-[12px]';
const PILL_ON = 'border-gray-900 bg-gray-900 text-white dark:border-white dark:bg-white dark:text-gray-900';
const PILL_OFF = 'border-line bg-white text-ink hover:bg-gray-50 dark:border-white/15 dark:bg-transparent dark:text-gray-100 dark:hover:bg-white/5';
const PILL_DIS = 'cursor-not-allowed border-line bg-white text-ink-muted opacity-60 dark:border-white/10 dark:bg-transparent';

function Pills<T extends string>({ options, value, onChange, testId }: {
  options: Array<{ value: T; label: string; title?: string; disabled?: string | null }>; value: T; onChange: (v: T) => void; testId: string;
}) {
  return <span className="inline-flex flex-wrap gap-1" data-testid={testId}>
    {options.map(o => <button key={o.value} type="button" aria-pressed={value === o.value} disabled={Boolean(o.disabled)} data-testid={`${testId}-${o.value}`}
      title={o.disabled ?? o.title} onClick={() => onChange(o.value)} className={`${PILL} ${o.disabled ? PILL_DIS : value === o.value ? PILL_ON : PILL_OFF}`}>{o.label}</button>)}
  </span>;
}

function Row({ label, children }: { label: string; children: ReactNode }) {
  return <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
    <span className="w-28 shrink-0 text-[11px] font-semibold uppercase tracking-[0.06em] text-ink-secondary">{label}</span>
    {children}
  </div>;
}

// ------------------------------------------------------------------------------------------------ Differential

export function DifferentialHubTab({ width }: HubTabProps) {
  const stored = useBrowserStore(s => s.hubCompare?.diff ?? null);
  const setDiff = useBrowserStore(s => s.setHubDiff);
  const selKey = useBrowserStore(s => hubSelection(s).filter(h => h.hasStates).length);
  const datasets = useBrowserStore(s => s.datasets);
  // Untouched, the tab follows the selection: features = the selection while it has classes, else all in view.
  const plot = useMemo(() => stored ?? defaultHubDiff(), [stored, selKey]);   // eslint-disable-line react-hooks/exhaustive-deps
  const settingsKey = useAnalysisSettingsKey();
  const targets = usePlotTargets(null);
  const byCluster = plot.groupBy === 'cluster';
  const target = byCluster && targets.clusters ? targets.clusters : targets.allReads;
  const groupsState = useReadGroups(plot.groupBy);
  const readGroups = isReadGroupBy(plot.groupBy) ? groupsState.groups : null;
  const seed = useGallerySeed(s => (s.seedFor === plot.id ? s.diffSeed : null));
  // Results by request key (the plot reports each request's result once; going back to earlier settings shows it again).
  const [results, setResults] = useState<Map<string, DifferentialResult>>(() => new Map());
  const [kept, setKept] = useState<string | null>(null);
  // What the plot shows against the current request: Keep applies only to the current, successful result (a settings
  // change or a failed run leaves the previous result unkeepable).
  const [fresh, setFresh] = useState<{ state: PlotFreshness; requestKey: string } | null>(null);
  // The plot reports the new request's freshness as soon as it renders (a threshold-only change keeps the request).
  const update = (patch: Partial<PlotSpec>) => { setKept(null); setDiff({ ...plot, ...patch }); };
  const onResult = useCallback((r: DifferentialResult) => {
    setResults(m => { const next = new Map(m); next.delete(r.entry.key); next.set(r.entry.key, r);
      while (next.size > 8) next.delete(next.keys().next().value as string); return next; });
    setKept(null);
  }, []);
  const onFreshness = useCallback((f: { state: PlotFreshness; requestKey: string }) => { setFresh(f); }, []);
  const last = fresh?.state === 'current' ? results.get(fresh.requestKey) ?? null : null;
  const canKeep = Boolean(last);
  const keep = () => {
    if (!last) return;
    const ds = [...new Set([...last.entry.groups.A.datasets, ...last.entry.groups.B.datasets])];
    // The plot as shown now (a threshold-only edit keeps the request but changes the calls) and its thumbnail redrawn.
    const { entry } = recordResult({
      plot, computedFor: last.entry.locus, requestKey: last.entry.key, byPanel: {}, items: [{ id: 'A', title: last.entry.groups.A.label }, { id: 'B', title: last.entry.groups.B.label }],
      thumb: diffThumbnail(last.entry.rows, plot.diff.qMax, plot.diff.deltaMin), datasets: ds.map(id => datasets.find(d => d.id === id)?.label ?? id), parentId: null, name: plot.name,
      diff: { rows: last.entry.rows.slice(0, MAX_STORED_DIFF_ROWS), groups: last.entry.groups, test: last.entry.test, density: last.entry.density },
      note: `${last.entry.rows.filter(x => x.testable).length} of ${last.entry.rows.length} features tested · A = ${last.entry.groups.A.label} · B = ${last.entry.groups.B.label} · from the Feature hub`,
    });
    const k = entry ? keepPlotEntry(entry.id) : null;
    setKept(k ? k.id : null);
  };
  const groupOpts = PLOT_GROUP_BY.filter(g => g.value !== 'none' && groupAvailable(g, 'differential')).map(g => ({ value: g.value, label: g.label,
    title: g.help, disabled: g.value === 'cluster' && !targets.clusters ? 'Needs a clustering of these reads (Cluster in the toolbar).' : null }));
  return (
    <div className="space-y-3" data-testid="hub-diff" data-features={plot.diff.features}>
      <div className="space-y-2 rounded-lg border border-line p-3 dark:border-white/10" data-testid="hub-diff-header">
        <Row label="Features">
          <Pills testId="hub-diff-features" value={plot.diff.features} onChange={v => update({ diff: normalizeDiffSettings({ ...plot.diff, features: v }) })}
            options={DIFF_FEATURES.map(f => ({ value: f.value, label: f.value === 'hub-selection' ? 'Selection' : f.label, title: f.help }))} />
        </Row>
        <Row label="A against B">
          <Pills testId="hub-diff-group" value={plot.groupBy} onChange={v => update({ groupBy: v, compareAB: null })} options={groupOpts} />
        </Row>
        <details>
          <summary className="cursor-pointer text-[11px] text-ink-secondary" data-testid="hub-diff-settings-toggle">Advanced</summary>
          <div className="mt-2 max-w-sm"><DiffDisplay settings={plot.diff} onChange={patch => update({ diff: normalizeDiffSettings({ ...plot.diff, ...patch }) })} /></div>
        </details>
        <div className="flex items-center gap-2 text-[11px]">
          <button type="button" className={`${PILL} ${PILL_OFF}`} data-testid="hub-diff-keep" disabled={!canKeep}
            title={canKeep ? 'Keep this result in the Plots Gallery (it opens back here)' : 'Keep is for the current result: wait for it to finish'} onClick={keep}>☆ Keep</button>
          {kept && <span className="text-ink-muted" data-testid="hub-diff-kept">Kept in the Gallery</span>}
          {stored && <button type="button" className="ml-auto text-ink-muted hover:underline" data-testid="hub-diff-reset" title="Back to the defaults (features follow the selection)" onClick={() => setDiff(null)}>Reset</button>}
        </div>
      </div>
      <DifferentialPlot plot={plot} target={target} clusters={byCluster && targets.clusters ? targets.clusters : null} pending={false}
        width={Math.max(500, (width ?? 900) - 24)} settingsKey={settingsKey} wanted={target} seed={seed} onResult={onResult} onFreshness={onFreshness}
        onChange={patch => update({ ...(patch.compareAB !== undefined ? { compareAB: patch.compareAB } : {}),
          ...(patch.diff ? { diff: normalizeDiffSettings({ ...plot.diff, ...patch.diff }) } : {}) })}
        onLocus={(chrom, start, end) => { const st = useBrowserStore.getState(); const w = Math.max(st.end - st.start, Math.ceil((end - start) * 3), 1_000);
          const s0 = Math.max(0, Math.round((start + end) / 2 - w / 2)); st.setViewport(chrom, s0, s0 + w); }}
        readGroups={readGroups} groupsSig={groupsState.signature} groupsBlocker={groupsState.blocker} />
    </div>
  );
}

// ------------------------------------------------------------------------------------------------ Quantify

export function QuantifyHubTab({ width }: HubTabProps) {
  const spec = useBrowserStore(s => s.windowQuant.spec);
  const hasWindow = useBrowserStore(s => Boolean(s.windowQuant.window));
  const windowNames = useBrowserStore(useShallow(s => (s.windowQuant.windows ?? []).map(w => w.name)));
  const update = useBrowserStore(s => s.updateQuantSpec);
  const { chrom, selected, params } = useBrowserStore(useShallow(s => ({ chrom: s.chrom, selected: s.selectedFeatures, params: s.classSelectParams ?? CLASS_SELECT_DEFAULTS })));
  const meta = isMetaChrom(chrom);
  const columns = useMemo(() => classColumns(selectionRefsInView({ selectedFeatures: selected, chrom })), [selected, chrom]);
  const plan = useMemo(() => selectionPlan(columns, spec.selectionGroupBy, params.maxK), [columns, spec.selectionGroupBy, params.maxK]);
  const nHits = useMemo(() => selectionHits(selected).total, [selected]);
  const nVariants = useMemo(() => selected.filter(f => isVariantStateRef(f) && f.hubHit?.stateSpec).length, [selected]);
  const compare: Array<{ value: QuantSpec['comparison']; label: string; title?: string; disabled?: string | null }> = [
    { value: 'selection', label: 'Selection', title: 'The combinations of the selected classes (as Combinations counts them), per dataset',
      disabled: columns.length ? null : 'Select classes first: right-click a class in the tracks above the reads, or a row in the hub.' },
    { value: 'datasets', label: 'Datasets' },
    { value: 'clusters', label: 'Clusters', title: 'Each cluster, pooled across the clustered datasets (nothing clustered: per dataset)' },
    { value: 'clusters-datasets', label: 'Clusters × datasets' },
    { value: 'pools', label: 'Meta-locus pools', disabled: meta ? null : 'Open a meta-locus (a BED file pooled into one locus) first.' },
  ];
  const bounds: Array<{ value: QuantSpec['bounds']; label: string; title?: string; disabled?: string | null }> = [
    { value: 'window', label: hasWindow ? 'Window' : 'Window (none: the whole view)', title: 'The windows set in the Quantify window panel (Select window and a drag on the metaprofile, or type the span there)' },
    { value: 'region', label: 'Region in view' },
    { value: 'hits', label: `Selected hits (${nHits.toLocaleString('en-US')})`, title: 'Each read–hit pair one unit, over the one selection\'s features with a span',
      disabled: meta ? 'Selected hits are genome loci: on a meta-locus quantify its sites.' : nHits ? null : 'Select features with a span first (right-click a class, or pick hits in the hub).' },
    { value: 'sites', label: 'Meta-locus sites', disabled: meta ? null : 'Open a meta-locus first: each read–site pair is then one observation.' },
  ];
  return (
    <div className="space-y-3" data-testid="hub-quant" data-comparison={spec.comparison}>
      <div className="space-y-2 rounded-lg border border-line p-3 dark:border-white/10" data-testid="hub-quant-header">
        <Row label="Compare by">
          <Pills testId="hub-quant-compare" value={spec.comparison} onChange={v => update({ comparison: v, reference: null })} options={compare} />
          {spec.comparison === 'selection' && <SelectionGroupByControl spec={spec} plan={plan} onChange={patch => update(patch)} testId="hub-quant-group-by" />}
          {/* 3.2.1 (Variants V5): genotype groups as a comparison. The selected variants' per-read genotypes are the
              selection's states (one engine), so this is Selection over them; Variants › Genotype counts the same. */}
          {nVariants > 0 && (
            <button type="button" className="rounded border border-pink-300 px-2 py-0.5 text-[11px] text-pink-800 hover:bg-pink-50 dark:border-pink-700 dark:text-pink-200 dark:hover:bg-pink-900/20"
              data-testid="hub-quant-genotype" aria-pressed={spec.comparison === 'selection'}
              title="Compare the genotype groups of the selected variants (SVs, SNPs, differences, graph bubbles), per dataset: the groups Variants › Genotype shows"
              onClick={() => update({ comparison: 'selection', reference: null })}>
              Genotype groups ({nVariants} variant{nVariants === 1 ? '' : 's'})
            </button>
          )}
        </Row>
        <Row label="Bounds">
          <Pills testId="hub-quant-bounds" value={spec.bounds} onChange={v => update({ bounds: v })} options={bounds} />
          {spec.comparison === 'selection' && <span className="text-[11px] text-ink-muted">a selected class's share counts the reads where its state was called</span>}
        </Row>
        <Row label="Windows">
          <span className="text-[11px] text-ink-muted" data-testid="hub-quant-windows" data-count={windowNames.length}>
            {windowNames.length ? windowNames.join(', ') : hasWindow ? '1 window' : 'none: the whole view'}</span>
          <button type="button" data-testid="hub-quant-open-panel" onClick={openQuantifyWindowPanel}
            className="rounded border border-amber-400 bg-amber-50 px-1.5 py-0.5 text-[11px] font-medium text-amber-900 hover:bg-amber-100 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-100"
            title="Set the windows, the x-axis and Select window on the metaprofiles: opens the Quantify window panel beside the reads">
            Set windows in the Quantify window panel ›</button>
        </Row>
        <Row label="Metaprofile">
          <MetaprofileDisplayControls testId="hub-quant" />
        </Row>
      </div>
      <QuantifyCard origin="hub" width={Math.max(480, (width ?? 900) - 40)} testId="hub-quant-card" hostHeader />
    </div>
  );
}
