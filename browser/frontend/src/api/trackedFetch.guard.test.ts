/**
 * Loading feedback guard (3.1.5): every request and background job goes through the activity tracker
 * (api/trackedFetch.ts, stores/activityStore.ts), so a slow step always shows feedback. A new direct `fetch(`,
 * XMLHttpRequest, EventSource, WebSocket, sendBeacon or Web Worker outside the tracker fails here: route it through
 * trackedFetch / fetchJson, or (background work only) pass `activity: { quiet: true }`.
 */
import { describe, expect, it } from 'vitest';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';

const SOURCE_ROOT = join(process.cwd(), 'src');
/** The tracker itself, and (per kind) what is not a request the user waits for. */
const ALLOWED: Record<string, string[] | '*'> = {
  'api/trackedFetch.ts': '*',
  // Fire-and-forget on page unload (nobody is left to see feedback).
  'App.tsx': ['sendBeacon'],
  'hooks/useSessionLog.ts': ['sendBeacon'],
  // Install-time wrappers around window.fetch / XMLHttpRequest (root path, sandbox header, CSRF, public retry,
  // render-mode request counting): they patch the transport every tracked request goes through; they start none.
  'renderMode.ts': ['window/globalThis/self.fetch'],
  'utils/publicRetry.ts': ['window/globalThis/self.fetch'],
  'utils/rootPath.ts': ['XMLHttpRequest'],
  'utils/sandbox.ts': ['XMLHttpRequest'],
};

const BYPASSES: Array<[string, RegExp]> = [
  ['direct fetch()', /(?<![\w.$])fetch\s*\(/],
  ['window/globalThis/self.fetch', /\b(?:window|globalThis|self)\s*\.\s*fetch\b/],
  ['XMLHttpRequest', /\bXMLHttpRequest\b/],
  ['EventSource', /\bnew\s+(?:(?:window|globalThis|self)\s*\.\s*)?EventSource\b/],
  ['WebSocket', /\bnew\s+(?:(?:window|globalThis|self)\s*\.\s*)?WebSocket\b/],
  ['sendBeacon', /\bsendBeacon\s*\(/],
  ['Web Worker', /\bnew\s+(?:(?:window|globalThis|self)\s*\.\s*)?(?:Shared)?Worker\s*\(/],
];
/** Checked on the source with its strings (a worker import's marker is in the module specifier). */
const RAW_BYPASSES: Array<[string, RegExp]> = [
  ['Web Worker import', /from\s*['"][^'"]*[?&](?:shared)?worker(?:&[^'"]*)?['"]|import\(\s*['"][^'"]*[?&](?:shared)?worker\b/],
];

function sourceFiles(dir: string, out: string[] = []): string[] {
  for (const entry of readdirSync(dir)) {
    const path = join(dir, entry);
    if (statSync(path).isDirectory()) sourceFiles(path, out);
    else if (/\.(ts|tsx)$/.test(entry) && !/\.test\.(ts|tsx)$/.test(entry) && !entry.endsWith('.d.ts')) out.push(path);
  }
  return out;
}

/** Comments and string contents removed (a comment that mentions fetch( is not a call). Template literals keep their
 * `${…}` expressions. */
export function codeOnly(src: string): string {
  return src
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .replace(/(^|[^:\\])\/\/[^\n]*/g, '$1')
    .replace(/'(?:\\.|[^'\\\n])*'/g, "''")
    .replace(/"(?:\\.|[^"\\\n])*"/g, '""');
}

describe('loading feedback guard: requests and workers go through the activity tracker', () => {
  it('finds a bypass in a sample', () => {
    const hits = (code: string) => BYPASSES.filter(([, re]) => re.test(codeOnly(code))).map(([name]) => name);
    expect(hits('const r = await fetch(`/api/x`);')).toEqual(['direct fetch()']);
    expect(hits('window.fetch("/api/x")')).toEqual(['window/globalThis/self.fetch']);
    expect(hits('const w = new Worker(new URL("./w.ts", import.meta.url));')).toEqual(['Web Worker']);
    expect(hits('// fetch(x) in a comment\nawait trackedFetch("/api/x"); cancelReadPrefetch(id);')).toEqual([]);
    expect(hits('const s = new window.WebSocket(url);')).toEqual(['WebSocket']);
    const raw = (code: string) => RAW_BYPASSES.filter(([, re]) => re.test(code)).map(([name]) => name);
    expect(raw("import Task from './task.ts?worker';")).toEqual(['Web Worker import']);
    expect(raw("import Task from './task.ts?worker&inline';")).toEqual(['Web Worker import']);
    expect(raw("import { x } from './worker';")).toEqual([]);
  });

  it('no source file outside the tracker calls the network or starts a worker directly', () => {
    const offenders: string[] = [];
    for (const path of sourceFiles(SOURCE_ROOT)) {
      const rel = relative(SOURCE_ROOT, path);
      const allowed = ALLOWED[rel];
      if (allowed === '*') continue;
      const source = readFileSync(path, 'utf8');
      const code = codeOnly(source);
      for (const [name, re] of BYPASSES) if (re.test(code) && !allowed?.includes(name)) offenders.push(`${rel}: ${name}`);
      for (const [name, re] of RAW_BYPASSES) if (re.test(source) && !allowed?.includes(name)) offenders.push(`${rel}: ${name}`);
    }
    expect(offenders).toEqual([]);
  }, 20_000);

  it('critical user-awaited endpoints are not silenced by QUIET_PATHS and consensus exports use tracked download', async () => {
    const { isQuietRequest } = await import('./trackedFetch');
    expect(isQuietRequest('/api/status')).toBe(false);
    expect(isQuietRequest('/api/pipeline/jobs', { method: 'POST' })).toBe(false);
    expect(isQuietRequest('/api/pipeline/jobs/j1/cancel', { method: 'POST' })).toBe(false);
    expect(isQuietRequest('/api/pipeline/jobs/j1/retry', { method: 'POST' })).toBe(false);
    expect(isQuietRequest('/api/activity')).toBe(true);

    // No component may trigger a raw anchor download directly from consensusExportUrl (bypassing trackedFetch).
    const rawExportHits: string[] = [];
    for (const path of sourceFiles(SOURCE_ROOT)) {
      const rel = relative(SOURCE_ROOT, path);
      if (rel === 'api/consensusWorkflow.ts') continue;
      const src = readFileSync(path, 'utf8');
      if (/\ba\.href\s*=\s*consensusExportUrl\s*\(/.test(src)) {
        rawExportHits.push(rel);
      }
    }
    expect(rawExportHits).toEqual([]);
  });
});
