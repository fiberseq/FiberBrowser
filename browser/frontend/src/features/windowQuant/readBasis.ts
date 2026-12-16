import { DEFAULT_MAX_TERMINAL_GAP, maxTerminalGapOf } from '../../utils/readPolicyKey';
/**
 * The read filters Quantify applies: the read track's own (Min footprints, with its auto-relax and "All reads,
 * including uncalled"; spanning reads only; duplicates and QC-fail; Min footprint quality), so its numbers come from
 * the reads the panel shows. Sent with every read request Quantify makes (sources.ts compactReads), and said in one
 * plain line on the card ("4,560 reads (Min footprints 5)").
 */
import { MIN_FOOTPRINTS_ALL_READS, minFootprintsHidesUncalled, minFootprintsThreshold } from '../../stores/uiSlice';
import { isBamBacked } from '../../utils/datasetKinds';
import { useReadActionsStore } from '../../stores/readActionsStore';

/** The reads hidden with Hide read in any of these panels (of one dataset). A fresh sample does not know which panel
 *  of a split dataset holds a read, so a read hidden in one of them is left out (never quantified while hidden; the
 *  panels' own pools, the default read source, count each panel's reads exactly). */
export function hiddenReadIds(panelKeys: string[]): Set<string> {
  const all = useReadActionsStore.getState().excludedReadIds;
  const out = new Set<string>();
  for (const k of panelKeys) for (const id of all[k] ?? []) out.add(id);
  return out;
}

/** The reads hidden in every one of these panels (audit 63 B-H9): a dataset's reads are the union of what each of its
 *  panels keeps, so a read hidden in one panel but shown in another stays. */
export function hiddenInEveryPanel(panelKeys: string[]): Set<string> {
  const per = panelKeys.map(k => hiddenReadIds([k]));
  return new Set(per.length ? [...per[0]].filter(id => per.every(h => h.has(id))) : []);
}

/** A key for the hidden reads of these panels (Quantify reloads when one is hidden or shown again). */
export function hiddenReadsKey(panelKeys: string[]): string {
  const all = useReadActionsStore.getState().excludedReadIds;
  let h = 2166136261;
  for (const k of panelKeys) for (const id of [k, ...[...(all[k] ?? [])].sort()]) {
    for (let i = 0; i < id.length; i++) { h ^= id.charCodeAt(i); h = Math.imul(h, 16777619) >>> 0; }
    h ^= 0x7c; h = Math.imul(h, 16777619) >>> 0;
  }
  return h.toString(36);
}

export interface QuantReadFilters {
  /** The store's Min footprints: a threshold (0 = every called read) or -1 ("All reads, including uncalled"). */
  minFootprints: number;
  spanningOnly: boolean;
  showDuplicateReads: boolean;
  showQcFailReads: boolean;
  minFpQuality: number;
  /** Hide terminal gaps' Max gap (bp; 0: Hide terminal gaps off; readPolicyKey maxTerminalGapOf). */
  maxTerminalGap?: number;
}

type FilterState = Partial<QuantReadFilters> & { datasets?: ReadonlyArray<{ id: string }>;
  hideTerminalGaps?: boolean; terminalGapThreshold?: number };

export function quantReadFilters(s: FilterState): QuantReadFilters {
  return {
    minFootprints: Number.isFinite(s.minFootprints) ? Math.round(s.minFootprints as number) : 0,
    spanningOnly: !!s.spanningOnly, showDuplicateReads: !!s.showDuplicateReads, showQcFailReads: !!s.showQcFailReads,
    minFpQuality: Math.max(0, Math.round(Number(s.minFpQuality) || 0)),
    maxTerminalGap: maxTerminalGapOf(s),
  };
}

const gapOf = (f: QuantReadFilters): number => f.maxTerminalGap ?? DEFAULT_MAX_TERMINAL_GAP;

/** A key for request caches: a filter change reloads the reads. */
export const readFiltersKey = (f: QuantReadFilters): string =>
  [f.minFootprints, +f.spanningOnly, +f.showDuplicateReads, +f.showQcFailReads, f.minFpQuality,
    ...(gapOf(f) !== DEFAULT_MAX_TERMINAL_GAP ? [`gap${gapOf(f)}`] : [])].join(',');

/** The read track's filter parameters on a /api/reads/compact request (useReadTrackData). */
export function applyReadFilters(params: URLSearchParams, f: QuantReadFilters, dataset?: Parameters<typeof isBamBacked>[0] | null): URLSearchParams {
  const threshold = minFootprintsThreshold(f.minFootprints);
  if (threshold > 0) params.set('min_footprints', String(threshold));
  params.set('hide_uncalled', String(minFootprintsHidesUncalled(f.minFootprints)));
  params.set('spanning', String(f.spanningOnly));
  params.set('include_duplicates', String(f.showDuplicateReads));
  params.set('include_qcfail', String(f.showQcFailReads));
  if (f.minFpQuality > 0 && (!dataset || isBamBacked(dataset))) params.set('min_fp_quality', String(f.minFpQuality));
  // The terminal-gap rule, whatever geometry the request draws (hide_terminal_gaps=false).
  params.set('max_terminal_gap', String(gapOf(f)));
  return params;
}

/** The filters in words: "Min footprints 5", "Min footprints off", "all reads, including uncalled", plus the others set. */
export function readFiltersText(f: QuantReadFilters): string {
  const parts = [f.minFootprints === MIN_FOOTPRINTS_ALL_READS ? 'all reads, including uncalled'
    : f.minFootprints > 0 ? `Min footprints ${f.minFootprints}` : 'Min footprints off'];
  if (f.spanningOnly) parts.push('spanning reads only');
  if (f.minFpQuality > 0) parts.push(`min footprint quality ${f.minFpQuality}`);
  if (f.showDuplicateReads) parts.push('duplicates shown');
  if (f.showQcFailReads) parts.push('QC-fail shown');
  if (gapOf(f) !== DEFAULT_MAX_TERMINAL_GAP) parts.push(gapOf(f) > 0 ? `Max gap ${gapOf(f)} bp` : 'terminal gaps kept');
  return parts.join(', ');
}

/** Sources whose reads come from a run of their own (Find classes, a scan, the Nucleosomes panel): they hold the reads
 *  that run read, under the Min footprints it ran with (a FiberHMM scan without the filter reads every record), and
 *  the card says so. */
/** The family sources: their shares follow the current reads unless QuantSpec.familyReads is 'run'. */
export const FAMILY_SOURCES = new Set(['fp-families', 'nfr-families', 'nuc-geometries']);   // every familyReads kind (Codex r3 L3)
export const UNFILTERED_SOURCE_WORDS: Record<string, string> = {
  'fp-families': 'footprint families', 'nfr-families': 'NFR families', 'nuc-geometries': 'nucleosome geometries', 'nuc-regularity': 'the regularity score',
};

/** The card's read basis: "4,560 reads (Min footprints 5)", and which picked sources the filters don't reach. */
export function readBasisText(sampled: Record<string, { used: number }>, f: QuantReadFilters, unfilteredSources: string[] = []): string {
  const n = Object.values(sampled).reduce((a, s) => a + (s.used || 0), 0);
  const base = `${n.toLocaleString('en-US')} read${n === 1 ? '' : 's'} (${readFiltersText(f)})`;
  const words = [...new Set(unfilteredSources.map(s => UNFILTERED_SOURCE_WORDS[s] ?? s))];
  return words.length ? `${base}; ${words.join(', ')}: the reads of their own run` : base;
}
