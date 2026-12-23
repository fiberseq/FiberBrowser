/** 3.1.5 merge-up (Codex 32 #1): a deferred SV summary landing after its reads keeps the reads' read-population stamp. */
import { expect, it } from 'vitest';
import { nextSettledFeed } from './settledFeed';

const reads = [{ id: 'r1' }] as never;
const view = { chrom: 'chr1', start: 0, end: 1000 };
const sv = { clusters: [{ t: 'D', ref: 10, len: 500, support: 30, informative: 3200 }], clips: [] } as never;

it('a deferred SV summary keeps the stamp of the reads it summarises', () => {
  let live = 'min5';
  const first = nextSettledFeed(null, { reads, sv: null, ...view }, () => live);
  expect(first.readPolicy).toBe('min5');
  live = 'min10';                                   // filters changed while the summary was pending
  const withSv = nextSettledFeed(first, { reads, sv, ...view }, () => live);
  expect(withSv.sv).toBe(sv);
  expect(withSv.readPolicy).toBe('min5');            // not re-stamped with the live filters
  expect(nextSettledFeed(withSv, { reads, sv, ...view }, () => live)).toBe(withSv);
});

it('new reads or another view are stamped with the current population', () => {
  const first = nextSettledFeed(null, { reads, sv: null, ...view }, () => 'a');
  expect(nextSettledFeed(first, { reads: [{ id: 'r2' }] as never, sv: null, ...view }, () => 'b').readPolicy).toBe('b');
  expect(nextSettledFeed(first, { reads, sv: null, ...view, end: 2000 }, () => 'b').readPolicy).toBe('b');
});
