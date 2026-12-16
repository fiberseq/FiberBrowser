/**
 * One key for the read track's whole read policy (audit 63): Min footprints, Min footprint quality, Spanning reads
 * only, shown duplicates and QC-fail reads, the signal filters and the layer-quality filters. Any result that depends
 * on which reads (or footprints) an analysis sees keys on it, so a change of any one filter makes it stale.
 */
import { effectiveSignalFilters, type SignalFilters } from './signalFilters';

export interface ReadPolicyState {
  minFootprints?: number;
  minFpQuality?: number;
  spanningOnly?: boolean;
  showDuplicateReads?: boolean;
  showQcFailReads?: boolean;
  /** Hide terminal gaps and its Max gap (bp): a read whose first or last call lies further from its end is hidden. */
  hideTerminalGaps?: boolean;
  terminalGapThreshold?: number;
  signalFilters?: SignalFilters;
  datasets?: ReadonlyArray<{ signal_tags?: boolean }>;
  activeColormap?: { qualityFilters?: ReadonlyArray<{ layer?: string; qualityName?: string; minValue?: number; enabled?: boolean }> };
}

/** The read policy as one string (a selector: equal policies give equal strings). */
export function readPolicyKeyOf(s: ReadPolicyState): string {
  const signal = s.signalFilters && s.datasets ? effectiveSignalFilters({ signalFilters: s.signalFilters, datasets: s.datasets }) : null;
  const quality = (s.activeColormap?.qualityFilters ?? [])
    .filter(f => f && f.enabled !== false && Number(f.minValue) > 0 && f.qualityName)
    .map(f => `${f.layer ?? '*'}:${f.qualityName}:${Number(f.minValue)}`);   // in order: the first matching rule decides
  return [
    Number.isFinite(s.minFootprints) ? Math.round(s.minFootprints as number) : 5,
    Math.max(0, Math.round(Number(s.minFpQuality) || 0)),
    +!!s.spanningOnly, +!!s.showDuplicateReads, +!!s.showQcFailReads,
    signal ? [signal.hideBackground, signal.excludeUnscored, signal.requireDetectable, signal.requireStructure].map(Number).join('') : '0000',
    quality.join(';'),
    // The terminal-gap rule, only off its default (keys unchanged there).
    ...(maxTerminalGapOf(s) !== DEFAULT_MAX_TERMINAL_GAP ? [`gap${maxTerminalGapOf(s)}`] : []),
  ].join('|');
}

/** The browser's terminal-gap rule (Hide terminal gaps on, Max gap 500 bp): the server's default too. */
export const DEFAULT_MAX_TERMINAL_GAP = 500;

/** The terminal-gap rule every analysis follows (bp; 0: off): Max gap while Hide terminal gaps is on. */
export function maxTerminalGapOf(s: { hideTerminalGaps?: boolean; terminalGapThreshold?: number }): number {
  if (s.hideTerminalGaps === false) return 0;
  const t = Number(s.terminalGapThreshold);
  return Number.isFinite(t) ? Math.max(0, Math.round(t)) : DEFAULT_MAX_TERMINAL_GAP;
}
