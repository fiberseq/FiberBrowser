/**
 * The hub shell (HUB_32 P3).
 * - Flag off: the docked hub as in 3.1.1 (Hits · Combinations · Associate · Overlay with their old tab keys, the scan
 *   header, no navigation, no tray).
 * - Flag on, full window: navigation by section with hub-nav-<id>, hub-tab-<id> bodies, the Overview, the selection
 *   tray with the class selection; the Overview starts no job.
 * - Flag on, docked: the compact strip (Sets · Compare, Compare's tabs in a sub-strip) and the Compare in Hub card.
 * - Meta-locus (flag on): Sets and Associate disabled with their reason, Combinations works, no hits query.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FeatureHubPanel, HubWorkspaceContext } from './FeatureHubPanel';
import { useBrowserStore } from '../../stores/browserStore';
import { EMPTY_HUB } from './hubState';
import { setHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { useWorkspaceStore } from '../plots/workspace';
import { META_REFUSALS } from './coreTabs';
import { META_HIDDEN_PANELS } from '../metaLocus/metaChrom';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock('./hubData', async () => {
  const actual = await vi.importActual<typeof import('./hubData')>('./hubData');
  const sets: unknown[] = [];
  return { ...actual, useProviderSets: () => sets, restoreSessionScans: vi.fn().mockResolvedValue(undefined) };
});

// The hosted Find bodies (P4) are the panels' own, tested with them: stubs here, the shell is what this file tests.
vi.mock('../../components/controls/FootprintAnalysisPanel', () => ({ FootprintAnalysisPanel: () => <div data-testid="fp-body-stub" /> }));
vi.mock('../nucleosomes/NucleosomePanel', () => ({ NucleosomePanel: () => <div data-testid="nuc-body-stub" />, nucTabFor: (t: string | undefined) => t ?? 'geometries' }));

let host: HTMLDivElement, root: Root;
const requests: Array<{ url: string; method: string }> = [];
beforeEach(() => {
  requests.length = 0;
  useBrowserStore.setState({ featureHub: EMPTY_HUB, chrom: 'chrT', start: 0, end: 1000, datasets: [], panels: [], selectedFeatures: [] } as never);
  useWorkspaceStore.setState({ view: 'browser' });
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
    requests.push({ url: String(url), method: String(init?.method ?? 'GET') });
    const body = String(url).endsWith('/api/hub/hits/query') ? { total: 0, offset: 0, limit: 100, hasMore: false, rows: [] } : { scans: [] };
    return new Response(JSON.stringify(body), { status: 200 });
  });
  host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host);
});
afterEach(() => { act(() => root.unmount()); host.remove(); vi.restoreAllMocks(); setHubWorkspaceEnabled(false, false); });

const settle = async () => { await act(async () => { await new Promise(r => setTimeout(r, 250)); }); };
const q = (sel: string) => host.querySelector<HTMLElement>(sel);
const click = async (sel: string) => { await act(async () => { q(sel)!.click(); }); await settle(); };
const full = () => <HubWorkspaceContext.Provider value><FeatureHubPanel isFullView panelId="hub" /></HubWorkspaceContext.Provider>;
const fpRef = (id: string, label: string, colour: string) => ({ kind: 'fp-class', source: 'run1', id, datasetId: 'ds1', chrom: 'chrT', start: 100, end: 140, label, colour });

describe('flag off: the 3.1.1 docked hub', () => {
  it('shows Hits · Combinations · Associate · Overlay with their old keys, the scan header, and no shell', async () => {
    setHubWorkspaceEnabled(false, false);
    await act(async () => root.render(<FeatureHubPanel isFullView={false} panelId="hub" />));
    await settle();
    const tabs = [...host.querySelectorAll<HTMLElement>('[data-analysis-tab]')].map(b => [b.dataset.analysisTab, b.textContent?.trim()]);
    expect(tabs).toEqual([['hits', 'Hits'], ['combos', 'Combinations'], ['assoc', 'Associate'], ['overlay', 'Overlay']]);
    expect(q('[data-testid="hub-panel"]')?.dataset.hubMode).toBe('classic');
    expect(q('[data-testid="hub-scan"]')).toBeTruthy();
    expect(q('[data-testid="hub-sets"]')).toBeTruthy();
    expect(q('[data-testid="hub-tab-sets"]')?.getAttribute('data-panel-content-type')).toBe('hub-sets');
    expect(q('[data-testid="hub-nav"]')).toBeNull();
    expect(q('[data-testid="hub-tray"]')).toBeNull();
    expect(q('[data-testid="hub-open-full-window"]')).toBeNull();
    await click('[data-analysis-tab="assoc"]');
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('assoc');
    expect(q('[data-testid="hub-tab-assoc"]')).toBeTruthy();
    await click('[data-analysis-tab="hits"]');
    // The default tab stays unset, as 3.1.1 wrote it.
    expect(useBrowserStore.getState().featureHub.ui.tab).toBeUndefined();
  });

  it('a session tab the 3.1.1 hub did not have shows the hit list', async () => {
    useBrowserStore.setState({ featureHub: { ...EMPTY_HUB, ui: { ...EMPTY_HUB.ui, tab: 'overview' } } } as never);
    await act(async () => root.render(<FeatureHubPanel isFullView={false} panelId="hub" />));
    await settle();
    expect(q('[data-testid="hub-tab-sets"]')).toBeTruthy();
    expect(q('[data-analysis-tab="hits"]')?.getAttribute('aria-selected') ?? q('[data-analysis-tab="hits"]')?.className).toBeTruthy();
  });

  it('keeps the hub hidden on the meta contig', () => {
    expect(META_HIDDEN_PANELS.has('feature-hub')).toBe(true);
  });
});

describe('flag on, full window', () => {
  beforeEach(() => setHubWorkspaceEnabled(true, false));

  it('opens on the Overview with the navigation, the tray, and starts no job', async () => {
    await act(async () => root.render(full()));
    await settle();
    expect(q('[data-testid="hub-panel"]')?.dataset.hubMode).toBe('full');
    for (const id of ['overview', 'footprints', 'nucleosomes', 'sets', 'combos', 'assoc', 'overlay']) expect(q(`[data-testid="hub-nav-${id}"]`), id).toBeTruthy();
    // P4: the Find tabs (Footprint classes, Nucleosomes; NFR families comes with the lab pack, not loaded here).
    expect([...host.querySelectorAll('[data-testid^="hub-nav-section-"]')].map(e => e.getAttribute('data-testid'))).toEqual(
      ['hub-nav-section-find', 'hub-nav-section-sets', 'hub-nav-section-compare', 'hub-nav-section-apply']);
    expect(q('[data-testid="hub-nav-overview"]')?.getAttribute('aria-current')).toBe('page');
    expect(q('[data-testid="hub-overview-strip"]')?.textContent).toContain('1 · Pool');
    expect(q('[data-testid="hub-overview-map"]')).toBeTruthy();
    expect(q('[data-testid="hub-overview-compare-combos"]')).toBeTruthy();
    expect(q('[data-testid="hub-tray"]')).toBeTruthy();
    expect(q('[data-testid="hub-tray-empty"]')).toBeTruthy();
    // Only reads: the hits page (a query) and the scan list; never a job (scan, association, overlay).
    expect(requests.filter(r => /\/api\/(scan\/jobs|hub\/assoc\/jobs|hub\/overlay)/.test(r.url))).toEqual([]);
  });

  it('navigates every section; each body is wrapped for hosting; the stored tab follows', async () => {
    await act(async () => root.render(full()));
    await settle();
    for (const id of ['sets', 'combos', 'assoc', 'overlay']) {
      await click(`[data-testid="hub-nav-${id}"]`);
      const body = q(`[data-testid="hub-tab-${id}"]`);
      expect(body, id).toBeTruthy();
      expect(body!.getAttribute('data-panel-content-type')).toBe(`hub-${id}`);
      expect(body!.dataset.hubHost).toBe('hub');
      expect(useBrowserStore.getState().featureHub.ui.tab).toBe(id);
    }
    await click('[data-testid="hub-nav-overview"]');
    expect(q('[data-testid="hub-overview"]')).toBeTruthy();
  });

  it('the tray shows the class selection (chips, a line per class, +N not here) and its actions', async () => {
    useBrowserStore.setState({ selectedFeatures: [fpRef('3', 'Class 3', '#f59e0b'), fpRef('7', 'Class 7', '#8b5cf6'),
      { ...fpRef('9', 'Class 9', '#000000'), chrom: 'chrOther' }] } as never);
    await act(async () => root.render(full()));
    await settle();
    expect([...host.querySelectorAll<HTMLElement>('[data-testid="hub-tray-chip"]')].map(c => c.dataset.class)).toEqual(['FP3', 'FP7']);
    expect(q('[data-testid="hub-tray-elsewhere"]')?.textContent).toContain('+1 not here');
    expect(q('[data-testid="hub-tray-count"]')?.textContent).toBe('2 classes');
    expect(q('[data-testid="hub-tray-cluster"]')?.textContent).toContain('4 groups');
    expect(q('[data-testid="hub-overview-strip"]')?.textContent).toContain('FP3 · FP7 selected');
    await click('[data-testid="hub-tray-compare-combos"]');
    expect(q('[data-testid="hub-tab-combos"]')).toBeTruthy();
    await act(async () => { host.querySelectorAll<HTMLElement>('[data-testid="hub-tray-chip-remove"]')[0].click(); });
    expect(useBrowserStore.getState().selectedFeatures.map(f => f.id)).toEqual(['7', '9']);
  });

  it('on the meta contig: Sets, Associate and Overlay say why they are disabled, Combinations works, no hits query', async () => {
    useBrowserStore.setState({ chrom: 'meta:pool1', start: 0, end: 3000 } as never);
    expect(META_HIDDEN_PANELS.has('feature-hub')).toBe(false);
    await act(async () => root.render(full()));
    await settle();
    expect(q('[data-testid="hub-nav-sets"]')?.dataset.disabled).toBe('true');
    expect(q('[data-testid="hub-nav-sets"]')?.title).toBe(META_REFUSALS.sets);
    expect(q('[data-testid="hub-nav-assoc"]')?.dataset.disabled).toBe('true');
    expect(q('[data-testid="hub-nav-combos"]')?.dataset.disabled).toBeUndefined();
    await click('[data-testid="hub-nav-sets"]');
    expect(q('[data-testid="hub-tab-sets"] [data-testid="hub-tab-refusal"]')?.textContent).toBe(META_REFUSALS.sets);
    await click('[data-testid="hub-nav-assoc"]');
    expect(q('[data-testid="hub-tab-assoc"] [data-testid="hub-tab-refusal"]')?.textContent).toBe(META_REFUSALS.assoc);
    await click('[data-testid="hub-nav-combos"]');
    expect(q('[data-testid="hub-tab-combos"] [data-testid="hub-tab-refusal"]')).toBeNull();
    expect(q('[data-testid="hub-tab-combos"]')).toBeTruthy();
    expect(requests.filter(r => r.url.endsWith('/api/hub/hits/query'))).toEqual([]);
  });
});

describe('flag on, docked', () => {
  beforeEach(() => setHubWorkspaceEnabled(true, false));

  it('shows the compact strip with Compare\'s sub-strip and the Compare in Hub card; the Overview shows the first Find tab here', async () => {
    useBrowserStore.setState({ featureHub: { ...EMPTY_HUB, ui: { ...EMPTY_HUB.ui, tab: 'overview' } } } as never);
    await act(async () => root.render(<FeatureHubPanel isFullView={false} panelId="hub" />));
    await settle();
    expect(q('[data-testid="hub-panel"]')?.dataset.hubMode).toBe('docked');
    expect([...host.querySelectorAll<HTMLElement>('[data-analysis-tab]')].map(b => b.dataset.analysisTab)).toEqual(['footprints', 'nucleosomes', 'state-rules', 'sets', 'compare']);
    expect(q('[data-testid="hub-tab-footprints"]')?.dataset.hubHost).toBe('docked');
    // The hosted body keeps the panel's content type (tour selectors, tutorial anchors).
    expect(q('[data-testid="hub-tab-footprints"] [data-panel-content-type="footprint-analysis"]')).toBeTruthy();
    expect(q('[data-testid="hub-docked-compare-card"]')).toBeTruthy();
    expect(q('[data-testid="hub-open-full-window"]')).toBeTruthy();
    // The stored tab is not rewritten by showing a fallback.
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('overview');
    await click('[data-analysis-tab="compare"]');
    expect(q('[data-testid="hub-strip-compare"]')).toBeTruthy();
    expect(q('[data-testid="hub-tab-combos"]')).toBeTruthy();
    await click('[data-testid="hub-strip-compare"] [data-analysis-tab="overlay"]');
    expect(q('[data-testid="hub-tab-overlay"]')).toBeTruthy();
    expect(q('[data-analysis-tab="compare"]')?.getAttribute('aria-current')).toBe('page');
    await click('[data-analysis-tab="sets"]');
    expect(q('[data-testid="hub-tab-sets"]')).toBeTruthy();
    expect(q('[data-analysis-tab="sets"]')?.getAttribute('aria-current')).toBe('page');
    expect(q('[data-analysis-tab="compare"]')?.getAttribute('aria-current')).toBeNull();
  });
});
