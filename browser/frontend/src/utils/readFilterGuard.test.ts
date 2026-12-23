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
  'api/trackedFetch.ts': [2, 'the loading-feedback transport (3.1.5): it passes each URL on unchanged; its callers are the shared helpers and the files listed here'],
  'api/activity.ts': [1, 'non-blocking server activity poll (/api/activity): no reads'],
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
/** A fetch call however it is written: fetch(, fetch (, window.fetch(, globalThis.fetch(, window['fetch'](,
 *  fetch /* a comment *\/ ( (audit 63: the last two slipped through). Tested on a line without its block comments. */
const RAW_FETCH = /(^|[^\w.])((window|globalThis)\.)?fetch\s*\(|\[\s*['"`]fetch['"`]\s*\]\s*\(|(^|[^\w])(?<!function\s+)(un)?tracked[Ff]etch\s*[(<]/;
/** The tracker's functions under another name (an aliased or namespace import) would hide a raw fetch from this guard. */
/** The tracker's function used other than by a call (`const get = trackedFetch`, passed as an argument): its later
 * calls would not read as fetches here. Import lines and its own definitions are not uses. */
const TRACKER_REFERENCE = /(^|[^\w$])(un)?trackedFetch\b(?!\s*[(<])/;
/** The global fetch used other than by a call (`const get = fetch`): the same hole for raw fetches. `typeof fetch` is a
 * type. The transport and the install-time wrappers around window.fetch are its only users. */
const FETCH_REFERENCE = /(^|[^\w.$-])(?<!typeof\s+)fetch\b(?!-|\s*[(<:?])|(^|[^\w.$-])fetch\s*\?\.\s*\(/;
/** The global fetch taken out of its object (`const { fetch: get } = globalThis`, `globalThis['fetch']` unused as a
 * call): checked on the line with its strings. */
const FETCH_DESTRUCTURE = /\{[^}]*\bfetch\b[^}]*\}\s*=\s*(?:window|globalThis|self)\b|(?:window|globalThis|self)\s*\[\s*['"`]fetch['"`]\s*\](?!\s*\()/;
const FETCH_REFERENCE_ALLOWED = new Set(['api/trackedFetch.ts', 'renderMode.ts', 'utils/publicRetry.ts']);
const isTrackerDeclaration = (line: string) => /^\s*import\b/.test(line) || /\bfunction\s+(un)?trackedFetch\b/.test(line)
  || /^\s*\}\s*from\s*['"]/.test(line);
const ALIASED_TRACKER = /import\s*\{[^}]*\b(un)?trackedFetch\s+as\b[^}]*\}|import\s*\*\s*as\s+\w+\s+from\s*['"][^'"]*trackedFetch(?:\.tsx?|\.js)?['"]|import\(\s*['"][^'"]*trackedFetch(?:\.tsx?|\.js)?['"]\s*\)/;
const withoutComments = (line: string) => line.replace(/\/\*.*?\*\//g, ' ');
/** The line's code: block comments and a trailing // comment removed (Codex r2 M10: `// signalFilterUrl(` after a raw
 *  fetch exempted it). A // inside a string (a URL's scheme) is kept. */
const codeOf = (line: string) => withoutComments(line).replace(/(^|[^:'"`\\])\/\/.*$/, '$1');
/** Code with console calls removed: a logged name sets nothing (Codex r2 M10). */
const withoutConsole = (text: string) => text.replace(/console\.\w+\([^)]*\)/g, ' ');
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
        if (!RAW_FETCH.test(codeOf(line)) || FILTERED.test(codeOf(line)) || /^\s*(\/\/|\*)/.test(line)) return;
        if (rel in ALLOWED) { counts[rel] = (counts[rel] ?? 0) + 1; return; }
        offenders.push(`${rel}:${i + 1}: ${line.trim()}`);
      });
    }
    expect(offenders, 'use fetchJson (api/sharedFetch) or signalFilterUrl, or list the file in ALLOWED with why it reads no reads').toEqual([]);
    // The loading-feedback transport is imported under its own names only (the count above sees every call).
    const aliased = sources(SRC).map(f => path.relative(SRC, f).split(path.sep).join('/'))
      .filter(rel => ALIASED_TRACKER.test(fs.readFileSync(path.join(SRC, rel), 'utf8')));
    expect(aliased, 'import trackedFetch / untrackedFetch by name, without `as` or a namespace').toEqual([]);
    const referenced: string[] = [];
    for (const file of sources(SRC)) {
      const rel = path.relative(SRC, file).split(path.sep).join('/');
      fs.readFileSync(file, 'utf8').split('\n').forEach((line, i) => {
        const code = codeOf(line).replace(/'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`/g, '""');
        // A comment line (a block comment's opening line counts only when it does not close on the line, so code after
        // `/* … */` is still read).
        if (/^\s*(\/\/|\*(?!\/))/.test(line) || (/^\s*\/\*/.test(line) && !line.includes('*/')) || isTrackerDeclaration(code)) return;
        if (TRACKER_REFERENCE.test(code)) referenced.push(`${rel}:${i + 1}: ${line.trim()}`);
        if (!FETCH_REFERENCE_ALLOWED.has(rel) && (FETCH_REFERENCE.test(code) || FETCH_DESTRUCTURE.test(codeOf(line))))
          referenced.push(`${rel}:${i + 1}: ${line.trim()}`);
      });
    }
    // A destructuring over several lines (`const {\n fetch: request,\n} = globalThis`): read the whole file.
    for (const file of sources(SRC)) {
      const rel = path.relative(SRC, file).split(path.sep).join('/');
      if (FETCH_REFERENCE_ALLOWED.has(rel)) continue;
      const code = fs.readFileSync(file, 'utf8').replace(/\/\*[\s\S]*?\*\//g, ' ').replace(/(^|[^:'"`\\])\/\/[^\n]*/g, '$1');
      if (FETCH_DESTRUCTURE.test(code)) referenced.push(`${rel}: the global fetch destructured`);
    }
    expect(referenced, 'call trackedFetch / untrackedFetch directly (a reference would hide its calls from this guard)').toEqual([]);
    // The list stays exact: each listed file has exactly its listed raw fetches (a new one there fails too).
    expect(Object.fromEntries(Object.keys(ALLOWED).map(f => [f, counts[f] ?? 0])))
      .toEqual(Object.fromEntries(Object.entries(ALLOWED).map(([f, [n]]) => [f, n])));
  });

  it('signalFilterUrl gets an /api/ URL (it leaves any other URL alone, so a key built from one carries no filters)', () => {
    // 3.2: a cache key built as signalFilterUrl(readPolicyUrl('/')) carried no read filters at all.
    const LITERAL = /signalFilterUrl\((?:readPolicyUrl\()?\s*['"`]([^'"`]*)/g;
    const offenders: string[] = [];
    for (const file of sources(SRC)) {
      const rel = path.relative(SRC, file).split(path.sep).join('/');
      const text = fs.readFileSync(file, 'utf8');
      for (const m of text.matchAll(LITERAL)) if (!m[1].startsWith("/api/") && !m[1].startsWith("${API_BASE}/")) offenders.push(`${rel}: ${m[0]}`);
    }
    expect(offenders).toEqual([]);
  });

  it('the guard sees every way of writing a raw fetch', () => {
    for (const line of ['fetch(url)', 'await fetch (url)', 'window.fetch(url)', 'globalThis.fetch(u)', 'x = fetch(`/api/a`)',
      "window['fetch'](url)", 'globalThis["fetch"] (url)', 'fetch /* comment */ (url)'])
      expect(RAW_FETCH.test(withoutComments(line)), line).toBe(true);
    // The loading-feedback transport (api/trackedFetch.ts) is a raw fetch too: it adds no read filter.
    for (const line of ['await trackedFetch(url)', 'transport.trackedFetch(url)', 'untrackedFetch(url)'])
      expect(RAW_FETCH.test(line), line).toBe(true);
    expect(RAW_FETCH.test('export async function trackedFetch(input)'), 'its definition').toBe(false);
    for (const line of ["import { trackedFetch as get } from '../api/trackedFetch';", "import * as t from './trackedFetch';",
      "const m = await import('../api/trackedFetch');"])
      expect(ALIASED_TRACKER.test(line), line).toBe(true);
    expect(ALIASED_TRACKER.test("import { trackedFetch } from '../api/trackedFetch';")).toBe(false);
    expect(ALIASED_TRACKER.test("import * as transport from '../../api/trackedFetch.ts';")).toBe(true);
    for (const line of ['const request = fetch;', 'run(fetch, url)', 'const f = window.fetch ?? fetch;'])
      expect(FETCH_REFERENCE.test(line), line).toBe(true);
    expect(FETCH_REFERENCE.test('const r = await fetch?.(url, init);')).toBe(true);
    expect(FETCH_DESTRUCTURE.test('const {\n  fetch: request,\n} = globalThis;')).toBe(true);
    for (const line of ['const { fetch: request } = globalThis;', "const f = window['fetch'];"])
      expect(FETCH_DESTRUCTURE.test(line), line).toBe(true);
    // Code after a closed block comment is read.
    expect(TRACKER_REFERENCE.test(codeOf('/* Use the shared transport */ const request = trackedFetch;'))).toBe(true);
    for (const line of ['await fetch(url)', 'base: typeof fetch', 'api.fetch', '{ fetch: x }', 'prefetch(x)', 'fetchJson(u)'])
      expect(FETCH_REFERENCE.test(line), line).toBe(false);
    for (const line of ['const request = trackedFetch;', 'run(trackedFetch, url)', 'const { untrackedFetch: f } = x',
      'const request = transport.trackedFetch;'])
      expect(TRACKER_REFERENCE.test(line) && !isTrackerDeclaration(line), line).toBe(true);
    for (const line of ['await trackedFetch(url)', "import { trackedFetch } from './trackedFetch';", 'export async function trackedFetch(input) {'])
      expect(TRACKER_REFERENCE.test(line) && !isTrackerDeclaration(line), line).toBe(false);
    for (const line of ['fetchJson(url)', 'prefetch(url)', 'api.fetch(url)'])
      expect(RAW_FETCH.test(line), line).toBe(false);
    expect(FILTERED.test('fetch(readPolicyUrl(url))')).toBe(false);
    // Codex r2 M10: a trailing comment naming the wrapper does not filter the request.
    expect(FILTERED.test(codeOf('fetch(url) // signalFilterUrl(')), 'trailing comment').toBe(false);
    expect(codeOf("fetch('http://host/api')")).toContain('http://host/api');
  });

  it('analyses that read through the display read route (absent min_footprints: 0 there) set Min footprints', () => {
    const NEAR = 12;
    const SETS_MIN = /withMinFootprints|applyReadFilters|['"]min_footprints['"]|min_footprints[=:]/;
    expect(SETS_MIN.test(withoutConsole('console.log("min_footprints")')), 'a logged name').toBe(false);
    // file -> why it may build a /api/reads/compact request without setting min_footprints itself.
    const DISPLAY: Record<string, string> = {
      'api/readOperations.ts': 'the read track\'s request helpers: their caller (useReadTrackData) sets min_footprints',
      'api/readPrefetch.ts': 'prefetches the read track\'s own requests (with their min_footprints)',
      'api/dafc.ts': 'linked-read sessions: the linked panel\'s own read set',
      'utils/datasetKinds.ts': 'a comment naming the route',
      'stores/uiSlice.ts': 'a comment naming the route',
      'stores/activityStore.ts': 'claim keys matching display-read request paths (makes no requests)',
      'features/windowQuant/panel.tsx': 'the panel registry\'s endpoint list',
    };
    const offenders: string[] = [];
    for (const file of sources(SRC)) {
      const rel = path.relative(SRC, file).split(path.sep).join('/');
      const text = fs.readFileSync(file, 'utf8');
      if (!text.includes('reads/compact') || rel in DISPLAY) continue;
      // Near the request that names the route, not anywhere in the file (audit 63: an unrelated mention passed).
      const lines = text.split('\n');
      lines.forEach((line, i) => {
        if (!line.includes('reads/compact') || /^\s*(\/\/|\*)/.test(line)) return;
        const near = withoutConsole(lines.slice(Math.max(0, i - NEAR), i + NEAR + 1).map(codeOf).join('\n'));
        if (!SETS_MIN.test(near)) offenders.push(`${rel}:${i + 1}`);
      });
    }
    expect(offenders, 'set Min footprints (withMinFootprints) on display-route reads an analysis uses, or list the file').toEqual([]);
  });
});
