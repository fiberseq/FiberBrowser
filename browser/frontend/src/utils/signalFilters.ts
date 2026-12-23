/** Whole-alignment evidence supplied by the BAM producer. */
export interface SignalEvidence {
  status: 'background' | 'detectable' | 'unclassified' | 'unscored' | 'unknown';
  reason?: string | null;
  schema?: number;
  assay?: string | null;
  enzyme?: string | null;
  platform?: string | null;
  model_id?: string | null;
  method?: string | null;
  calibration_status?: string | null;
  quality_policy?: string | null;
  opportunity_definition?: string | null;
  p_signal: number | null;
  background_p: number | null;
  opportunities: number | null;
  structure: { status: 'supported' | 'not_detected' | 'unclassified' | 'unscored';
    reason?: string | null; method?: string | null; score: number | null; p_value: number | null };
}

export interface SignalFilters {
  hideBackground: boolean;
  excludeUnscored: boolean;
  requireDetectable: boolean;
  requireStructure: boolean;
}
export const DEFAULT_SIGNAL_FILTERS: SignalFilters = {
  hideBackground: false, excludeUnscored: false, requireDetectable: false, requireStructure: false,
};
/** Older sessions and malformed settings start with every signal gate off. */
export function normalizeSignalFilters(value: unknown): SignalFilters {
  const raw = value && typeof value === 'object' ? value as Partial<SignalFilters> : {};
  return { hideBackground: raw.hideBackground === true, excludeUnscored: raw.excludeUnscored === true,
    requireDetectable: raw.requireDetectable === true, requireStructure: raw.requireStructure === true };
}
export interface SignalCounts {
  total: number; kept: number; hidden: number;
  background: number; detectable: number; unclassified: number; unscored: number; unknown: number;
  structure_scored: number;
  duplicate_hidden?: number; qcfail_hidden?: number; chimera_hidden?: number;
  /** Reads without footprint calls in view, and how many Min footprints hid as uncalled. */
  uncalled?: number; uncalled_hidden?: number;
  /** Min footprints' threshold, and the reads in view it hid for fewer footprint calls. */
  min_footprints?: number; min_footprints_hidden?: number; few_footprints?: number;
  /** Alignment extents [start, end) of the uncalled reads hidden (views loaded without a threshold). */
  uncalled_extents?: [number, number][];
}
export const SIGNAL_LABELS: Record<SignalEvidence['status'], string> = {
  background: 'Background-compatible signal', detectable: 'Detectable assay signal',
  unclassified: 'Unclassified signal evidence', unscored: 'Signal not assessed for this alignment',
  unknown: 'Signal annotation unavailable',
};
export const SIGNAL_TOOLTIP = 'Uses whole-alignment signal evidence and an assay-specific untreated control. No detectable signal can reflect low labelling or protected chromatin; it does not prove enzyme failure.';

/** Whether any loaded dataset carries producer signal evidence: the server's layer probe (a sample of records
 *  and the header) saw bg/me/db record tags or the signal tagger's header comment (`signal_tags`). Without it
 *  the signal filters are not offered and do not apply (every read would be "annotation unavailable"). */
export function datasetsCarrySignal(datasets: ReadonlyArray<{ signal_tags?: boolean }>): boolean {
  return datasets.some(d => d.signal_tags === true);
}

/** The signal filters requests and the read track apply: the saved ones when a loaded dataset carries signal
 *  evidence, else none (a saved filter waits, inert, for a dataset that has the tags). */
export function effectiveSignalFilters(state: {
  signalFilters: SignalFilters; datasets: ReadonlyArray<{ signal_tags?: boolean }>;
}): SignalFilters {
  return datasetsCarrySignal(state.datasets) ? state.signalFilters : DEFAULT_SIGNAL_FILTERS;
}

/** Preserve the enum's distinction between unclassified and unscored. */
export function keepsSignal(signal: SignalEvidence | undefined, filters: SignalFilters): boolean {
  const status = signal?.status ?? 'unknown';
  return !(filters.hideBackground && status === 'background')
    && !(filters.excludeUnscored && (status === 'unscored' || status === 'unknown'))
    && !(filters.requireDetectable && status !== 'detectable')
    && !(filters.requireStructure && signal?.structure.status !== 'supported');
}

let source = () => DEFAULT_SIGNAL_FILTERS;
let hideUncalledSource = () => true;
let minFootprintsSource: () => number | null = () => null;
/** Installed by the store without introducing a fetch/store import cycle. */
export function setSignalFilterSource(get: () => SignalFilters): void { source = get; }
/** Whether Min footprints hides reads without footprint calls (every choice but "All reads,
 *  including uncalled"), installed by the store. */
export function setHideUncalledSource(get: () => boolean): void { hideUncalledSource = get; }
/** Min footprints (a threshold, 0 = off, or -1 = "All reads, including uncalled"), installed by the store. Every
 *  request carries it unless it is the default (5), which is what an analysis assumes when a request doesn't say
 *  (services/signal_evidence.request_min_footprints), so analyses use the reads the read track shows. The display
 *  read routes (/api/reads/compact…) take an explicit min_footprints (absent: 0): their callers set it. */
const SERVER_DEFAULT_MIN_FOOTPRINTS = 5;   // stores/uiSlice DEFAULT_MIN_FOOTPRINTS (no store import here)
export function setMinFootprintsSource(get: () => number | null): void { minFootprintsSource = get; }
const minFootprintsValue = (): number | null => {
  const v = minFootprintsSource();
  if (typeof v !== 'number' || !Number.isFinite(v)) return null;
  const mf = Math.max(-1, Math.round(v));
  return mf === SERVER_DEFAULT_MIN_FOOTPRINTS ? null : mf;
};
/** Min footprints on a display read route's request (/api/reads/compact: absent means 0 there), for analyses that
 *  read through it (Plots, the hub's SV summary, mini read strips): the store's value, -1 included. */
export function withMinFootprints(params: URLSearchParams): URLSearchParams {
  const v = minFootprintsSource();
  if (!params.has('min_footprints') && typeof v === 'number' && Number.isFinite(v)) params.set('min_footprints', String(Math.max(-1, Math.round(v))));
  return params;
}

/** The read track's other read-set filters, as request parameters, installed by the store: shown duplicates and
 *  QC-fail reads, Min footprint quality and Spanning reads only, each only when not at its default (the server's
 *  default when a request doesn't say). Analyses then use the reads the read track shows. */
let readFilterSource: () => Record<string, string> = () => ({});
export function setReadFilterSource(get: () => Record<string, string>): void { readFilterSource = get; }

export function signalFilterParams(params: URLSearchParams): URLSearchParams {
  const next = new URLSearchParams(params);
  for (const [k, v] of Object.entries(readFilterSource())) if (!next.has(k)) next.set(k, v);
  if (!next.has('signal_filters') && Object.values(source()).some(Boolean)) next.set('signal_filters', JSON.stringify(source()));
  if (!next.has('hide_uncalled') && !hideUncalledSource()) next.set('hide_uncalled', 'false');
  const mf = minFootprintsValue();
  if (!next.has('min_footprints') && mf != null) next.set('min_footprints', String(mf));
  return next;
}
/** Capture the predicate in the URL so shared requests cannot cross settings. Every
 *  analysis request also says when reads without footprint calls are shown
 *  (hide_uncalled=false; the server hides them by default) and Min footprints'
 *  value (min_footprints), so it sees the reads the read track shows. */
export function signalFilterUrl(url: string): string {
  if (!url.startsWith('/api/')) return url;
  const [, query = ''] = url.split('?');
  const present = new URLSearchParams(query);
  const parts: string[] = [];
  if (!present.has('signal_filters') && Object.values(source()).some(Boolean)) {
    parts.push(`signal_filters=${encodeURIComponent(JSON.stringify(source()))}`);
  }
  if (!present.has('hide_uncalled') && !hideUncalledSource()) parts.push('hide_uncalled=false');
  const mf = minFootprintsValue();
  if (!present.has('min_footprints') && mf != null) parts.push(`min_footprints=${mf}`);
  for (const [k, v] of Object.entries(readFilterSource())) if (!present.has(k)) parts.push(`${k}=${encodeURIComponent(v)}`);
  if (!parts.length) return url;
  return `${url}${query ? '&' : '?'}${parts.join('&')}`;
}

/** Every read filter as an explicit query (``?signal_filters=…&hide_uncalled=…&min_footprints=…&…``), defaults
 *  included: a snapshot that signalFilterUrl never completes with later values (it adds only what a URL lacks), so
 *  the requests of one run read one population whatever changes meanwhile (audit 63, State rules). */
// max_terminal_gap: the browser's terminal-gap rule (Hide terminal gaps on, Max gap 500; readPolicyKey
// DEFAULT_MAX_TERMINAL_GAP), so a Max gap changed mid-run can't be added to the run's later requests (merge audit 63).
export const READ_FILTER_DEFAULTS: Record<string, string> = { include_duplicates: 'false', include_qcfail: 'false', min_fp_quality: '0', spanning: 'false', max_terminal_gap: '500' };
export function explicitReadFilterQuery(): string {
  const q = new URLSearchParams();
  q.set('signal_filters', JSON.stringify(source()));
  q.set('hide_uncalled', hideUncalledSource() ? 'true' : 'false');
  const v = minFootprintsSource();
  q.set('min_footprints', String(typeof v === 'number' && Number.isFinite(v) ? Math.max(-1, Math.round(v)) : SERVER_DEFAULT_MIN_FOOTPRINTS));
  const other = readFilterSource();
  for (const [k, d] of Object.entries(READ_FILTER_DEFAULTS)) q.set(k, other[k] ?? d);
  for (const [k, val] of Object.entries(other)) if (!q.has(k)) q.set(k, val);
  return `?${q.toString()}`;
}

/** Exact signal counts in this locus, before call filters and display sampling. */
export function readPolicyHiddenText(counts: SignalCounts): string {
  const n = (value: number) => value.toLocaleString();
  return [
    counts.duplicate_hidden ? `${n(counts.duplicate_hidden)} duplicate reads hidden` : '',
    counts.qcfail_hidden ? `${n(counts.qcfail_hidden)} QC-fail reads hidden` : '',
    counts.chimera_hidden ? `${n(counts.chimera_hidden)} chimeric reads hidden (FiberHMM QC fail)` : '',
    minFootprintsHiddenText(counts.uncalled_hidden ?? 0, counts.min_footprints_hidden ?? 0, counts.min_footprints ?? 0),
  ].filter(Boolean).join(' · ');
}

/** The reads Min footprints hid, by reason: "312 uncalled · 40 with < 5 footprints hidden". */
export function minFootprintsHiddenText(uncalled: number, fewer: number, threshold: number): string {
  const parts = [
    uncalled > 0 ? `${uncalled.toLocaleString()} uncalled` : '',
    fewer > 0 && threshold > 0 ? `${fewer.toLocaleString()} with < ${threshold} footprints` : '',
  ].filter(Boolean);
  return parts.length ? `${parts.join(' · ')} hidden` : '';
}

export function signalCountText(counts: SignalCounts): string {
  const n = (value: number) => value.toLocaleString();
  const hidden = readPolicyHiddenText(counts);
  return `${hidden ? hidden + ' · ' : ''}${n(counts.kept)} of ${n(counts.total)} kept · ${n(counts.hidden)} hidden · ${n(counts.unclassified)} unclassified · ${n(counts.unscored)} unscored · ${n(counts.unknown)} unavailable`;
}
