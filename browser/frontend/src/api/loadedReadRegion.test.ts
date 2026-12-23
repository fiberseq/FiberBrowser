import { decodeReadBinary, readAlignmentBounds, readBinaryBytes, readRegionProjectionSafe, readTerminalGaps } from './readBinary';
import binaryFixture from './svProjection.fixture.json';
import { beforeEach, describe, expect, it } from 'vitest';
import type { ReadsResponse } from '../components/tracks/read-track/types';
import { clearLoadedReadRegions, lookupReadRegion, projectLoadedReads, readRegionGeneration, rememberReadRegion, lookupExactReadResponse, rememberExactReadResponse, setReadRegionBudget, readRegionDiagnostics, releaseReadRegions } from './loadedReadRegion';

const params = (start = 0, end = 100) => new URLSearchParams({
  chrom: 'chr1', dataset_id: 'a', start: String(start), end: String(end),
  full_working_set: 'true', spanning: 'false', hide_terminal_gaps: 'false',
  terminal_gap_threshold: '0', include_sv_summary: 'false',
});
const data = (): ReadsResponse => ({ count: 1, total: 1, width: 100,
  total_overlapping: 1, working_count: 1, reads: [{ id: 'a', intervals: [[0, 100, 120]],
    methyl: [10, 30, 80], deam: [[10, 0], [30, 1]], layers: { tf: { intervals: [[20, 40, 20]] } } }] });

it('projects a production FBR1 round trip with unexpanded SV evidence', () => {
  const bytes = Uint8Array.from(atob(binaryFixture.base64), c => c.charCodeAt(0));
  const decoded = decodeReadBinary(bytes.buffer);
  expect(Object.getOwnPropertyDescriptor(decoded.reads[0], 'sv_evidence')?.set).toBeUndefined();
  const projected = projectLoadedReads(decoded, 200, 600, 0)!;
  expect(projected.reads[0].sv_evidence).toHaveLength(2);
  expect(Object.getOwnPropertyDescriptor(projected.reads[0], 'sv_evidence')?.writable).toBe(true);
  expect(projected.reads[0].sv).toEqual(decoded.reads[0].sv);
  expect(projectLoadedReads(decoded, 590, 300, 0)).toBeUndefined();
});

describe('loaded read regions', () => {
  beforeEach(clearLoadedReadRegions);
  it('reuses complete regions and lazily shifts marks without changing the source', () => {
    const original = data();
    readAlignmentBounds.set(original.reads[0], [0, 100]);
    readRegionProjectionSafe.add(original);
    rememberReadRegion(params(), original, 100, readRegionGeneration());
    const projected = lookupReadRegion(params(20, 70))!;
    expect(projected.reads[0].methyl).toEqual([10]);
    expect(projected.reads[0].deam).toEqual([[10, 1]]);
    expect(projected.reads[0].layers?.tf.intervals).toEqual([[0, 20, 20]]);
    expect(projected.total_spanning).toBe(1);
    expect(projected.has_methylation).toBe(true);
    expect(projectLoadedReads(original, 40, 20, 0)?.has_methylation).toBe(false);
    expect(original).toEqual(data());
  });
  it('misses on source, option, refresh and interval changes', () => {
    rememberReadRegion(params(), data(), 100, readRegionGeneration());
    for (const [key, value] of [['dataset_id', 'b'], ['layer_names', 'tf'], ['refresh_generation', '1'], ['include_metaprofile', 'true']]) {
      const p = params(); p.set(key, value);
      expect(lookupReadRegion(p)).toBeUndefined();
    }
    expect(lookupReadRegion(params(50, 150))).toBeUndefined();
    clearLoadedReadRegions();
    expect(lookupReadRegion(params())).toBeUndefined();
  });
  it('rejects sampled, partial, oversized and obsolete responses', () => {
    const generation = readRegionGeneration();
    clearLoadedReadRegions();
    rememberReadRegion(params(), data(), 100, generation);
    rememberReadRegion(params(), { ...data(), total_overlapping: 2 }, 100, readRegionGeneration());
    rememberReadRegion(params(), data(), 4 * 1024 * 1024 * 1024, readRegionGeneration());
    expect(lookupReadRegion(params())).toBeUndefined();
  });
  it('does not guess terminal gap clipping or circular and structural evidence', () => {
    const original = data();
    readAlignmentBounds.set(original.reads[0], [0, 100]);
    readRegionProjectionSafe.add(original);
    original.reads[0].intervals = [[0, 30, -30], [30, 100, 70]];
    expect(projectLoadedReads(original, 10, 60, 0)).toBeUndefined();
    original.reads[0].intervals = [[0, 100, 100]];
    original.reads[0].sv = [{ t: 'D', ref: 20, len: 50, q: 20 }];
    expect(projectLoadedReads(original, 10, 60, 0)).toBeUndefined();
  });
});

it('retains sampled revisits without projecting them, and invalidates on source changes', () => {
  clearLoadedReadRegions();
  const key = '/api/reads/compact?dataset_id=a&start=0&end=100';
  const sample = { ...data(), total_overlapping: 100, working_count: 100 };
  rememberExactReadResponse(key, sample, readRegionGeneration());
  expect(lookupExactReadResponse(key)).toMatchObject({ reads: sample.reads, working_count: 100 });
  expect(lookupExactReadResponse(key.replace('end=100', 'end=99'))).toBeUndefined();
  expect(lookupReadRegion(params(10, 50))).toBeUndefined();
  releaseReadRegions('a');
  expect(lookupExactReadResponse(key)).toBeUndefined();
  const generation = readRegionGeneration();
  clearLoadedReadRegions();
  rememberExactReadResponse(key, sample, generation);
  expect(lookupExactReadResponse(key)).toBeUndefined();
  rememberExactReadResponse(key, { ...sample, warning: 'incomplete' }, readRegionGeneration());
  expect(lookupExactReadResponse(key)).toBeUndefined();
});

it('evicts by a shared byte budget rather than a tiny window-count limit', () => {
  setReadRegionBudget(200000);
  try {
    for (let i = 0; i < 25; i++) rememberExactReadResponse(`/api/reads/compact?dataset_id=a&start=${i}`, data(), readRegionGeneration());
    expect(readRegionDiagnostics().entries).toBeGreaterThan(16);
    expect(lookupExactReadResponse('/api/reads/compact?dataset_id=a&start=0')).toBeDefined();
    for (let i = 25; i < 60; i++) rememberExactReadResponse(`/api/reads/compact?dataset_id=a&start=${i}`, data(), readRegionGeneration());
    expect(readRegionDiagnostics().retained).toBeLessThanOrEqual(200000);
    expect(lookupExactReadResponse('/api/reads/compact?dataset_id=a&start=1')).toBeUndefined();
    releaseReadRegions('a');
    expect(readRegionDiagnostics().retained).toBe(0);
  } finally { setReadRegionBudget(3 * 1024 ** 3); }
});

it('retains binary batches without expanding dense evidence to estimate memory', () => {
  clearLoadedReadRegions();
  const payload = { datasets: { a: data() } };
  Object.defineProperty(payload.datasets.a.reads[0], 'methyl', { enumerable: true, get: () => { throw new Error('eager expansion'); } });
  readBinaryBytes.set(payload, 1000);
  const key = '/api/reads/compact_all?dataset_ids=a,b&start=0&end=100';
  rememberExactReadResponse(key, payload, readRegionGeneration());
  expect(lookupExactReadResponse(key)).toHaveProperty('datasets');
  releaseReadRegions('b');
  expect(lookupExactReadResponse(key)).toBeUndefined();
});

it('clips aligned layer metadata and uses alignment bounds for spanning counts', () => {
  const original = data();
  original.reads[0].intervals = [[0, 25, 25], [25, 75, -50], [75, 100, 25]];
  Object.defineProperty(original.reads[0], 'qualities', { configurable: true, enumerable: true, get: () => [10, 20] });
  original.reads[0].layers = { tf: { intervals: [[0, 10, 10], [80, 95, 15]], qualities: [[40, 90]],
    annotation_names: ['left', 'right'], source_intervals: [[0, 10, 10], [80, 95, 15]] } };
  readAlignmentBounds.set(original.reads[0], [10, 95]);
  const projected = projectLoadedReads(original, 20, 70, 0)!;
  expect(projected.total_spanning).toBe(1);
  expect(projected.reads[0].intervals).toEqual([[0, 5, 25], [5, 55, -50], [55, 70, 25]]);
  expect(projected.reads[0].qualities).toEqual([10, 20]);
  expect(projected.reads[0].layers?.tf).toEqual({ intervals: [[60, 70, 15]], qualities: [[90]],
    annotation_names: ['right'], source_intervals: [[60, 75, 15]] });
});

it('retains a deep compact cohort and replaces a contained cohort in stable row order', () => {
  clearLoadedReadRegions();
  const first = data();
  first.reads = [{ id: 'b', intervals: [[0, 100, 100]] }, { id: 'a', intervals: [[0, 100, 100]] }];
  first.total_overlapping = first.working_count = 2;
  rememberReadRegion(params(), first, 100, readRegionGeneration());
  const larger = { ...first, width: 200, reads: [first.reads[1], { id: 'c', intervals: [[0, 200, 200]] as [number, number, number][] }, first.reads[0]], total_overlapping: 3, working_count: 3 };
  rememberReadRegion(params(0, 200), larger, 200, readRegionGeneration());
  expect(lookupReadRegion(params(0, 200))?.reads.map(read => read.id)).toEqual(['b', 'a', 'c']);
  const deep = { ...data(), reads: Array(200000).fill(data().reads[0]), total_overlapping: 200000, working_count: 200000 };
  rememberReadRegion(params(), deep, 500 * 1024 * 1024, readRegionGeneration());
  expect(lookupReadRegion(params())?.reads.length).toBe(200000);
  clearLoadedReadRegions();
});

it('preserves the visible terminal-gap size across deletion-split pieces', () => {
  const original = data();
  original.width = 1000;
  original.reads[0].intervals = [[0, 200, -800], [400, 800, -800], [800, 1000, 200]];
  original.reads[0].sv = [{ t: 'D', ref: 300, len: 200, q: 200 }];
  readAlignmentBounds.set(original.reads[0], [100, 1100]);
  expect(projectLoadedReads(original, 10, 980, 100)).toBeUndefined();
  readTerminalGaps.set(original.reads[0], [[100, 900]]);
  expect(projectLoadedReads(original, 10, 980, 100)?.reads[0].intervals)
    .toEqual([[0, 190, -790], [390, 790, -790], [790, 980, 200]]);
});

it('keeps allele evidence when client projection crops a clip outside the new view', () => {
  const original = data();
  const r = original.reads[0];
  readAlignmentBounds.set(r, [0, 100]);
  r.sv = [{ t: 'S', side: 'R', ref: 10, len: 60, q: 50 }];
  const cropped = projectLoadedReads(original, 20, 50, 0)!;
  expect(cropped.reads[0].sv).toBeUndefined();
  expect(cropped.reads[0].sv_evidence).toEqual(r.sv);
  expect(r.sv).toHaveLength(1);
});

it('keeps normalized raw glyphs on a safe crop and refreshes merged deletion boundaries', () => {
  const original = data(); original.width = 1000;
  const read = original.reads[0]; read.intervals = [[0, 1000, 1000]];
  readAlignmentBounds.set(read, [0, 1000]); readRegionProjectionSafe.add(original);
  read.sv = [{ t: 'I', ref: 100, raw_ref: 350, raw_ref_end: 350, ref_end: 100, len: 50, q: 350,
    raw_pieces: [{ t: 'I', ref: 350, len: 50, q: 350 }] }];
  expect(projectLoadedReads(original, 200, 400, 0)?.reads[0].sv).toEqual(read.sv);
  read.sv = [{ t: 'D', ref: 100, ref_end: 170, raw_ref: 100, raw_ref_end: 170, len: 60, q: 100 }];
  expect(projectLoadedReads(original, 165, 300, 0)).toBeUndefined();
});

it('shifts nucreg reach with the intervals when projecting a sub-view', () => {
  const original = data();
  original.reads[0].layers = { nucreg: { intervals: [[30, 60, 4]], reach: [25, 95] } as never };
  readAlignmentBounds.set(original.reads[0], [0, 100]);
  const projected = projectLoadedReads(original, 20, 70, 0)!;
  const layer = projected.reads[0].layers?.nucreg as unknown as { intervals: number[][]; reach: number[] };
  expect(layer.intervals).toEqual([[10, 40, 4]]);
  expect(layer.reach).toEqual([5, 75]);
});

it('reuses a region whose uncalled reads Min footprints hid, counting the sub-view\'s own', () => {
  const original = { ...data(), signal_counts: { total: 3, kept: 3, hidden: 0, background: 0, detectable: 0, unclassified: 0,
    unscored: 0, unknown: 3, structure_scored: 0, uncalled: 2, uncalled_hidden: 2, min_footprints: 0, min_footprints_hidden: 0,
    uncalled_extents: [[5, 15], [80, 95]] as [number, number][] } };
  readAlignmentBounds.set(original.reads[0], [0, 100]);
  readRegionProjectionSafe.add(original);
  rememberReadRegion(params(), original, 100, readRegionGeneration());
  const left = lookupReadRegion(params(0, 50))!;
  expect(left.reads).toHaveLength(1);
  expect(left.signal_counts?.uncalled_hidden).toBe(1);
  expect(left.signal_counts?.uncalled_extents).toEqual([[5, 15]]);
  // "Before call filters": the hidden uncalled alignment counts in the totals.
  expect([left.signal_counts?.total, left.signal_counts?.kept, left.signal_counts?.unknown]).toEqual([2, 2, 2]);
  expect(lookupReadRegion(params(20, 70))!.signal_counts?.uncalled_hidden).toBe(0);
  expect(lookupReadRegion(params(20, 70))!.signal_counts?.total).toBe(1);
  expect(lookupReadRegion(params(60, 100))!.signal_counts?.uncalled_hidden).toBe(1);
});

it('ignores viewport_start, viewport_end, and panel_key when matching cached spans across pans/zooms', async () => {
  const { hasReadRegionSpan } = await import('./loadedReadRegion');
  clearLoadedReadRegions();
  const original = data();
  readAlignmentBounds.set(original.reads[0], [0, 100]);
  readRegionProjectionSafe.add(original);
  const initial = params(0, 100);
  initial.set('viewport_start', '0');
  initial.set('viewport_end', '100');
  initial.set('panel_key', 'panel-a');
  rememberReadRegion(initial, original, 100, readRegionGeneration());

  const panned = params(20, 70);
  panned.set('viewport_start', '20');
  panned.set('viewport_end', '70');
  panned.set('panel_key', 'panel-b');
  expect(hasReadRegionSpan(panned, 20, 70)).toBe(true);
  const hit = lookupReadRegion(panned);
  expect(hit).toBeDefined();
  expect(hit!.reads).toHaveLength(1);
  expect(hit!.reads[0].methyl).toEqual([10]);

  // Real scope changes must still miss.
  const filtered = new URLSearchParams(panned);
  filtered.set('min_footprints', '5');
  expect(lookupReadRegion(filtered)).toBeUndefined();
  const refreshed = new URLSearchParams(panned);
  refreshed.set('refresh_generation', '2');
  expect(lookupReadRegion(refreshed)).toBeUndefined();
  clearLoadedReadRegions();
});

it('declines unsafe contained projection for methylation, legacy metaprofiles, sv_hidden_reads, and uncalled counts without extents', async () => {
  const { canProjectReadRegion } = await import('./loadedReadRegion');
  clearLoadedReadRegions();

  // HIGH #5: include_methylation=true must not reuse contained client projection.
  const methParams = params(20, 70);
  methParams.set('include_methylation', 'true');
  expect(canProjectReadRegion(methParams)).toBe(false);

  // Direct projectLoadedReads recomputes generic methyl from methyl_m5c if methyl_m6a crops out.
  const mRead = data();
  mRead.reads[0].methyl = [5];
  mRead.reads[0].methyl_m6a = [5];
  mRead.reads[0].methyl_m5c = [35];
  delete mRead.reads[0].deam;
  readAlignmentBounds.set(mRead.reads[0], [0, 100]);
  const mProj = projectLoadedReads(mRead, 10, 50, 0)!;
  expect(mProj.reads[0].methyl_m6a).toEqual([]);
  expect(mProj.reads[0].methyl_m5c).toEqual([25]);
  expect(mProj.reads[0].methyl).toEqual([25]);
  expect(mProj.has_methylation).toBe(true);

  // MED #13: uncapped legacy server metaprofile (no metaprofile_layers) or mark layers cannot be client-projected;
  // explicit interval-only metaprofile_layers CAN be recomputed; direct projectLoadedReads strips stale parent profile.
  const legacyMeta = params(20, 70);
  legacyMeta.set('include_metaprofile', 'true');
  legacyMeta.set('profile_max_reads', '0');
  expect(canProjectReadRegion(legacyMeta)).toBe(false);
  legacyMeta.set('metaprofile_layers', 'm6a');
  expect(canProjectReadRegion(legacyMeta)).toBe(false);
  legacyMeta.set('metaprofile_layers', 'nuc,tf');
  expect(canProjectReadRegion(legacyMeta)).toBe(true);

  const withProfile = { ...data(), metaprofile: { nucleosome_profile: [1, 0], subnuc_profile: [0, 1] }, metaprofile_read_count: 1 };
  readAlignmentBounds.set(withProfile.reads[0], [0, 100]);
  const projNoProfile = projectLoadedReads(withProfile, 20, 50, 0)!;
  expect(projNoProfile.metaprofile).toBeUndefined();
  expect(projNoProfile.metaprofile_read_count).toBeUndefined();

  // MED #14: signal_counts with uncalled > 0 and no uncalled_extents (hide_uncalled=false) must not project.
  const uncalledNoExtents = {
    ...data(),
    signal_counts: {
      total: 21, kept: 21, hidden: 0, background: 0, detectable: 0, unclassified: 0,
      unscored: 0, unknown: 21, structure_scored: 0, uncalled: 20, uncalled_hidden: 0,
      min_footprints: 0, min_footprints_hidden: 0,
    },
  };
  readAlignmentBounds.set(uncalledNoExtents.reads[0], [0, 100]);
  expect(projectLoadedReads(uncalledNoExtents, 20, 50, 0)).toBeUndefined();

  // MED #15: sv_hidden_reads must decline contained client projection so hidden reads never re-enter clip piles.
  const hiddenSv = params(20, 70);
  hiddenSv.set('sv_hidden_reads', 'read_hidden');
  expect(canProjectReadRegion(hiddenSv)).toBe(false);
});
