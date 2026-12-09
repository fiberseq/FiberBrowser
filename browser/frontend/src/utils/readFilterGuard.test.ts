/**
 * Guard (3.1.2): every analysis uses the reads the read track shows. The read filters (Min footprints, signal
 * filters, duplicates / QC-fail, footprint quality, spanning) travel with a request when it goes through the shared
 * fetch helpers (api/sharedFetch: fetchJson & co. apply signalFilterUrl) or wraps its URL with signalFilterUrl /
 * readPolicyUrl. A raw `fetch(` anywhere else must be listed here with the reason it reads no reads; a new one fails
 * this test until it uses the helpers or says why it doesn't need to.
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const SRC = path.resolve(__dirname, '..');

/** file -> [how many raw fetch calls it has, why they read no reads]. A new raw fetch in a listed file fails too. */
const ALLOWED: Record<string, [number, string]> = {
  'api/sharedFetch.ts': [1, 'the shared helpers themselves (they apply signalFilterUrl)'],
  'api/appUpdate.ts': [1, 'app and FiberHMM update checks: no reads'],
  'features/liveLift/api.ts': [1, 'whether live lift is enabled: no reads'],
  'features/liveLift/linking/navigation.ts': [2, 'lift map coordinates for navigation: no reads'],
  'features/liveLift/linking/LiftRibbonStrip.tsx': [1, 'lift map pieces (the ribbon): no reads'],
  'features/graphPanel/api.ts': [1, 'cancelling a graph request (DELETE): no reads'],
  'stores/regionCatalogStore.ts': [1, 'the region catalog: no reads'],
  'utils/tourTab.ts': [1, 'the tour sandbox: no reads'],
  'components/tracks/TrackContainer.tsx': [1, 'the server version: no reads'],
  'components/controls/SandboxBanner.tsx': [1, 'closing the tour sandbox: no reads'],
  'components/controls/CopilotCommandPanel.tsx': [1, 'Copilot feedback: no reads'],
  'hooks/useSessionLog.ts': [2, 'the session log: no reads'],
};
/** A fetch call however it is written: fetch(, fetch (, window.fetch(, globalThis.fetch(. */
const RAW_FETCH = /(^|[^\w.])((window|globalThis)\.)?fetch\s*\(/;
/** The wrappers that put every read filter on a URL (readPolicyUrl alone carries only the duplicate / QC-fail toggles). */
const FILTERED = /signalFilterUrl\(/;

function sources(dir: string, out: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, entry.name);
    if (entry.isDirectory()) { if (entry.name !== 'node_modules') sources(p, out); }
    else if (/\.(ts|tsx)$/.test(entry.name) && !/\.test\.(ts|tsx)$/.test(entry.name) && !entry.name.endsWith('.d.ts')) out.push(p);
  }
  return out;
}

describe('analysis requests carry the read filters', () => {
  it('every raw fetch( goes through signalFilterUrl / readPolicyUrl or is listed with a reason', () => {
    const offenders: string[] = [];
    const counts: Record<string, number> = {};
    for (const file of sources(SRC)) {
      const rel = path.relative(SRC, file).split(path.sep).join('/');
      const text = fs.readFileSync(file, 'utf8');
      text.split('\n').forEach((line, i) => {
        if (!RAW_FETCH.test(line) || FILTERED.test(line) || /^\s*(\/\/|\*)/.test(line)) return;
        if (rel in ALLOWED) { counts[rel] = (counts[rel] ?? 0) + 1; return; }
        offenders.push(`${rel}:${i + 1}: ${line.trim()}`);
      });
    }
    expect(offenders, 'use fetchJson (api/sharedFetch) or signalFilterUrl, or list the file in ALLOWED with why it reads no reads').toEqual([]);
    // The list stays exact: each listed file has exactly its listed raw fetches (a new one there fails too).
    expect(Object.fromEntries(Object.keys(ALLOWED).map(f => [f, counts[f] ?? 0])))
      .toEqual(Object.fromEntries(Object.entries(ALLOWED).map(([f, [n]]) => [f, n])));
  });

  it('the guard sees every way of writing a raw fetch', () => {
    for (const line of ['fetch(url)', 'await fetch (url)', 'window.fetch(url)', 'globalThis.fetch(u)', 'x = fetch(`/api/a`)'])
      expect(RAW_FETCH.test(line), line).toBe(true);
    for (const line of ['fetchJson(url)', 'prefetch(url)', 'api.fetch(url)'])
      expect(RAW_FETCH.test(line), line).toBe(false);
    expect(FILTERED.test('fetch(readPolicyUrl(url))')).toBe(false);
  });

  it('analyses that read through the display read route (absent min_footprints: 0 there) set Min footprints', () => {
    // file -> why it may build a /api/reads/compact request without setting min_footprints itself.
    const DISPLAY: Record<string, string> = {
      'api/readOperations.ts': 'the read track\'s request helpers: their caller (useReadTrackData) sets min_footprints',
      'api/readPrefetch.ts': 'prefetches the read track\'s own requests (with their min_footprints)',
      'api/dafc.ts': 'linked-read sessions: the linked panel\'s own read set',
      'utils/datasetKinds.ts': 'a comment naming the route',
      'stores/uiSlice.ts': 'a comment naming the route',
      'features/windowQuant/panel.tsx': 'the panel registry\'s endpoint list',
    };
    const offenders: string[] = [];
    for (const file of sources(SRC)) {
      const rel = path.relative(SRC, file).split(path.sep).join('/');
      const text = fs.readFileSync(file, 'utf8');
      if (!text.includes('reads/compact') || rel in DISPLAY) continue;
      if (!/withMinFootprints|applyReadFilters|min_footprints/.test(text)) offenders.push(rel);
    }
    expect(offenders, 'set Min footprints (withMinFootprints) on display-route reads an analysis uses, or list the file').toEqual([]);
  });
});
