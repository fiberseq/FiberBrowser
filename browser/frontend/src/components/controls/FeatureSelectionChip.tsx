/**
 * The class selection bar in the main toolbar: the selected features (footprint classes, NFR variants, regularity
 * geometries, plugin packs' kinds) as removable chips ("G1 × · FP3 × · NFR2 V1 ×"), with the actions on them —
 * Filter, Cluster into combinations, Sort, the feature hub (send, quantify), Split into panels — and the selection's
 * options. Cluster, Sort and Filter in the toolbar act on the same selection. Right-click a class in the tracks above
 * the reads to add it (with its menu), shift / cmd-click to toggle it.
 */
import { useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { featureHasStates, featureHere, featureKey, featureKindDef, featureKindWithActions, type FeatureRef } from '../../stores/featureStore';
import { sameChrom } from '../../utils/chromAliases';
import { X } from '../ui/Icons';
import { requestSplitForFeatures } from '../../utils/splitPanels';
import { ReadContextMenu, type ContextMenuEntry } from '../tracks/read-track/ReadContextMenu';
import { classColumns, kCapMessage, CLASS_SELECT_DEFAULTS, MAX_K_LIMIT, type ClassSelectParams } from '../../features/classSelect/model';
import { removeClasses, runAndReport } from '../../features/classSelect/actions';

export const CHIP_BTN = 'rounded-full px-1.5 text-[10px] font-medium text-gray-600 hover:bg-gray-200 hover:text-gray-900 dark:text-gray-300 dark:hover:bg-white/15';

/** The selected features on the main view's chromosome. */
export function useFeaturesInView(): FeatureRef[] {
  const { selected, chrom } = useBrowserStore(useShallow(s => ({ selected: s.selectedFeatures, chrom: s.chrom })));
  return useMemo(() => selected.filter(f => featureHere(f, chrom, sameChrom)), [selected, chrom]);
}

const FILTER_WORDS = { all: 'all', any: 'any', none: 'none' } as const;

export function barMenu(params: ClassSelectParams, k: number): ContextMenuEntry[] {
  const cap = kCapMessage(k, params.maxK);
  return [
    { kind: 'heading', label: 'Filter reads' },
    { kind: 'item', action: 'cs:filter-all', label: 'With all selected classes', icon: 'filter' },
    { kind: 'item', action: 'cs:filter-any', label: 'With any selected class', icon: 'filter' },
    { kind: 'item', action: 'cs:filter-none', label: 'With none of them (hide the others)', icon: 'filter' },
    { kind: 'separator' },
    { kind: 'item', action: 'cs:cluster', label: `Cluster into combinations (up to ${2 ** Math.min(k, params.maxK)} groups)`, icon: 'split',
      disabled: Boolean(cap), title: cap ?? undefined },
    { kind: 'item', action: 'cs:sort', label: 'Sort reads by combination', icon: 'reads' },
    { kind: 'separator' },
    { kind: 'item', action: 'cs:quantify', label: 'Quantify combinations in the feature hub', icon: 'stats' },
    { kind: 'item', action: 'cs:hub', label: 'Show in the feature hub', icon: 'layers' },
    { kind: 'item', action: 'bar:options', label: 'Selection options…', icon: 'settings' },
    { kind: 'item', action: 'cs:clear', label: 'Clear the selection', icon: 'x' },
  ];
}

/** The selection's parameters (all adjustable, provisional defaults), in a small panel under the bar. */
export function OptionsBox({ x, y, onClose }: { x: number; y: number; onClose: () => void }) {
  const params = useBrowserStore(s => s.classSelectParams ?? CLASS_SELECT_DEFAULTS);
  const set = useBrowserStore(s => s.setClassSelectParams);
  const row = 'flex items-center justify-between gap-2';
  const sel = 'input-tool min-h-0 rounded px-1 py-0.5 text-[11px]';
  return createPortal(
    <div role="dialog" aria-label="Class selection options" data-testid="class-select-options"
      className="fb-menu !fixed !z-[200] w-80 space-y-1.5 p-2 text-[11px]" style={{ left: Math.min(x, window.innerWidth - 330), top: y }}
      onKeyDown={e => { e.stopPropagation(); if (e.key === 'Escape') onClose(); }}>
      <div className="flex items-center justify-between font-medium">Class selection options
        <button type="button" aria-label="Close the options" className="rounded p-0.5 hover:bg-gray-200 dark:hover:bg-white/15" onClick={onClose}><X size={10} /></button></div>
      <label className={row} title="k classes make up to 2^k combinations: beyond this the groups get too many and too small to read">
        Most classes in a combination
        <select className={sel} data-testid="cs-opt-maxk" value={params.maxK} onChange={e => set({ maxK: Number(e.target.value) })}>
          {Array.from({ length: MAX_K_LIMIT }, (_, i) => i + 1).map(n => <option key={n} value={n}>{n} (≤ {2 ** n} groups)</option>)}
        </select></label>
      <label className={row} title="Reads that can't be called for a selected class are never counted as absent">
        Reads not covered by a class
        <select className={sel} data-testid="cs-opt-notcovered" value={params.notCovered} onChange={e => set({ notCovered: e.target.value as ClassSelectParams['notCovered'] })}>
          <option value="separate">their own group</option><option value="exclude">left out of the groups</option>
        </select></label>
      <label className={row} title="A footprint class picked in one dataset's track">
        Footprint class from one dataset
        <select className={sel} data-testid="cs-opt-fp" value={params.fpPartners} onChange={e => set({ fpPartners: e.target.value as ClassSelectParams['fpPartners'] })}>
          <option value="family">the family in every dataset</option><option value="dataset">that dataset only</option>
        </select></label>
      <label className={row} title="Combinations: always one group per pattern; or a panel's own grouping when it takes the selection (NFR variant configurations), as the toolbar's Cluster">
        Grouping for Cluster reads
        <select className={sel} data-testid="cs-opt-engine" value={params.clusterEngine} onChange={e => set({ clusterEngine: e.target.value as ClassSelectParams['clusterEngine'] })}>
          <option value="patterns">per-read patterns</option><option value="planners">a panel's grouping when it has one</option>
        </select></label>
      <label className={row} title="Shares in the hub standardised to the pooled m6A/kb distribution (regularity comparisons are always density matched)">
        Shares matched for marking density
        <select className={sel} data-testid="cs-opt-density" value={params.densityMatch} onChange={e => set({ densityMatch: e.target.value as ClassSelectParams['densityMatch'] })}>
          <option value="regularity">with a regularity geometry</option><option value="always">always</option><option value="off">off</option>
        </select></label>
      <label className={row}>Density bins
        <input type="number" min={2} max={20} className={`${sel} w-16`} data-testid="cs-opt-bins" value={params.densityBins} onChange={e => set({ densityBins: Number(e.target.value) })} /></label>
      <label className={row} title="A bin counts when every dataset has at least this many callable reads in it">Minimum reads per bin
        <input type="number" min={1} max={1000} className={`${sel} w-16`} data-testid="cs-opt-minbin" value={params.densityMinPerBin} onChange={e => set({ densityMinPerBin: Number(e.target.value) })} /></label>
      <label className={row} title="Pairwise association pairs classes up to this far apart (0: the selection's span)">Largest pair distance (bp; 0 = whole selection)
        <input type="number" min={0} max={1000000} step={500} className={`${sel} w-24`} data-testid="cs-opt-pairdist" value={params.pairMaxDistance} onChange={e => set({ pairMaxDistance: Number(e.target.value) })} /></label>
      <label className={row} title="What Filter (the bar's button and the right-click's first filter) keeps">
        Filter button keeps reads with
        <select className={sel} data-testid="cs-opt-filter" value={params.defaultFilter} onChange={e => set({ defaultFilter: e.target.value as ClassSelectParams['defaultFilter'] })}>
          <option value="all">all of them</option><option value="any">any of them</option><option value="none">none of them</option>
        </select></label>
      <div className="flex justify-end"><button type="button" className="underline underline-offset-2" data-testid="cs-opt-reset" onClick={() => set(CLASS_SELECT_DEFAULTS)}>Defaults</button></div>
    </div>, document.body);
}

export function FeatureSelectionChip({ peaksAlsoSelected = false }: { peaksAlsoSelected?: boolean }) {
  const features = useFeaturesInView();
  const all = useBrowserStore(s => s.selectedFeatures);
  const params = useBrowserStore(s => s.classSelectParams ?? CLASS_SELECT_DEFAULTS);
  const [menu, setMenu] = useState<{ x: number; y: number } | null>(null);
  const [options, setOptions] = useState<{ x: number; y: number } | null>(null);
  const moreRef = useRef<HTMLButtonElement>(null);
  const columns = useMemo(() => classColumns(features), [features]);
  const elsewhere = useMemo(() => {
    const here = new Set(features.map(featureKey));
    return classColumns(all.filter(r => !here.has(featureKey(r))));
  }, [all, features]);
  if (!features.length && !elsewhere.length) return null;
  // A kind with actions of its own (a plugin pack's): the chip's buttons are its own, on its features alone.
  const own = featureKindWithActions(features);
  const layers = [...new Set(features.map(f => featureKindDef(f.kind)?.layerLabel ?? f.kind))].join(' + ');
  const title = `Cluster, Sort and Filter act on these ${columns.length} class${columns.length === 1 ? '' : 'es'} (${layers})`
    + `${peaksAlsoSelected ? ', not on the selected peaks' : ''}. Right-click a class in the tracks above the reads to add it, shift- or ⌘-click to toggle; × on a chip removes it.`;
  const cap = kCapMessage(columns.length, params.maxK);
  const at = () => { const r = moreRef.current?.getBoundingClientRect(); return { x: r?.left ?? 0, y: (r?.bottom ?? 0) + 4 }; };
  return (
    <span data-testid="feature-selection-chip" title={title}
      className="inline-flex max-w-[34rem] items-center gap-1 rounded-full bg-gray-900/5 py-0.5 pl-2 pr-1 text-[11px] text-gray-800 ring-1 ring-gray-300 dark:bg-white/10 dark:text-gray-100 dark:ring-gray-600">
      <span className="sr-only" data-testid="feature-selection-names">{columns.map(c => c.short).join(', ')}</span>
      <span className="flex min-w-0 items-center gap-0.5 overflow-hidden" data-testid="class-chips">
        {columns.map((c, i) => (
          <span key={c.key} className="inline-flex flex-shrink-0 items-center gap-0.5" data-testid="class-chip" data-class={c.short}>
            {i > 0 && <span className="px-0.5 text-gray-400" aria-hidden="true">·</span>}
            <span className="inline-block h-2 w-2 rounded-sm" style={{ background: c.colour ?? '#64748b' }} />
            <span className="truncate" title={`${c.label}${c.refs.length > 1 ? ` (in ${c.refs.length} datasets)` : ''}`}>{c.short}</span>
            <button type="button" aria-label={`Remove ${c.short} from the selection`} data-testid="class-chip-remove"
              className="rounded-full p-0.5 text-gray-400 hover:bg-gray-200 hover:text-gray-900 dark:hover:bg-white/15 dark:hover:text-white"
              onClick={e => { e.stopPropagation(); removeClasses(c.refs); }}><X size={8} aria-hidden="true" /></button>
          </span>
        ))}
        {elsewhere.length > 0 && <span className="flex-shrink-0 rounded bg-gray-200 px-1 text-[10px] text-gray-600 dark:bg-white/10 dark:text-gray-300" data-testid="class-chip-elsewhere"
          title={`Not available in this view: ${elsewhere.map(c => `${c.short} (${c.refs.find(r => r.notHere)?.notHere ?? (c.refs.some(r => !featureHasStates(r)) ? 'selected, not combinable: no per-read states' : 'another chromosome')})`).join(', ')}. They stay selected and are used again where they are available; Cluster, Sort and Filter leave them out here (their reads are never counted as absent).`}>
          +{elsewhere.length} not here</span>}
      </span>
      {own ? <own.actions.Chip features={features.filter(f => f.kind === own.kind)} all={features} /> : features.length > 0 && <>
        <button type="button" data-testid="class-select-filter" className={CHIP_BTN}
          title={`Keep the reads with ${FILTER_WORDS[params.defaultFilter]} of the selected classes (the ⋯ menu has the others; Options sets which)`}
          onClick={() => runAndReport(`cs:filter-${params.defaultFilter}`)}>Filter</button>
        <button type="button" data-testid="class-select-cluster" className={CHIP_BTN} disabled={Boolean(cap)}
          title={cap ?? `One read group per present/absent combination (up to ${2 ** columns.length}); reads not covered by a class: ${params.notCovered === 'separate' ? 'their own group' : 'left out'}`}
          onClick={() => runAndReport('cs:cluster')}>Combinations</button>
        <button type="button" data-testid="feature-split-panels" className={CHIP_BTN}
          title="Split into panels: one read panel per group of these features (variant, pattern), to cluster them together and compare. Combinations groups them in this panel instead."
          onClick={() => { const error = requestSplitForFeatures(features); if (error) useBrowserStore.getState().setError(error); }}>Split</button>
        <button type="button" data-testid="class-select-quantify" className={CHIP_BTN} title="Per dataset: reads in each combination, prevalence, pairwise association (feature hub)"
          onClick={() => runAndReport('cs:quantify')}>Quantify</button>
        <button type="button" ref={moreRef} data-testid="class-select-more" aria-haspopup="menu" aria-label="More class actions" className={CHIP_BTN}
          onClick={() => setMenu(at())}>⋯</button>
      </>}
      <button type="button" aria-label="Clear the feature selection" data-testid="feature-selection-clear"
        className="rounded-full p-0.5 text-gray-500 hover:bg-gray-200 hover:text-gray-900 dark:hover:bg-white/15 dark:hover:text-white"
        onClick={() => runAndReport('cs:clear')}>
        <X size={10} aria-hidden="true" />
      </button>
      {menu && <ReadContextMenu<string> x={menu.x} y={menu.y} entries={barMenu(params, columns.length)} title={columns.map(c => c.short).join(' · ')}
        label="Class selection actions" testId="class-select-menu" onClose={() => setMenu(null)}
        onAction={action => {
          if (action === 'bar:options') { setOptions(at()); return; }
          runAndReport(action);
        }} />}
      {options && <OptionsBox x={options.x} y={options.y} onClose={() => setOptions(null)} />}
    </span>
  );
}
