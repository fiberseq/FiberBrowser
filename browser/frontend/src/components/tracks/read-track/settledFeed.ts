/**
 * The rows a read panel publishes for the hub and the SV/coverage rows (ReadTrack's settled feed), with the read
 * population they were loaded under (`readPolicy`, features/variants/hubProvider.ts panelFeedPolicy).
 *
 * The population is stamped only when new reads settle, never re-stamped onto data loaded before (Codex 321 r4 #5).
 * A deferred SV summary (3.1.5: a large named load answers first, its summary follows) is the summary of the reads
 * already settled, so it keeps their stamp: stamping it with the live filters would let the hub merge a summary of
 * another population as the current one (3.1.5 merge-up, Codex 32 #1).
 */
import type { CompactRead, SvSummary } from './types';

export interface SettledFeed {
  reads: CompactRead[]; sv: SvSummary | null; chrom: string; start: number; end: number; readPolicy: string;
}

export function nextSettledFeed(prev: SettledFeed | null, next: Omit<SettledFeed, 'readPolicy'>,
  policy: () => string): SettledFeed {
  const sameReads = !!prev && prev.reads === next.reads && prev.chrom === next.chrom && prev.start === next.start
    && prev.end === next.end;
  if (sameReads && prev!.sv === next.sv) return prev!;
  return { ...next, readPolicy: sameReads ? prev!.readPolicy : policy() };
}
