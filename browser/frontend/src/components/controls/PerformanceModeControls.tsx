import { useEffect, useRef, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import {
  usePerformanceStore,
  type PerformanceCustomOverrides,
  type PerformanceInfo,
} from '../../stores/performanceStore';
import {
  PERFORMANCE_MODE_LABELS,
  performanceModeTitle,
  type PerformanceMode,
} from '../../utils/performanceProfile';
import { isPublicServerPage } from '../../utils/publicServerFlag';
import { isSandboxPage } from '../../utils/sandbox';
import { Check, Refresh, Sliders } from '../ui/Icons';

const MIB = 1024 ** 2;
const mibOf = (bytes: number) => Math.max(0, Math.round(bytes / MIB));

const MODE_SHORT_LABELS: Record<PerformanceMode, string> = {
  auto: 'Auto',
  low: 'Low',
  standard: 'Standard',
  high: 'High',
  custom: 'Custom',
};

const MODE_DESCRIPTIONS: Record<'low' | 'standard' | 'high', string> = {
  low: 'Smaller caches, sampled reads & capped analyses (2k reads), 1× canvases, no prefetch.',
  standard: 'Balanced caches, sampled display, full analysis working sets & parallel decode.',
  high: 'Large caches & 20× pan prefetch, max decode/BAM threads, 5k All-reads display cap.',
};

function draftFromInfo(info: PerformanceInfo): Required<PerformanceCustomOverrides> {
  const totalCacheMib = info.cache_budget_mib
    ?? Math.max(256, Math.round(Object.values(info.caches).reduce((s, c) => s + c.budget_bytes, 0) / MIB));
  return {
    sample_target: info.custom?.sample_target ?? info.sample_target,
    max_working_reads: info.custom?.max_working_reads ?? info.max_working_reads,
    decode_workers: info.custom?.decode_workers ?? info.decode_workers,
    workers: info.custom?.workers ?? info.workers,
    numeric_threads: info.custom?.numeric_threads ?? info.numeric_threads,
    bam_threads: info.custom?.bam_threads ?? info.bam_threads ?? 4,
    prefetch_multiplier: info.custom?.prefetch_multiplier ?? info.prefetch_multiplier,
    cache_budget_mib: info.custom?.cache_budget_mib ?? totalCacheMib,
    client_cohort_mib: info.custom?.client_cohort_mib ?? Math.max(64, mibOf(info.client_cohort_bytes)),
    all_reads_display_cap: info.custom?.all_reads_display_cap ?? info.all_reads_display_cap ?? 2000,
    molecule_memory_mib: info.custom?.molecule_memory_mib ?? mibOf(info.molecule_memory_bytes ?? 64 * MIB),
  };
}

function presetDraft(preset: 'low' | 'standard' | 'high', cores: number, ramGib: number): Required<PerformanceCustomOverrides> {
  const c = Math.max(1, cores);
  if (preset === 'low') {
    return {
      sample_target: 1000,
      max_working_reads: 2000,
      decode_workers: 1,
      workers: 1,
      numeric_threads: 1,
      bam_threads: 1,
      prefetch_multiplier: 1,
      cache_budget_mib: 384,
      client_cohort_mib: 128,
      all_reads_display_cap: 1000,
      molecule_memory_mib: 0,
    };
  }
  if (preset === 'high') {
    const scale = Math.max(1, Math.min(4, Math.floor(ramGib / 16) || 1));
    return {
      sample_target: 4000,
      max_working_reads: 0,
      decode_workers: Math.min(ramGib >= 64 ? 8 : 4, c),
      workers: Math.min(4, c),
      numeric_threads: Math.min(8, c),
      bam_threads: Math.min(8, c),
      prefetch_multiplier: 20,
      cache_budget_mib: Math.min(32768, 3072 * scale),
      client_cohort_mib: Math.min(8192, Math.max(3072, 2048 * scale)),
      all_reads_display_cap: 5000,
      molecule_memory_mib: 192,
    };
  }
  return {
    sample_target: 4000,
    max_working_reads: 0,
    decode_workers: 1,
    workers: Math.min(2, c),
    numeric_threads: Math.min(4, c),
    bam_threads: Math.min(4, c),
    prefetch_multiplier: 10,
    cache_budget_mib: 4096,
    client_cohort_mib: 2048,
    all_reads_display_cap: 2000,
    molecule_memory_mib: 64,
  };
}

export function PerformanceCustomForm({
  info,
  busy,
  onApply,
  compact = false,
}: {
  info: PerformanceInfo;
  busy: boolean;
  onApply: (custom: PerformanceCustomOverrides) => Promise<void> | void;
  compact?: boolean;
}) {
  const [draft, setDraft] = useState<Required<PerformanceCustomOverrides>>(() => draftFromInfo(info));
  useEffect(() => {
    setDraft(draftFromInfo(info));
  }, [
    info.mode,
    info.effective,
    info.sample_target,
    info.max_working_reads,
    info.decode_workers,
    info.workers,
    info.bam_threads,
    info.prefetch_multiplier,
    info.cache_budget_mib,
    info.client_cohort_bytes,
    info.all_reads_display_cap,
    info.molecule_memory_bytes,
  ]);

  const cores = Math.max(1, info.hardware.cores || 1);
  const ramGib = Math.max(1, Math.round(info.hardware.total_memory_bytes / 1024 ** 3));

  const setNum = (key: keyof Required<PerformanceCustomOverrides>, raw: string) => {
    const parsed = Number.parseInt(raw, 10);
    setDraft(prev => ({ ...prev, [key]: Number.isFinite(parsed) ? parsed : 0 }));
  };

  const rowCls = 'flex items-center justify-between gap-2';
  const inputCls = 'input-tool w-20 px-1.5 py-0.5 text-right text-[11px] tabular-nums';

  return (
    <div
      className={`space-y-2 rounded border border-line bg-gray-50 p-2 text-[11px] dark:border-white/10 dark:bg-gray-900/70 ${compact ? '' : 'mt-1.5'}`}
      data-testid="performance-custom-controls"
    >
      <div className="flex items-center justify-between gap-1 text-[10px] text-ink-secondary">
        <span>Start from:</span>
        <div className="flex items-center gap-1">
          {(['low', 'standard', 'high'] as const).map(p => (
            <button
              key={p}
              type="button"
              disabled={busy}
              onClick={() => setDraft(presetDraft(p, cores, ramGib))}
              className="rounded border border-line/70 px-1.5 py-0.5 text-[10px] hover:bg-black/5 dark:border-white/15 dark:hover:bg-white/10"
            >
              {MODE_SHORT_LABELS[p]}
            </button>
          ))}
        </div>
      </div>

      <div className="space-y-1.5">
        <label className={rowCls} title="Reads targeted per sampled display window (500–50,000)">
          <span className="text-ink-secondary">Display target reads</span>
          <input
            type="number" min={500} max={50000} step={500}
            aria-label="Display target reads"
            data-testid="custom-sample-target"
            className={inputCls}
            value={draft.sample_target}
            onChange={e => setNum('sample_target', e.target.value)}
          />
        </label>

        <label className={rowCls} title="Max reads per analysis working set (0 = all reads, up to 100,000)">
          <span className="text-ink-secondary">Analysis cap (0 = all)</span>
          <input
            type="number" min={0} max={100000} step={1000}
            aria-label="Analysis read cap"
            data-testid="custom-max-working-reads"
            className={inputCls}
            value={draft.max_working_reads}
            onChange={e => setNum('max_working_reads', e.target.value)}
          />
        </label>

        <label className={rowCls} title="Max reads drawn in All display mode (500–10,000)">
          <span className="text-ink-secondary">All-reads display cap</span>
          <input
            type="number" min={500} max={10000} step={500}
            aria-label="All-reads display cap"
            data-testid="custom-all-reads-cap"
            className={inputCls}
            value={draft.all_reads_display_cap}
            onChange={e => setNum('all_reads_display_cap', e.target.value)}
          />
        </label>

        <label className={rowCls} title={`Parallel BAM decode worker processes (1–${Math.min(16, cores)})`}>
          <span className="text-ink-secondary">Decode workers</span>
          <input
            type="number" min={1} max={Math.min(16, cores)} step={1}
            aria-label="Decode workers"
            data-testid="custom-decode-workers"
            className={inputCls}
            value={draft.decode_workers}
            onChange={e => setNum('decode_workers', e.target.value)}
          />
        </label>

        <label className={rowCls} title={`HTSlib BAM decompression threads (1–${Math.min(8, cores)})`}>
          <span className="text-ink-secondary">BAM threads</span>
          <input
            type="number" min={1} max={Math.min(8, cores)} step={1}
            aria-label="BAM threads"
            data-testid="custom-bam-threads"
            className={inputCls}
            value={draft.bam_threads}
            onChange={e => setNum('bam_threads', e.target.value)}
          />
        </label>

        <label className={rowCls} title="Pan prefetch window span multiplier (1 = off, up to 30×)">
          <span className="text-ink-secondary">Pan prefetch span (×)</span>
          <input
            type="number" min={1} max={30} step={1}
            aria-label="Pan prefetch span"
            data-testid="custom-prefetch-multiplier"
            className={inputCls}
            value={draft.prefetch_multiplier}
            onChange={e => setNum('prefetch_multiplier', e.target.value)}
          />
        </label>

        <label className={rowCls} title="Total server cache memory budget in MiB (256–32,768)">
          <span className="text-ink-secondary">Server cache (MiB)</span>
          <input
            type="number" min={256} max={32768} step={256}
            aria-label="Server cache MiB"
            data-testid="custom-cache-budget"
            className={inputCls}
            value={draft.cache_budget_mib}
            onChange={e => setNum('cache_budget_mib', e.target.value)}
          />
        </label>

        <label className={rowCls} title="In-RAM molecule buffer per worker before disk spooling in MiB (0–512)">
          <span className="text-ink-secondary">Molecule RAM buf (MiB)</span>
          <input
            type="number" min={0} max={512} step={32}
            aria-label="Molecule RAM buffer MiB"
            data-testid="custom-molecule-memory"
            className={inputCls}
            value={draft.molecule_memory_mib}
            onChange={e => setNum('molecule_memory_mib', e.target.value)}
          />
        </label>
      </div>

      <button
        type="button"
        disabled={busy}
        onClick={() => void onApply(draft)}
        data-testid="performance-custom-apply"
        className="fb-btn-primary w-full justify-center py-1 text-[11px]"
      >
        {busy ? 'Applying…' : 'Apply custom settings'}
      </button>
    </div>
  );
}

/** Compact top-toolbar pill for viewing and switching Performance Modes in 1 click. */
export function PerformanceModeButton() {
  const [open, setOpen] = useState(false);
  const [showCustom, setShowCustom] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const { info, busy, error, setMode, releaseCaches, refresh } = usePerformanceStore(
    useShallow(s => ({
      info: s.info,
      busy: s.busy,
      error: s.error,
      setMode: s.setMode,
      releaseCaches: s.releaseCaches,
      refresh: s.refresh,
    })),
  );

  useEffect(() => {
    if (!open) return;
    void refresh();
    const onPointer = (e: PointerEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('pointerdown', onPointer, true);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('pointerdown', onPointer, true);
      document.removeEventListener('keydown', onKey);
    };
  }, [open, refresh]);

  if (isSandboxPage() || isPublicServerPage() || !info) return null;

  const badgeTone = info.mode === 'custom'
    ? 'text-violet-700 bg-violet-500/10 border-violet-400/40 dark:text-violet-300'
    : info.effective === 'low'
      ? 'text-amber-700 bg-amber-500/10 border-amber-400/40 dark:text-amber-300'
      : info.effective === 'high'
        ? 'text-emerald-700 bg-emerald-500/10 border-emerald-400/40 dark:text-emerald-300'
        : 'text-gray-600 bg-black/[0.03] border-line/70 dark:text-gray-300 dark:bg-white/[0.04] dark:border-white/15';

  const pillText = info.mode === 'custom'
    ? 'Custom'
    : info.mode === 'auto'
      ? MODE_SHORT_LABELS[info.effective]
      : MODE_SHORT_LABELS[info.mode];

  const totalRetainedMib = mibOf(Object.values(info.caches).reduce((s, c) => s + c.retained_bytes, 0));
  const totalBudgetMib = info.cache_budget_mib ?? mibOf(Object.values(info.caches).reduce((s, c) => s + c.budget_bytes, 0));

  const pickMode = async (mode: PerformanceMode) => {
    if (mode === 'custom') {
      setShowCustom(true);
      if (info.mode !== 'custom') {
        await setMode('custom', draftFromInfo(info));
      }
      return;
    }
    setShowCustom(false);
    await setMode(mode);
  };

  return (
    <div ref={rootRef} className="relative">
      <button
        type="button"
        onClick={() => {
          setOpen(v => {
            const next = !v;
            if (next) setShowCustom(info.mode === 'custom');
            return next;
          });
        }}
        className={`flex h-[26px] items-center gap-1 rounded border px-1.5 text-[11px] font-medium transition-colors hover:brightness-95 dark:hover:brightness-110 ${badgeTone}`}
        title={`${performanceModeTitle()} Server cache: ${totalRetainedMib.toLocaleString()} / ${totalBudgetMib.toLocaleString()} MiB. Click to switch or customize.`}
        aria-label="Performance mode"
        aria-haspopup="dialog"
        aria-expanded={open}
        data-testid="toolbar-performance-button"
      >
        <Sliders size={12} aria-hidden="true" />
        <span className="hidden md:inline">{pillText}</span>
      </button>

      {open && (
        <div
          role="dialog"
          aria-label="Performance mode"
          data-testid="toolbar-performance-popover"
          className="absolute right-0 top-full z-[90] mt-1 w-72 rounded-fb-lg border border-line bg-white p-2.5 text-xs text-gray-900 shadow-dropdown dark:border-white/10 dark:bg-dark-surface dark:text-gray-100 dark:shadow-dropdown-dark"
        >
          <div className="mb-1.5 flex items-center justify-between">
            <span className="font-semibold text-ink">Performance mode</span>
            <span className="text-[10px] text-ink-secondary">
              {Math.round(info.hardware.total_memory_bytes / 1024 ** 3)} GiB · {info.hardware.cores} cores
            </span>
          </div>

          <div className="grid grid-cols-2 gap-1" role="radiogroup" aria-label="Performance presets">
            {(['auto', 'low', 'standard', 'high', 'custom'] as const).map(mode => {
              const active = info.mode === mode;
              return (
                <button
                  key={mode}
                  type="button"
                  role="radio"
                  aria-checked={active}
                  disabled={busy}
                  onClick={() => void pickMode(mode)}
                  data-testid={`toolbar-perf-option-${mode}`}
                  className={`flex items-center justify-between rounded border px-2 py-1 text-left text-[11px] transition-colors ${
                    mode === 'custom' ? 'col-span-2' : ''
                  } ${
                    active
                      ? 'border-brand-500 bg-brand-500/10 font-medium text-brand-700 dark:text-brand-300'
                      : 'border-line/70 text-ink hover:bg-black/5 dark:border-white/10 dark:hover:bg-white/5'
                  }`}
                >
                  <span>
                    {PERFORMANCE_MODE_LABELS[mode]}
                    {mode === 'auto' && info.mode === 'auto' ? ` (${MODE_SHORT_LABELS[info.effective]})` : ''}
                  </span>
                  {active && <Check size={12} aria-hidden="true" />}
                </button>
              );
            })}
          </div>

          <div className="mt-1.5 text-[11px] text-ink-secondary" data-testid="toolbar-perf-summary">
            {MODE_DESCRIPTIONS[info.effective]}
          </div>

          <div className="mt-1.5 flex flex-wrap items-center justify-between gap-1 border-t border-line/60 pt-1.5 text-[10px] text-ink-secondary dark:border-white/10">
            <span>
              {info.decode_workers} dec · {info.bam_threads ?? 4} BAM · {info.prefetch_multiplier}× pan
            </span>
            <span>
              Cache {totalRetainedMib.toLocaleString()}/{totalBudgetMib.toLocaleString()} MiB
            </span>
          </div>

          {(showCustom || info.mode === 'custom') && (
            <PerformanceCustomForm
              info={info}
              busy={busy}
              compact
              onApply={custom => setMode('custom', custom)}
            />
          )}

          {error && (
            <div className="mt-1.5 rounded bg-rose-500/10 px-2 py-1 text-[11px] text-rose-700 dark:text-rose-300">
              {error}
            </div>
          )}

          <div className="mt-2 flex items-center justify-between gap-2 border-t border-line/60 pt-1.5 dark:border-white/10">
            <button
              type="button"
              disabled={busy}
              onClick={() => void releaseCaches()}
              data-testid="toolbar-release-caches"
              className="flex items-center gap-1 rounded border border-line/70 px-2 py-0.5 text-[11px] text-ink-secondary hover:bg-black/5 hover:text-ink dark:border-white/15 dark:hover:bg-white/10"
              title="Free cached read regions and working sets without losing your open datasets or analysis results"
            >
              <Refresh size={11} aria-hidden="true" />
              Release caches
            </button>
            {info.mode !== 'custom' && (
              <button
                type="button"
                onClick={() => setShowCustom(v => !v)}
                className="text-[11px] text-brand-600 hover:underline dark:text-brand-400"
              >
                {showCustom ? 'Hide custom' : 'Customize…'}
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
