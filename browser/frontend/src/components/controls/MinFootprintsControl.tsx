/**
 * Min footprints in the toolbar's Filter group (3.2): the read filter that is on by default, always on show with
 * its value and what it hides in view ("Min footprints 5 (default) · 29 of 3,202 hidden"). One click opens
 * the setting: the threshold, the default and Reset, "All reads, including uncalled", and auto-relax.
 *
 * It is the one place the setting is edited; the sidebar's Read Filters and the read panels' notices point here
 * (MIN_FOOTPRINTS_OPEN_EVENT).
 */
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { useClampedShift } from '../../utils/clampedShift';
import {
  DEFAULT_MIN_FOOTPRINTS, MIN_FOOTPRINTS_ALL_READS, minFootprintsThreshold,
} from '../../stores/uiSlice';
import {
  MIN_FOOTPRINTS_OPEN_EVENT, openMinFootprintsSetting, hiddenBadgeText, hiddenBadgeTitle, minFootprintsLabel, summarizeMinFootprintsHidden, type MinFootprintsHiddenSummary,
} from '../../utils/minFootprintsSummary';
import { defineSettings, settingAnchor } from '../../utils/settingsCatalog';
import { MIN_FOOTPRINTS_ALL_READS_LABEL, MIN_FOOTPRINTS_ALL_READS_TOOLTIP } from './sidebar/view/FootprintReadFilters';

export { MIN_FOOTPRINTS_OPEN_EVENT, openMinFootprintsSetting };

/** The setting (settings search, ⌘K): its id is unchanged from the sidebar's (3.1), so links to it still land. */
export const MIN_FOOTPRINTS_SETTINGS = defineSettings({
  minFootprints: {
    id: 'view.min-footprints',
    label: 'Min footprints',
    keywords: ['minimum footprints per read', 'read filter', 'sparse reads', 'hide reads', 'hidden reads',
      'uncalled reads', 'not called', 'no footprint calls', 'all reads, including uncalled', 'auto-relax', 'default 5',
      'relax the default when it hides at least', 'auto-relax cutoff', 'short reads', 'amplicons'],
    // 3.2: in the toolbar's Filter group, always on show (the sidebar points there).
    location: { kind: 'toolbar', group: 'filter', groupLabel: 'Filter', selector: '[data-testid="min-footprints-chip"]' },
  },
});

/** What the filter does, in one plain line (the popover's first line). */
export const MIN_FOOTPRINTS_HELP = 'Hides reads with fewer footprint calls than this, and reads without footprint calls, '
  + 'from the reads shown and from every analysis. Reads with few calls are real data (short reads, open chromatin): '
  + 'lower it to see them.';

/** Counts over the read panels, the last known while a new view is counted (no flicker on a pan). */
function useHiddenSummary(minFootprints: number): { summary: MinFootprintsHiddenSummary | null; stale: boolean } {
  const entries = useBrowserStore(s => s.signalCounts);
  // A view past the read limit loads no reads, so no counts come.
  const pastReadLimit = useBrowserStore(s => s.end - s.start > s.maxRegionForReads);
  const live = useMemo(() => summarizeMinFootprintsHidden(entries), [entries]);
  const last = useRef<{ value: number; summary: MinFootprintsHiddenSummary } | null>(null);
  if (live) last.current = { value: minFootprints, summary: live };
  // A held count is for this setting only (another threshold hides other reads), and never past the read limit
  // (no reads, no counts). Held across a pan or zoom while the new view's counts load.
  if (!live && pastReadLimit) last.current = null;
  const held = !live && last.current && last.current.value === minFootprints ? last.current.summary : null;
  return { summary: live ?? held, stale: !live && Boolean(held) };
}

export function MinFootprintsControl() {
  const {
    minFootprints, relaxed, autoRelax, hasReads,
  } = useBrowserStore(useShallow(s => ({
    minFootprints: s.minFootprints,
    relaxed: s.minFootprintsRelaxed,
    autoRelax: s.minFootprintsAutoRelax,
    hasReads: s.datasets.some(d => d.data_type === 'bam' || d.data_type === 'bigbed'),
  })));
  const [open, setOpen] = useState(false);
  const boxRef = useRef<HTMLDivElement | null>(null);
  const label = minFootprintsLabel(minFootprints, relaxed);
  const threshold = minFootprintsThreshold(minFootprints);
  const { summary, stale } = useHiddenSummary(minFootprints);
  const badge = hasReads ? hiddenBadgeText(summary) : null;
  const hiding = Boolean(summary && summary.hidden > 0);

  useEffect(() => {
    const onOpen = () => setOpen(true);
    window.addEventListener(MIN_FOOTPRINTS_OPEN_EVENT, onOpen);
    return () => window.removeEventListener(MIN_FOOTPRINTS_OPEN_EVENT, onOpen);
  }, []);
  useEffect(() => {
    if (!open) return;
    const onPointer = (event: PointerEvent) => {
      if (boxRef.current && !boxRef.current.contains(event.target as Node)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setOpen(false); };
    document.addEventListener('pointerdown', onPointer, true);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('pointerdown', onPointer, true);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const title = [
    `${label.value}${label.note ? ` ${label.note}` : ''}: ${label.sentence}`,
    label.relaxed ? (label.relaxed.allReads
      ? `Auto-relax went from the default ${label.relaxed.from} to All reads: no read of ${label.relaxed.label || 'a dataset'} in view had footprint calls.`
      : `Auto-relax lowered the default ${label.relaxed.from} to 0: no read of ${label.relaxed.label || 'a dataset'} in view had ${label.relaxed.from} footprint calls.`) : '',
    hasReads ? hiddenBadgeTitle(summary, threshold) : '',
    'Click to change it.',
  ].filter(Boolean).join(' ');

  return (
    <div ref={boxRef} className="relative inline-flex items-center" {...settingAnchor(MIN_FOOTPRINTS_SETTINGS.minFootprints)}>
      <button
        type="button"
        onClick={() => setOpen(v => !v)}
        aria-haspopup="dialog"
        aria-expanded={open}
        title={title}
        data-testid="min-footprints-chip"
        data-copilot-anchor="min-footprints-input"
        data-default={label.isDefault ? 'true' : 'false'}
        data-relaxed={label.relaxed ? 'true' : 'false'}
        data-all-reads={label.allReads ? 'true' : 'false'}
        className="fb-minfp-chip inline-flex h-[22px] items-center gap-1 whitespace-nowrap rounded border px-1.5 text-[11px]"
      >
        <span className="font-medium" data-testid="min-footprints-chip-value">{label.value}</span>
        {label.note && (
          <span className={label.relaxed ? 'fb-minfp-relaxed' : 'opacity-80'} data-testid="min-footprints-chip-note">{label.note}</span>
        )}
        {badge && (
          <span
            className={`rounded-full px-1.5 text-[10.5px] tabular-nums ${hiding ? 'fb-minfp-badge' : 'fb-minfp-badge-quiet'} ${stale ? 'opacity-60' : ''}`}
            data-testid="min-footprints-badge"
            data-hidden={summary?.hidden ?? 0}
            data-reads={summary?.reads ?? 0}
          >
            {summary && summary.hidden > 0 ? (
              // Below 1536 px: "29 hidden" (the tooltip and the popover say of how many).
              <>{summary.hidden.toLocaleString()}<span className="hidden 2xl:inline"> of {summary.reads.toLocaleString()}</span> hidden</>
            ) : badge}
          </span>
        )}
      </button>
      {open && <MinFootprintsPopover autoRelax={autoRelax} onClose={() => setOpen(false)} summary={summary} />}
    </div>
  );
}

function MinFootprintsPopover({ autoRelax, summary, onClose }: {
  autoRelax: boolean; summary: MinFootprintsHiddenSummary | null; onClose: () => void;
}) {
  const { minFootprints, relaxed, autoRelaxMin } = useBrowserStore(useShallow(s => ({ minFootprints: s.minFootprints, relaxed: s.minFootprintsRelaxed, autoRelaxMin: s.minFootprintsAutoRelaxMin })));
  const store = useBrowserStore.getState;
  const allReads = minFootprints === MIN_FOOTPRINTS_ALL_READS;
  const threshold = minFootprintsThreshold(minFootprints);
  const label = minFootprintsLabel(minFootprints, relaxed);
  const [draft, setDraft] = useState(String(threshold));
  useEffect(() => { setDraft(String(threshold)); }, [threshold]);
  const commit = (text: string) => {
    const n = parseInt(text, 10);
    const next = Number.isFinite(n) ? Math.max(0, n) : 0;
    if (next !== minFootprints) store().setMinFootprints(next);
    setDraft(String(next));
  };
  // A threshold typed and left (a click on the reads closes this before the field blurs) is applied; Escape drops it.
  const pending = useRef<string | null>(null);
  useEffect(() => () => {
    const text = pending.current;
    if (text == null) return;
    const n = parseInt(text, 10);
    const s = useBrowserStore.getState();
    if (Number.isFinite(n) && s.minFootprints !== MIN_FOOTPRINTS_ALL_READS && Math.max(0, n) !== s.minFootprints) s.setMinFootprints(Math.max(0, n));
  }, []);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') pending.current = null; };
    document.addEventListener('keydown', onKey, true);
    return () => document.removeEventListener('keydown', onKey, true);
  }, []);
  // Never off the window's right edge (a narrow window, the chip near the end of the row).
  // As the toolbar's dropdowns (utils/clampedShift): in its own zoomed px, placed again on a resize (audit 63 C-30).
  const popRef = useRef<HTMLDivElement | null>(null);
  const shift = useClampedShift(popRef);
  return (
    <div
      ref={popRef}
      style={shift ? { transform: `translateX(${shift}px)` } : undefined}
      role="dialog"
      aria-label="Min footprints"
      data-testid="min-footprints-popover"
      className="absolute left-0 top-full z-[95] mt-1 w-[22rem] whitespace-normal text-left font-normal max-w-[calc(100vw-2rem)] space-y-2 rounded-fb-lg border border-line bg-white p-3 text-[12px] text-gray-700 shadow-dropdown dark:border-white/10 dark:bg-dark-surface dark:text-gray-200 dark:shadow-dropdown-dark"
    >
      <div className="flex items-center justify-between">
        <span className="text-[13px] font-semibold">Min footprints</span>
        <button type="button" onClick={onClose} aria-label="Close" className="rounded px-1 text-ink-muted hover:bg-gray-100 dark:hover:bg-white/10">×</button>
      </div>
      <p className="leading-snug text-gray-600 dark:text-gray-300" data-testid="min-footprints-help">{MIN_FOOTPRINTS_HELP}</p>
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex items-center gap-1.5">
          <span>Hide reads with fewer than</span>
          <input
            data-testid="min-footprints-input"
            type="number"
            min={0}
            value={allReads ? '0' : draft}
            disabled={allReads}
            onChange={e => { setDraft(e.target.value); pending.current = e.target.value; }}
            onBlur={e => { pending.current = null; commit(e.target.value); }}
            onKeyDown={e => { if (e.key === 'Enter') { pending.current = null; commit((e.target as HTMLInputElement).value); } }}
            className="input-tool w-16 text-xs disabled:opacity-50"
            aria-label="Min footprints per read"
          />
          <span>footprint calls</span>
        </label>
      </div>
      <div className="flex flex-wrap items-center gap-2 text-[11.5px]">
        <span className="text-gray-500 dark:text-gray-400" data-testid="min-footprints-default">Default: {DEFAULT_MIN_FOOTPRINTS}</span>
        <button
          type="button"
          data-testid="min-footprints-reset"
          disabled={label.isDefault}
          onClick={() => store().resetMinFootprints()}
          className="rounded border border-line px-1.5 py-0.5 hover:bg-gray-50 disabled:opacity-50 dark:border-white/15 dark:hover:bg-white/10"
          title={`Back to the default, ${DEFAULT_MIN_FOOTPRINTS}`}
        >
          Reset to default
        </button>
      </div>
      <label className="flex items-start gap-1.5" title={MIN_FOOTPRINTS_ALL_READS_TOOLTIP} data-testid="min-footprints-all-reads">
        <input
          type="checkbox"
          className="mt-0.5 rounded"
          checked={allReads}
          onChange={e => (e.target.checked ? store().setMinFootprints(MIN_FOOTPRINTS_ALL_READS) : store().leaveAllReadsMinFootprints())}
        />
        <span>{MIN_FOOTPRINTS_ALL_READS_LABEL}</span>
      </label>
      <label className="flex items-start gap-1.5" data-testid="min-footprints-auto-relax"
        title="Short reads and amplicons rarely carry the default's footprint calls: where it would hide every read of a dataset in view, it is lowered to 0 once and the toolbar says so.">
        <input type="checkbox" className="mt-0.5 rounded" checked={autoRelax} onChange={e => store().setMinFootprintsAutoRelax(e.target.checked)} />
        <span>Auto-relax: lower the default to 0 where it would hide every read in view (to All reads where no read has footprint calls)</span>
      </label>
      {/* The auto-relax cutoff (owner decision 5, 3.1.4): how many reads the untouched default must hide, in every read
          panel in view, before it relaxes itself. 0: never. */}
      <label className="flex items-center gap-1.5 pl-5" data-testid="min-footprints-auto-relax-min"
        title="When the untouched Min footprints default hides every read of every read panel in view, and at least this many, it relaxes (to 0, or to All reads for uncalled data). 0: never relax automatically.">
        <span>Relax the default when it hides at least</span>
        <input data-testid="min-footprints-auto-relax-input" type="number" min={0} value={autoRelaxMin} disabled={!autoRelax}
          onChange={e => store().setMinFootprintsAutoRelaxMin(parseInt(e.target.value) || 0)} className="input-tool w-14 text-xs" />
        <span className="text-gray-500 dark:text-gray-400">reads (0: never)</span>
      </label>
      {label.relaxed && (
        <div className="fb-minfp-relaxed-note rounded px-2 py-1 text-[11.5px]" data-testid="min-footprints-relaxed-note">
          {label.relaxed.allReads
            ? <>Auto-relaxed: no read of {label.relaxed.label || 'a dataset'} in view had footprint calls, so every read is shown, including uncalled reads.</>
            : <>Auto-relaxed: no read of {label.relaxed.label || 'a dataset'} in view had {label.relaxed.from} footprint calls, so the default was lowered to 0.</>}
        </div>
      )}
      <div className="text-[11.5px] text-gray-500 dark:text-gray-400" data-testid="min-footprints-popover-count">
        {summary
          ? summary.hidden > 0
            ? `In view: ${summary.hidden.toLocaleString()} of ${summary.reads.toLocaleString()} reads hidden (${summary.uncalled.toLocaleString()} without calls${threshold > 0 ? `, ${summary.fewer.toLocaleString()} with fewer than ${threshold}` : ''}).`
            : `In view: none of ${summary.reads.toLocaleString()} reads hidden.`
          : 'In view: counted once the reads load.'}
      </div>
    </div>
  );
}
