import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../../../stores/browserStore';
import { MIN_FOOTPRINTS_ALL_READS, autoAllReadsText, minFootprintsThreshold } from '../../../../stores/uiSlice';
import { openSummaryTarget } from '../../shared';
import { defineSettings, inSidebar, settingAnchor, storeToggle } from '../../../../utils/settingsCatalog';

export const FOOTPRINT_FILTER_SETTINGS = defineSettings({
  showDuplicateReads: {
    id: 'view.show-duplicate-reads',
    label: 'Show duplicate reads',
    keywords: ['duplicates', '0x400', 'pcr duplicates', 'dedup', 'flag'],
    location: inSidebar('view.advanced'),
    toggle: storeToggle('showDuplicateReads', 'setShowDuplicateReads'),
  },
  showQcFailReads: {
    id: 'view.show-qcfail-reads',
    label: 'Show QC-fail reads (incl. FiberHMM chimeras)',
    keywords: ['QC fail', '0x200', 'chimera', 'strand swap'],
    location: inSidebar('view.advanced'),
    toggle: storeToggle('showQcFailReads', 'setShowQcFailReads'),
  },
  minFootprints: {
    id: 'view.min-footprints',
    label: 'Min footprints',
    keywords: ['minimum footprints per read', 'read filter', 'sparse reads', 'hide reads',
      'uncalled reads', 'not called', 'no footprint calls', 'all reads, including uncalled'],
    location: inSidebar('view.advanced'),
  },
  minFootprintsAutoRelax: {
    id: 'view.min-footprints-auto-relax',
    label: 'Relax the default when it hides at least',
    keywords: ['auto relax', 'automatic', 'short reads', 'amplicons', 'min footprints default'],
    location: inSidebar('view.advanced'),
  },
  minFpQuality: {
    id: 'view.legacy-fp-quality',
    label: 'Legacy FP quality',
    keywords: ['quality', 'min_fp_quality', 'score cutoff', 'older session'],
    location: inSidebar('view.advanced'),
    hiddenReason: () => (useBrowserStore.getState().minFpQuality > 0 ? null : 'shown only when an older session set it'),
  },
});

/** The auto-relax cutoff (owner decision 5): how many reads the untouched default must hide, in every read panel in
 *  view, before it relaxes itself. 0: never. */
function AutoRelaxCutoff() {
  const value = useBrowserStore(s => s.minFootprintsAutoRelaxMin);
  const set = useBrowserStore(s => s.setMinFootprintsAutoRelaxMin);
  return (
    <div className="flex items-center gap-2" {...settingAnchor(FOOTPRINT_FILTER_SETTINGS.minFootprintsAutoRelax)}>
      <span className="text-[12px] text-gray-600 dark:text-gray-400">{FOOTPRINT_FILTER_SETTINGS.minFootprintsAutoRelax.label}:</span>
      <input data-testid="min-footprints-auto-relax-input" type="number" min={0} value={value}
        onChange={e => set(parseInt(e.target.value) || 0)} className="input-tool w-14 text-xs"
        title="When the untouched Min footprints default hides every read of every read panel in view, and at least this many, it relaxes (to 0, or to All reads for uncalled data). 0: never relax automatically." />
      <span className="text-[11px] text-gray-500 dark:text-gray-400">reads (0: never)</span>
    </div>
  );
}

export function FootprintReadFilters() {
  const {
    minFootprints, setMinFootprints,
    minFpQuality, setMinFpQuality,
    showDuplicateReads, setShowDuplicateReads,
  } = useBrowserStore(useShallow(s => ({
    minFootprints: s.minFootprints, setMinFootprints: s.setMinFootprints,
    minFpQuality: s.minFpQuality, setMinFpQuality: s.setMinFpQuality,
    showDuplicateReads: s.showDuplicateReads, setShowDuplicateReads: s.setShowDuplicateReads,
  })));

  const hasLegacyQualityFilter = minFpQuality > 0;
  const allReads = minFootprints === MIN_FOOTPRINTS_ALL_READS;
  const autoAllReads = useBrowserStore(st => autoAllReadsText(st.minFootprintsNotice, st.minFootprints));

  return (
    <>
      <label className="flex items-center gap-2 text-[13px] text-gray-600 dark:text-gray-400" {...settingAnchor(FOOTPRINT_FILTER_SETTINGS.showDuplicateReads)}>
        <input
          type="checkbox"
          checked={showDuplicateReads}
          onChange={e => setShowDuplicateReads(e.target.checked)}
          className="rounded"
        />
        {FOOTPRINT_FILTER_SETTINGS.showDuplicateReads.label}
        <span
          className="text-[11px] text-ink-secondary"
          title="Reads marked with BAM flag 0x400 or FiberHMM BigBed isDuplicate. Hidden from display and analyses by default."
        >
          (0x400)
        </span>
      </label>

      <QcFailReadToggle />

      <div className="flex items-center gap-2" {...settingAnchor(FOOTPRINT_FILTER_SETTINGS.minFootprints)}>
        <span className="text-[13px] text-gray-600 dark:text-gray-400">{FOOTPRINT_FILTER_SETTINGS.minFootprints.label}:</span>
        <input
          data-copilot-anchor="min-footprints-input"
          data-testid="min-footprints-input"
          type="number"
          value={minFootprintsThreshold(minFootprints)}
          disabled={allReads}
          onChange={e => setMinFootprints(Math.max(0, parseInt(e.target.value) || 0))}
          className="input-tool w-14 text-xs disabled:opacity-50"
          min={0}
          title="Minimum footprints per read. Reads with fewer are hidden. 0 = every called read. Reads without footprint calls are hidden at every value."
        />
        <label className="flex items-center gap-1 text-[12px] text-gray-600 dark:text-gray-400" title={MIN_FOOTPRINTS_ALL_READS_TOOLTIP}
          data-testid="min-footprints-all-reads">
          <input type="checkbox" checked={allReads} className="rounded"
            onChange={e => (e.target.checked ? setMinFootprints(MIN_FOOTPRINTS_ALL_READS) : useBrowserStore.getState().leaveAllReadsMinFootprints())} />
          {MIN_FOOTPRINTS_ALL_READS_LABEL}
        </label>
        {autoAllReads && <span className="text-[11px] text-amber-700 dark:text-amber-300" data-testid="min-footprints-auto-all-reads">({autoAllReads})</span>}
      </div>

      <AutoRelaxCutoff />

      <div className="text-[11px] text-gray-500 dark:text-gray-400">
        Quality filters (score cutoffs) are added and edited in Labeling &gt; Quality; the toolbar's Quality group turns them on or off.{' '}
        <button
          type="button"
          onClick={() => openSummaryTarget('quality', 'sidebar-footprint-read-filters')}
          className="font-medium text-blue-600 underline-offset-2 hover:underline dark:text-blue-300"
        >
          Open
        </button>
      </div>

      {hasLegacyQualityFilter && (
        <div className="rounded-md bg-amber-50/80 dark:bg-amber-950/25 border border-amber-200 dark:border-amber-900/50 px-2 py-1.5 space-y-1">
          <div className="text-[11px] text-amber-800 dark:text-amber-300">
            Legacy primary FP quality filter is active from an older session. Prefer layer quality filters for reproducible analysis.
          </div>
          <div className="flex items-center gap-2" {...settingAnchor(FOOTPRINT_FILTER_SETTINGS.minFpQuality)}>
            <span className="text-[12px] text-gray-600 dark:text-gray-400">{FOOTPRINT_FILTER_SETTINGS.minFpQuality.label}:</span>
            <input
              data-copilot-anchor="quality-filter-input"
              type="number"
              value={minFpQuality}
              onChange={e => setMinFpQuality(Math.max(0, parseInt(e.target.value) || 0))}
              className="input-tool w-14 text-xs"
              min={0}
              max={255}
              title="Legacy BAM-only primary footprint quality score. 0 disables this compatibility filter."
            />
            <button
              onClick={() => setMinFpQuality(0)}
              className="text-[11px] text-amber-700 dark:text-amber-300 hover:underline"
              title="Disable the legacy min_fp_quality request parameter"
            >
              reset
            </button>
          </div>
        </div>
      )}
    </>
  );
}


/** Min footprints' last choice (MIN_FOOTPRINTS_ALL_READS): no threshold, uncalled reads shown. */
export const MIN_FOOTPRINTS_ALL_READS_LABEL = 'All reads, including uncalled';
export const MIN_FOOTPRINTS_ALL_READS_TOOLTIP = 'Min footprints hides reads without footprint calls at every value (0 = every called read): '
  + 'reads the footprint caller skipped (no MA/Ma nuc, msp or tf group, no ns/nl or as/al arrays). '
  + 'This choice shows every read, those included. Turning Min footprints off on sparse data never does.';

export function QcFailReadToggle() {
  const show = useBrowserStore(s => s.showQcFailReads);
  const setShow = useBrowserStore(s => s.setShowQcFailReads);
  return <label className="flex items-center gap-2 text-[13px] text-gray-600 dark:text-gray-400" {...settingAnchor(FOOTPRINT_FILTER_SETTINGS.showQcFailReads)}>
    <input type="checkbox" checked={show} onChange={e => setShow(e.target.checked)} className="rounded" />
    {FOOTPRINT_FILTER_SETTINGS.showQcFailReads.label}
  </label>;
}
