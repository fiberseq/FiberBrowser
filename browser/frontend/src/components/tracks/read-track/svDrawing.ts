import { clipConflict, type SvConflictOptions } from '../../../utils/svConflicts';
/**
 * Structural-variant display (fb-n9-sv): the pure decisions behind drawing
 * size-aware indels on reads and the SV summary band, so they are testable
 * without a canvas. SV events are in absolute reference coordinates
 * (services/sv_events.py); everything here converts with `ref - viewStart`,
 * never with the linked-mode offset (which is for region-relative intervals).
 */
import type { CompactRead, SvCluster, SvEvent, SvSummary } from './types';

export const SV_MIN_LEN_DEFAULT = 50;
export const SV_MIN_SUPPORT_DEFAULT = 3;
/** Minimum allele fraction (0..1) for SV summary glyphs; 1% suppresses 1/49k sequencing noise on deep loci. */
export const SV_MIN_VAF_DEFAULT = 0.01;
export const SV_MIN_LEN_LOWEST = 10;
export const SV_MIN_LEN_HIGHEST = 1_000_000;
/** Allele split: reads must reach this far past both breakpoints to be informative. */
export const SV_SPAN_MARGIN = 100;
/** MAPQ floor for a drawn SA junction: none by default (owner, 25 Oct); mirrors sv_events.SV_JUNCTION_MIN_MAPQ. */
export const SV_JUNCTION_MIN_MAPQ = 0;
/** The SV track's default height (its own row since fb-n11-tracks; the registry has its limits). */
export const SV_BAND_HEIGHT = 44;
/** Every SV glyph takes clicks and hovers over at least this many px across (faint ones too). */
export const SV_MIN_HIT_PX = 10;

export const SV_COLORS = {
  deletion: '#dc2626',
  insertion: '#7c3aed',
  clip: '#64748b',
  connector: '#64748b',
  selected: '#d97706',
  text: '#64748b',
} as const;

export function clampMinSvLen(value: unknown): number {
  const n = Math.round(Number(value));
  if (!Number.isFinite(n)) return SV_MIN_LEN_DEFAULT;
  return Math.max(SV_MIN_LEN_LOWEST, Math.min(SV_MIN_LEN_HIGHEST, n));
}

export function clampMinSvSupport(value: unknown): number {
  const n = Math.round(Number(value));
  return Number.isFinite(n) ? Math.max(1, Math.min(1_000_000, n)) : SV_MIN_SUPPORT_DEFAULT;
}

export function clampMinSvVaf(value: unknown): number {
  const n = Number(value);
  return Number.isFinite(n) ? Math.max(0, Math.min(1, n)) : SV_MIN_VAF_DEFAULT;
}

function sizeText(len: number): string {
  if (len >= 10_000) return `${Math.round(len / 1000)} kb`;
  if (len >= 1000) return `${(len / 1000).toFixed(1)} kb`;
  return String(len);
}

/** "−1.8 kb" / "−312" for a deletion, "+312" / "+1.8 kb" for an insertion. */
export function formatSvSize(t: 'D' | 'I' | 'S', len: number): string {
  if (t === 'D') return `−${sizeText(len)}`;
  if (t === 'I') return `+${sizeText(len)}`;
  return `${sizeText(len)} clipped`;
}

/** "DEL 1.8 kb @ chr2L:1,234,567": an SV allele split's group-source label. */
export function svAlleleLabel(t: 'D' | 'I', ref: number, len: number, chrom: string): string {
  const size = len >= 1000 ? `${(len / 1000).toFixed(1)} kb` : `${len} bp`;
  return `${t === 'D' ? 'DEL' : 'INS'} ${size} @ ${chrom}:${(ref + 1).toLocaleString('en-US')}`;
}

export const SV_GROUP_NAMES = ['carriers', 'reference', 'not informative'] as const;

export interface ReadSvDraw {
  /** Deleted spans, view-relative [start, end). */
  deletions: Array<{ start: number; end: number; len: number }>;
  /** Insertion points, view-relative. */
  insertions: Array<{ pos: number; len: number; q?: number; ref: number }>;
  clips: Array<{ pos: number; side: 'L' | 'R'; len: number }>;
}

const EMPTY_DRAW: ReadSvDraw = { deletions: [], insertions: [], clips: [] };

/** A read's SV events to draw, at least `minLen`, in view-relative coordinates. */
export function readSvDraw(read: Pick<CompactRead, 'sv'>, viewStart: number, viewEnd: number, minLen: number): ReadSvDraw {
  const events = read.sv;
  if (!events || events.length === 0) return EMPTY_DRAW;
  const out: ReadSvDraw = { deletions: [], insertions: [], clips: [] };
  for (const ev of events) {
    if (ev.t === 'SA' || ev.len < minLen || (ev.source === 'assembly' && ev.display_only)) continue;
    if (ev.t === 'S') {
      if (ev.ref < viewStart || ev.ref > viewEnd) continue;
      out.clips.push({ pos: ev.ref - viewStart, side: ev.side, len: ev.len });
      continue;
    }
    for (const piece of ev.raw_pieces ?? [ev]) {
      if (piece.t === 'D') {
        if (piece.ref + piece.len <= viewStart || piece.ref >= viewEnd) continue;
        out.deletions.push({ start: piece.ref - viewStart, end: piece.ref + piece.len - viewStart, len: piece.len });
      } else if (piece.t === 'I' && piece.ref >= viewStart && piece.ref <= viewEnd) {
        out.insertions.push({ pos: piece.ref - viewStart, len: piece.len, q: piece.q, ref: piece.ref });
      }
    }
  }
  return out;
}

/** [start, end) minus the cuts (sorted or not), as the pieces left. */
export function subtractSpans(start: number, end: number, cuts: Array<{ start: number; end: number }>): Array<[number, number]> {
  const sorted = [...cuts].sort((a, b) => a.start - b.start);
  const pieces: Array<[number, number]> = [];
  let cur = start;
  for (const cut of sorted) {
    if (cut.end <= cur) continue;
    if (cut.start >= end) break;
    if (cut.start > cur) pieces.push([cur, Math.min(cut.start, end)]);
    cur = Math.max(cur, cut.end);
    if (cur >= end) break;
  }
  if (cur < end) pieces.push([cur, end]);
  return pieces;
}

/** Pixel rectangles of a read body broken at its deletions (reverse-aware). */
export function bodyClipRects(
  extent: { start: number; end: number },
  deletions: Array<{ start: number; end: number }>,
  regionWidth: number,
  toX: (rel: number) => number,
): Array<{ x: number; w: number }> {
  const a = Math.max(0, extent.start);
  const b = Math.min(regionWidth, extent.end);
  if (b <= a) return [];
  return subtractSpans(a, b, deletions).map(([s, e]) => {
    const x1 = toX(s);
    const x2 = toX(e);
    return { x: Math.min(x1, x2), w: Math.max(1, Math.abs(x2 - x1)) };
  });
}

/** Whether a label of `text` fits in `px` of space at ~`charPx` per character. */
export function labelFits(text: string, px: number, charPx = 5.4, pad = 6): boolean {
  return px >= text.length * charPx + pad;
}

/** Font size for labels inside a read row; 0: the row is too short for text. */
export function rowLabelFontPx(rowHeight: number): number {
  if (rowHeight < 7) return 0;
  return Math.min(10, Math.floor(rowHeight - 1));
}

// ---------------------------------------------------------------------------
// Clusters (mirrors services/sv_events.py)

export function breakpointTolerance(len: number): number {
  return Math.max(20, 0.05 * Math.max(0, len));
}

export function eventsMatch(t: 'D' | 'I', ref: number, len: number, cRef: number, cLen: number): boolean {
  const tol = breakpointTolerance(Math.max(len, cLen));
  if (Math.abs(ref - cRef) > tol) return false;
  if (t === 'D' && Math.abs((ref + len) - (cRef + cLen)) > tol) return false;
  const big = Math.max(len, cLen);
  return big <= 0 || Math.abs(len - cLen) <= 0.2 * big;
}

/** Mirrors sv_events.carrier_evidence: evidence is independent of glyph size.
 * Insertion clips keep the existing >=50 bp floor, on either side/strand.
 */
export function svEvidenceLevel(read: Pick<CompactRead, 'sv' | 'sv_evidence' | 'sv_segments' | 'sequence_span' | 'sv_alignments'>,
  cluster: Pick<SvCluster, 't' | 'ref' | 'len' | 'uncertainty' | 'ref_len'> & Partial<Pick<SvCluster, 'end'>>, chrom?: string,
  targets: Pick<SvCluster, 't' | 'ref' | 'len' | 'uncertainty'>[] = [], conflictOptions?: SvConflictOptions): 'confirmed' | 'putative' | 'conflicting' | 'ambiguous' | null {
  if (read.sv_alignments?.length) {
    const levels = read.sv_alignments.map(part => svEvidenceLevel({ ...part,
      sv_segments: read.sv_segments ?? part.sv_segments }, cluster, chrom, targets, conflictOptions));
    return levels.includes('confirmed') ? 'confirmed' : levels.includes('putative') ? 'putative'
      : levels.includes('conflicting') ? 'conflicting' : levels.includes('ambiguous') ? 'ambiguous' : null;
  }
  const events = read.sv_evidence ?? read.sv ?? [];
  for (const ev of events) {
    if (ev.t !== cluster.t) continue;
    const [lo, hi] = cluster.uncertainty ?? [cluster.ref, cluster.ref];
    const [elo, ehi] = ev.uncertainty ?? [ev.ref, ev.ref];
    if (eventsMatch(cluster.t, ev.ref, ev.len, cluster.ref, cluster.len)
      || (Math.max(lo, elo) <= Math.min(hi, ehi)
        && eventsMatch(cluster.t, cluster.ref, ev.len, cluster.ref, cluster.len))) return 'confirmed';
  }
  const tol = breakpointTolerance(cluster.len);
  const [lo, hi] = cluster.uncertainty ?? [cluster.ref, cluster.ref];
  const uniqueSegments = new Map<string, NonNullable<CompactRead['sv_segments']>[number]>();
  for (const s of read.sv_segments ?? []) {
    const key = JSON.stringify([s.chrom, s.pos, s.cigar_ref_len, s.strand, s.q_start, s.q_end, s.query_length]);
    const previous = uniqueSegments.get(key);
    if (!previous || Number(s.t === 'SA') < Number(previous.t === 'SA')
      || (s.t === previous.t && s.mapq < previous.mapq)) uniqueSegments.set(key, s);
  }
  const segments = [...uniqueSegments.values()];
  for (const left of segments) for (const right of segments) {
    if (left === right || left.mapq < SV_JUNCTION_MIN_MAPQ || right.mapq < SV_JUNCTION_MIN_MAPQ || left.strand !== right.strand
      || left.chrom !== right.chrom || (chrom && left.chrom !== chrom) || left.query_length !== right.query_length) continue;
    const gap = right.q_start - left.q_end;
    if (gap < 0 || (left.pos + left.cigar_ref_len < lo - tol || left.pos + left.cigar_ref_len > hi + tol)) continue;
    if (cluster.t === 'D' && gap <= 20 && Math.abs(right.pos - left.pos - left.cigar_ref_len - cluster.len) <= tol) return 'confirmed';
    if (cluster.t === 'I' && Math.abs(right.pos - left.pos - left.cigar_ref_len) <= tol && eventsMatch('I', cluster.ref, gap, cluster.ref, cluster.len)) {
      const [a, b] = read.sequence_span ?? [0, 0];
      if (a <= left.q_end && right.q_start <= b && events.some(ev => ev.t === 'S' && !ev.h && ev.len >= 50
        && ev.ref >= lo - Math.max(20, Math.min(tol, 50)) && ev.ref <= hi + Math.max(20, Math.min(tol, 50)))) return 'confirmed';
    }
  }
  const clippedAt = (ev: SvEvent, target: Pick<SvCluster, 't' | 'ref' | 'len' | 'uncertainty'>) => {
    if (ev.t !== 'S') return false;
    const [a, b] = target.uncertainty ?? [target.ref, target.ref];
    const tolerance = target.t === 'I' ? Math.max(20, Math.min(breakpointTolerance(target.len), 50)) : breakpointTolerance(target.len);
    const point = ev.ref - (target.t === 'D' && ev.side === 'L' ? target.len : 0);
    return (target.t !== 'I' || ev.len >= 50) && point >= a - tolerance && point <= b + tolerance;
  };
  // Competition concerns the particular clip supporting this target.
  const matching = events.filter((ev): ev is Extract<SvEvent, { t: 'S' }> => ev.t === 'S' && clippedAt(ev, cluster)).sort((a, b) =>
    Math.max(lo - a.ref!, a.ref! - hi, 0) - Math.max(lo - b.ref!, b.ref! - hi, 0));
  const clip = matching[0];
  if (!clip) return null;
  const end = cluster.end ?? cluster.ref + (cluster.ref_len ?? (cluster.t === 'D' ? cluster.len : 0));
  if (clipConflict(read, clip, lo, end + hi - cluster.ref, chrom, conflictOptions)) return 'conflicting';
  return targets.some(t => (t.t !== cluster.t || t.ref !== cluster.ref || t.len !== cluster.len)
    && clippedAt(clip, t)) ? 'ambiguous' : 'putative';
}

export function readCarriesCluster(read: Pick<CompactRead, 'sv' | 'sv_evidence' | 'sv_segments' | 'sequence_span' | 'sv_alignments'>,
  cluster: Pick<SvCluster, 't' | 'ref' | 'len' | 'uncertainty' | 'ref_len'> & Partial<Pick<SvCluster, 'end'>>, chrom?: string): boolean {
  const level = svEvidenceLevel(read, cluster, chrom);
  return level === 'confirmed' || level === 'putative';
}

/** Ids of the reads (among `reads`) that carry a cluster's event. Preserves qualified row identities
 * (`analysis_id`) so independent declared-library reads sharing a QNAME never collapse (Round 43 M5). */
export function supportingReadIds(reads: CompactRead[], cluster: SvCluster, chrom?: string,
  level: 'carriers' | 'confirmed' | 'putative' | 'conflicting' | 'ambiguous' = 'carriers', targets: Pick<SvCluster, 't' | 'ref' | 'len' | 'uncertainty'>[] = [], conflictOptions?: SvConflictOptions): string[] {
  const levels = new Map<string, 'confirmed' | 'putative' | 'conflicting' | 'ambiguous'>();
  const rank = { confirmed: 0, putative: 1, conflicting: 2, ambiguous: 3 };
  const rowKeyOf = (r: CompactRead) => r.analysis_id ?? r.id;
  const bundles = new Map<string, CompactRead[]>();
  for (const read of reads) {
    const rk = rowKeyOf(read);
    bundles.set(rk, [...(bundles.get(rk) ?? []), read]);
  }
  for (const read of reads) {
    const rk = rowKeyOf(read);
    const segments = bundles.get(rk)!.flatMap(r => r.sv_segments ?? []);
    const evidence = svEvidenceLevel({ ...read, sv_segments: segments }, cluster, chrom, targets, conflictOptions);
    if (evidence && (!levels.has(rk) || rank[evidence] < rank[levels.get(rk)!])) levels.set(rk, evidence);
  }
  return [...levels].filter(([, value]) => level === 'carriers' ? value === 'confirmed' || value === 'putative' : value === level).map(([id]) => id);
}

/** Size, independent-read support, and allele-fraction gates for summary glyphs and their hit targets. */
export function visibleSvSummary(
  summary: SvSummary | null | undefined,
  minLen: number,
  minSupport = SV_MIN_SUPPORT_DEFAULT,
  minVaf = SV_MIN_VAF_DEFAULT,
): SvSummary | null {
  if (!summary) return null;
  const nReads = summary.n_reads ?? 0;
  const clusters = summary.clusters.filter(c => {
    const putative = c.putative ?? 0;
    const carriers = c.support + putative;
    if (c.len < minLen || carriers < minSupport) return false;
    if (minVaf > 0) {
      const denom = c.informative > 0 ? c.informative + putative : nReads;
      if (denom > 0 && carriers / denom < minVaf) return false;
    }
    return true;
  });
  const clips = summary.clips.filter(c => {
    if (c.n < minSupport) return false;
    if (minVaf > 0 && nReads > 0 && c.n / nReads < minVaf) return false;
    return true;
  });
  if (clusters.length === 0 && clips.length === 0) return null;
  return { ...summary, clusters, clips };
}

/** Glyph sizes for a track `height` px tall: everything scales with the row (fb-n11-tracks). */
export interface SvBandMetrics {
  /** Label font (px). */
  labelPx: number;
  /** Caption font (px). */
  captionPx: number;
  /** Room above the tallest arc for its label. */
  labelRoom: number;
  /** Arcs/flags rise up to this many px above the baseline. */
  inner: number;
  /** Insertion flag width / height. */
  flagW: number;
  flagH: number;
  /** The tallest clip-pile tick. */
  clipMax: number;
  lineWidth: number;
}

export function svBandMetrics(height: number): SvBandMetrics {
  const h = Math.max(16, height);
  const labelPx = Math.round(Math.min(12, Math.max(9, h / 5.5)));
  const captionPx = Math.round(Math.min(11, Math.max(8, h / 6)));
  const labelRoom = labelPx + 4;
  const inner = Math.max(6, h - 3 - labelRoom);
  const flagW = Math.round(Math.min(12, Math.max(7, h / 6)));
  return {
    labelPx, captionPx, labelRoom, inner, flagW, flagH: Math.round(flagW * 0.85),
    clipMax: Math.max(8, Math.round(inner * 0.3)),
    lineWidth: h >= 90 ? 2 : 1.5,
  };
}

/** The pixel span a cluster occupies in the band (arc or flag), reverse-aware. */
export function clusterPixelSpan(c: SvCluster, viewStart: number, toX: (rel: number) => number): [number, number] {
  const a = toX(c.ref - viewStart);
  const b = toX((c.t === 'D' ? c.end : c.ref) - viewStart);
  return [Math.min(a, b), Math.max(a, b)];
}

/**
 * A glyph's hit box in the band (px): its drawn span (an insertion with its
 * flag), widened to at least SV_MIN_HIT_PX so a faint, narrow one is as easy
 * to hover and click as a strong one.
 */
export function clusterHitSpan(c: SvCluster, viewStart: number, toX: (rel: number) => number, flagW = 7, isReversed = false): [number, number] {
  let [a, b] = clusterPixelSpan(c, viewStart, toX);
  if (c.t === 'I') {
    // The stem with half a hit box either side, and the flag beside it.
    a -= SV_MIN_HIT_PX / 2;
    b += SV_MIN_HIT_PX / 2;
    if (isReversed) a = Math.min(a, a + SV_MIN_HIT_PX / 2 - flagW); else b = Math.max(b, b - SV_MIN_HIT_PX / 2 + flagW);
  }
  const short = SV_MIN_HIT_PX - (b - a);
  if (short > 0) {
    a -= short / 2;
    b += short / 2;
  }
  return [a, b];
}

/**
 * The cluster under a band pixel: the narrowest glyph whose hit box holds it
 * (nested arcs and a faint flag beside a strong arc stay reachable).
 */
export function clusterAtBandX(summary: SvSummary | null, x: number, viewStart: number, toX: (rel: number) => number, flagW = 7, isReversed = false): SvCluster | null {
  if (!summary) return null;
  let best: SvCluster | null = null;
  let bestWidth = Infinity;
  for (const c of summary.clusters) {
    const [a, b] = clusterHitSpan(c, viewStart, toX, flagW, isReversed);
    if (x < a || x > b) continue;
    const width = b - a;
    if (width < bestWidth) {
      best = c;
      bestWidth = width;
    }
  }
  return best;
}

/** A clip pile within half a hit box of the pixel (its tick is drawn at the clip position). */
export function clipPileAtBandX(summary: SvSummary | null, x: number, viewStart: number, toX: (rel: number) => number): SvSummary['clips'][number] | null {
  if (!summary) return null;
  let best: SvSummary['clips'][number] | null = null;
  let bestDist = SV_MIN_HIT_PX / 2 + 0.001;
  for (const pile of summary.clips) {
    const dist = Math.abs(toX(pile.ref - viewStart) - x);
    if (dist < bestDist) {
      best = pile;
      bestDist = dist;
    }
  }
  return best;
}

/** What one cluster is, for its tooltip (fb-n11-tracks: faint ones say what they are). */
export interface SvClusterDescription {
  /** "DEL 1.5 kb" / "INS 312 bp". */
  title: string;
  /** "chr2L:10,001–11,503" (deletion) or "after chr2L:14,003" (insertion), with the spread of the reads' breakpoints. */
  where: string;
  /** "Sizes 1,498–1,503 bp" when the carriers differ, else "". */
  sizes: string;
  /** "13 of 21 informative loaded reads carry it (3 by split reads)". */
  support: string;
  /** The CIGAR of its carriers ("1502D in 10 reads, 1498D in 3"), and split-read support. */
  cigar: string;
  /** Faint: weak next to the strongest SV in view. */
  faint: string;
  /** Looks like aligner jitter: other clusters of the same kind and size a few bp apart. */
  jitter: string;
  /** A carrier read and its event (insertions: for the inserted bases). */
  example: { readId: string; event: Extract<SvEvent, { t: 'D' | 'I' }> } | null;
}

const bp = (n: number) => n.toLocaleString('en-US');

export function describeSvCluster(c: SvCluster, summary: SvSummary | null, reads: CompactRead[], chrom: string): SvClusterDescription {
  const size = c.len >= 1000 ? `${(c.len / 1000).toFixed(1)} kb` : `${bp(c.len)} bp`;
  const events: { readId: string; event: Extract<SvEvent, { t: 'D' | 'I' }> }[] = [];
  const seen = new Set<string>();
  for (const read of reads) {
    if (seen.has(read.id)) continue;
    for (const ev of read.sv_evidence ?? read.sv ?? []) {
      if (ev.t === c.t && eventsMatch(c.t, ev.ref, ev.len, c.ref, c.len)) {
        events.push({ readId: read.id, event: ev as Extract<SvEvent, { t: 'D' | 'I' }> });
        seen.add(read.id);
        break;
      }
    }
  }
  const refs = events.map(e => e.event.ref);
  const lens = events.map(e => e.event.len);
  const spread = refs.length > 1 ? Math.max(...refs) - Math.min(...refs) : 0;
  let where = c.t === 'D'
    ? `${chrom}:${bp(c.ref + 1)}–${bp(c.end)}${spread > 0 ? ` (breakpoints vary by ${bp(spread)} bp)` : ''}`
    : `after ${chrom}:${bp(c.ref)}${spread > 0 ? ` (positions vary by ${bp(spread)} bp)` : ''}`;
  if (c.ref_len !== undefined && c.alt_len !== undefined && c.ref_len > 0 && c.alt_len > 0) {
    where += ` · replaces ${bp(c.ref_len)} reference bp with ${bp(c.alt_len)} query bp`;
  }
  if (c.uncertainty && c.uncertainty[0] !== c.uncertainty[1]) where += ` · equivalent anchors ${bp(c.uncertainty[0])}–${bp(c.uncertainty[1])}`;
  const sizes = lens.length > 1 && Math.min(...lens) !== Math.max(...lens)
    ? `Sizes ${bp(Math.min(...lens))}–${bp(Math.max(...lens))} bp` : '';
  const extra = [
    c.sa_support > 0 ? `${c.sa_support} by split reads` : '',
    (c.clip_support ?? 0) > 0 ? `${c.clip_support} clipped at the breakpoint` : '',
  ].filter(Boolean).join(', ');
  // Its denominator and scope (audit SV-3): of the reads loaded for drawing, or of every read in view; the split and
  // the insertion lens always count every read in view.
  const scope = summary?.scope === 'loaded' ? 'loaded reads' : 'reads in view';
  const support = `${c.support.toLocaleString()} confirmed of ${c.informative.toLocaleString()} informative ${scope}${extra ? ` (${extra})` : ''}`
    + ` · ${c.putative ?? 0} putative · ${c.conflicting ?? 0} conflicting (supporting clip aligns elsewhere) · ${c.ambiguous ?? 0} ambiguous`
    + (summary?.scope === 'loaded' ? ' · the split and the lens count every read in view' : '');
  const op = c.t === 'D' ? 'D' : 'I';
  const counts = new Map<number, number>();
  for (const len of lens) counts.set(len, (counts.get(len) ?? 0) + 1);
  const ops = [...counts.entries()].sort((a, b) => b[1] - a[1]);
  const shown = ops.slice(0, 3).map(([len, n], i) => `${len}${op} in ${n}${i === 0 ? ` read${n === 1 ? '' : 's'}` : ''}`);
  const cigar = events.length > 0
    ? `CIGAR ${shown.join(', ')}${ops.length > 3 ? `, ${ops.length - 3} other size${ops.length - 3 === 1 ? '' : 's'}` : ''}`
      + (events.length < c.support ? ` · ${c.support - events.length} by clips / split reads` : '')
    : (c.support > 0 ? `${c.support} read${c.support === 1 ? '' : 's'} by clips / split reads (no CIGAR ${op} in the reads drawn)` : '');
  const maxSupport = Math.max(1, ...(summary?.clusters ?? [c]).map(x => x.support));
  const faint = isMinorCluster(c.support, maxSupport)
    ? `Faint: weak next to the strongest SV in view (${bp(c.support)} vs ${bp(maxSupport)} reads)` : '';
  const near = (summary?.clusters ?? []).filter(o => o.id !== c.id && o.t === c.t
    && Math.abs(o.ref - c.ref) <= breakpointTolerance(Math.max(o.len, c.len)) * 3
    && Math.abs(o.len - c.len) <= Math.max(10, 0.3 * Math.max(o.len, c.len)));
  const jitter = near.length > 0
    ? `Looks like aligner jitter: ${near.length} other ${c.t === 'D' ? 'deletion' : 'insertion'} cluster${near.length === 1 ? '' : 's'} of similar size within ${bp(Math.max(...near.map(o => Math.abs(o.ref - c.ref))))} bp (the same event placed slightly differently)`
    : '';
  return {
    title: `${c.t === 'D' ? 'DEL' : 'INS'} ${size}`,
    where, sizes, support, cigar, faint, jitter,
    example: events[0] ?? null,
  };
}

/**
 * "Split by SV at cursor": the largest-support cluster whose locus (both
 * breakpoints, with their tolerance and a few pixels) contains the position.
 */
export function clusterAtCursor(summary: SvSummary | null, pos: number, bpPerPx = 0): SvCluster | null {
  if (!summary || !Number.isFinite(pos)) return null;
  let best: SvCluster | null = null;
  for (const c of summary.clusters) {
    const tol = breakpointTolerance(c.len) + 4 * bpPerPx;
    const end = c.t === 'D' ? c.end : c.ref;
    if (pos < c.ref - tol || pos > end + tol) continue;
    if (!best || c.support > best.support || (c.support === best.support && c.len > best.len)) best = c;
  }
  return best;
}

/** The SV event of one read nearest a position (within `tolBp`), for the read menu. */
export function readSvEventAt(read: Pick<CompactRead, 'sv' | 'sv_evidence'>, pos: number, tolBp: number, minLen: number): Extract<SvEvent, { t: 'D' | 'I' }> | null {
  let best: Extract<SvEvent, { t: 'D' | 'I' }> | null = null;
  let bestDist = Infinity;
  for (const ev of read.sv_evidence ?? read.sv ?? []) {
    if ((ev.t !== 'D' && ev.t !== 'I') || ev.len < minLen || (ev.source === 'assembly' && ev.display_only)) continue;
    const start = ev.raw_ref ?? ev.ref;
    const end = ev.raw_ref_end ?? ev.ref_end ?? (ev.t === 'D' ? ev.ref + ev.len : ev.ref);
    const dist = pos < start ? start - pos : pos > end ? pos - end : 0;
    if (dist <= tolBp && dist < bestDist) {
      best = ev;
      bestDist = dist;
    }
  }
  return best;
}

/** The cluster of the summary a read's event belongs to (or a one-read cluster). */
export function clusterForEvent(summary: SvSummary | null, ev: Extract<SvEvent, { t: 'D' | 'I' }>): SvCluster {
  for (const c of summary?.clusters ?? []) {
    if (c.t === ev.t && eventsMatch(ev.t, ev.ref, ev.len, c.ref, c.len)) return c;
  }
  return {
    ref_len: ev.ref_len, alt_len: ev.alt_len, raw_ref: ev.raw_ref, uncertainty: ev.uncertainty,
    id: `${ev.t}:${ev.ref}:${ev.len}`, t: ev.t, ref: ev.ref, len: ev.len,
    end: ev.ref_end ?? (ev.t === 'D' ? ev.ref + ev.len : ev.ref), support: 1, informative: 1, sa_support: 0, clip_support: 0,
  };
}

/** "13/21" (supporting / informative reads). */
export function clusterSupportLabel(c: SvCluster): string {
  return `${c.support}/${c.informative}`;
}

/** The arc's height in the band: by support relative to the strongest cluster. */
export function arcHeight(c: SvCluster, maxSupport: number, bandInner: number): number {
  const frac = maxSupport > 0 ? c.support / maxSupport : 1;
  return Math.max(6, Math.round(bandInner * (0.35 + 0.65 * frac)));
}

/** A label the SV band would like to draw (anchor in canvas px). */
export interface SvLabelCandidate {
  /** Texts to try, longest first ("+9.2 kb 3267/3600", then "3267/3600"). */
  texts: string[];
  x: number;
  y: number;
  align: 'left' | 'right' | 'center';
  /** Higher draws first and wins a collision (the cluster's support). */
  priority: number;
  color: string;
}

export interface SvPlacedLabel { text: string; x: number; y: number; align: 'left' | 'right' | 'center'; color: string }

/**
 * Labels that don't overlap: strongest first; a label that would collide with
 * one already placed tries its shorter text, else it is left out (the cluster's
 * mark stays and its tooltip still names it). Deep data puts the same SV a few
 * bp apart in several clusters (aligner placement in a repeat); without this
 * their labels printed over each other ("45/2308" + "3" read as "45/23083").
 */
export function placeSvLabels(
  candidates: SvLabelCandidate[], measure: (text: string) => number, fontPx = 9, gap = 3,
): SvPlacedLabel[] {
  const placed: { l: number; r: number; t: number; b: number }[] = [];
  const out: SvPlacedLabel[] = [];
  const order = [...candidates].sort((a, b) => b.priority - a.priority);
  for (const c of order) {
    for (const text of c.texts) {
      if (!text) continue;
      const w = measure(text);
      const l = c.align === 'center' ? c.x - w / 2 : c.align === 'right' ? c.x - w : c.x;
      const box = { l: l - gap, r: l + w + gap, t: c.y - fontPx / 2 - 1, b: c.y + fontPx / 2 + 1 };
      if (placed.some(p => box.l < p.r && box.r > p.l && box.t < p.b && box.b > p.t)) continue;
      placed.push(box);
      out.push({ text, x: c.x, y: c.y, align: c.align, color: c.color });
      break;
    }
  }
  return out;
}

/** A cluster this weak next to the strongest in view is drawn faintly (still hoverable). */
export function isMinorCluster(support: number, maxSupport: number): boolean {
  return maxSupport >= 50 && support < Math.max(2, 0.02 * maxSupport);
}
