/**
 * What Min footprints hides in view, over every read panel: the toolbar's Filter group says it at a glance
 * ("Min footprints 5 (default) · 29 of 3,202 hidden"). The counts are the server's (signal_counts on each
 * panel's read payload): exact for the view, before display sampling.
 */
import type { SignalCounts } from './signalFilters';
import {
  DEFAULT_MIN_FOOTPRINTS, MIN_FOOTPRINTS_ALL_READS, minFootprintsRelaxedApplies, minFootprintsThreshold,
  type MinFootprintsRelaxed,
} from '../stores/uiSlice';

/** Open the toolbar's Min footprints setting (from the sidebar pointer, a read panel's notice, Copilot). */
export const MIN_FOOTPRINTS_OPEN_EVENT = 'fiberbrowser:open-min-footprints';

export function openMinFootprintsSetting(source = 'unknown'): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(MIN_FOOTPRINTS_OPEN_EVENT, { detail: { source } }));
}

export interface MinFootprintsHiddenSummary {
  /** Reads in view the filter could hide (signal-kept, after duplicates and QC-fail): the denominator. */
  reads: number;
  /** Hidden by Min footprints: uncalled plus fewer-than-threshold. */
  hidden: number;
  uncalled: number;
  fewer: number;
  /** Datasets counted (each view of a dataset once, however many panels show it). */
  datasets: number;
}

type CountsEntry = { datasetId: string; locus: string; counts: SignalCounts };

/** One view of one dataset: split, strand and haplotype panels show the same reads in view, counted once. */
export function countsViewKey(entry: Pick<CountsEntry, 'datasetId' | 'locus'>): string {
  const parts = String(entry.locus || '').split('|');
  // makeDataViewportKey: chrom|start|end|dataset|linkedSession|linkedRegion|strand[|hap:…]
  return [entry.datasetId, ...parts.slice(0, 3), parts[4] ?? '', parts[5] ?? ''].join('|');
}

/** Reads Min footprints hid in one payload's counts. */
export function hiddenByMinFootprints(counts: SignalCounts): { uncalled: number; fewer: number } {
  return { uncalled: Math.max(0, counts.uncalled_hidden ?? 0), fewer: Math.max(0, counts.min_footprints_hidden ?? 0) };
}

/** Sum over the panels' counts (null: no panel has counts yet, e.g. BigBed data or still loading). */
export function summarizeMinFootprintsHidden(entries: Record<string, CountsEntry | undefined | null>): MinFootprintsHiddenSummary | null {
  const seen = new Set<string>();
  let reads = 0; let uncalled = 0; let fewer = 0;
  for (const entry of Object.values(entries)) {
    if (!entry?.counts) continue;
    const key = countsViewKey(entry);
    if (seen.has(key)) continue;
    seen.add(key);
    const h = hiddenByMinFootprints(entry.counts);
    uncalled += h.uncalled;
    fewer += h.fewer;
    reads += Math.max(0, entry.counts.kept ?? entry.counts.total ?? 0);
  }
  if (!seen.size) return null;
  return { reads, hidden: uncalled + fewer, uncalled, fewer, datasets: seen.size };
}

export interface MinFootprintsLabel {
  /** "Min footprints 5", "All reads", "Min footprints 0". */
  value: string;
  /** "(default)", "(auto-relaxed from 5)", or ''. */
  note: string;
  isDefault: boolean;
  allReads: boolean;
  relaxed: MinFootprintsRelaxed | null;
  /** A plain sentence for the tooltip and the Python summary. */
  sentence: string;
}

/** The control's wording for a Min footprints value. */
export function minFootprintsLabel(minFootprints: number, relaxed: MinFootprintsRelaxed | null): MinFootprintsLabel {
  const allReads = minFootprints === MIN_FOOTPRINTS_ALL_READS;
  const threshold = minFootprintsThreshold(minFootprints);
  const isDefault = !allReads && threshold === DEFAULT_MIN_FOOTPRINTS;
  const relax = minFootprintsRelaxedApplies(relaxed, minFootprints) ? relaxed : null;
  if (allReads) {
    return { value: 'All reads', note: relax ? 'incl. uncalled (auto: no footprint calls in this file)' : 'incl. uncalled', isDefault: false, allReads,
      relaxed: relax, sentence: 'Every read is shown, including reads without footprint calls.' };
  }
  const note = isDefault ? '(default)' : relax ? `(auto-relaxed from ${relax.from})` : '';
  const sentence = threshold > 0
    ? `Reads with fewer than ${threshold} footprint calls, and reads without footprint calls, are hidden.`
    : 'Reads without footprint calls are hidden; every read with a footprint call is shown.';
  return { value: `Min footprints ${threshold}`, note, isDefault, allReads, relaxed: relax, sentence };
}

/** "29 of 3,202 hidden" (reads; the tooltip says it in full; null: nothing to say). */
export function hiddenBadgeText(summary: MinFootprintsHiddenSummary | null): string | null {
  if (!summary) return null;
  if (summary.hidden <= 0) return 'none hidden';
  return `${summary.hidden.toLocaleString()} of ${summary.reads.toLocaleString()} hidden`;
}

/** The badge's tooltip: the hidden reads by reason. */
export function hiddenBadgeTitle(summary: MinFootprintsHiddenSummary | null, threshold: number): string {
  if (!summary) return 'Counting the reads in view…';
  const parts = [
    `${summary.uncalled.toLocaleString()} without footprint calls`,
    threshold > 0 ? `${summary.fewer.toLocaleString()} with fewer than ${threshold} footprint calls` : '',
  ].filter(Boolean);
  const scope = summary.datasets > 1 ? ` across ${summary.datasets} datasets` : '';
  return `Hidden in view${scope}: ${parts.join(', ')}. Counted over all ${summary.reads.toLocaleString()} reads in view, before display sampling.`;
}
