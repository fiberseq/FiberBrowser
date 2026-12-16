import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const api = vi.hoisted(() => ({ plans: [] as Array<(p: unknown) => void> }));
vi.mock('./api', async () => {
  const actual = await vi.importActual<typeof import('./api')>('./api');
  return {
    ...actual,
    scanAvailable: () => Promise.resolve({ available: true, modules: [{ name: 'fp', experimental: false }, { name: 'peaks', experimental: false }, { name: 'nuc', experimental: false }, { name: 'nfr', experimental: false }] }),
    planScan: () => new Promise(resolve => api.plans.push(resolve)),
    submitScan: vi.fn(),
  };
});
import { ScanDialog } from './ScanDialog';

const PLAN = { scope: 'view', where: 'chrT:0-1000', modules: ['fp'], datasets: [{ datasetId: 'd', label: 'D', scanDataset: 'd' }],
  units: 1, workers: 4, coverage: { fp: { total: 1, precomputed: 0, cached: 0, toCompute: 1, precomputedBy: [] } },
  settingsHashes: { fp: 'abcdef0123' }, experimental: [], cli: { args: [], text: 'fiberhmm-scan', parameters: null, notes: [] } };
let host: HTMLDivElement, root: Root;
beforeEach(() => {
  vi.useFakeTimers();
  api.plans.length = 0;
  useBrowserStore.setState({ chrom: 'chrT', start: 0, end: 1000, minFootprints: 5,
    datasets: [{ id: 'd', label: 'D', data_type: 'bam' } as any],
    panels: [{ id: 'p', contentType: 'dataset', datasetId: 'd', collapsed: false } as any] });
  // The server has confirmed the shown quality filters (the sync hook's job in the app).
  useConfirmedQualityFilters.setState({ key: shownQuality(), revision: 0, pending: 0, failed: null });
  host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host);
});
afterEach(() => { act(() => root.unmount()); host.remove(); vi.useRealTimers(); });

const submit = () => host.querySelector('[data-testid="hub-scan-submit"]') as HTMLButtonElement;
function shownQuality(): string {
  return JSON.stringify((useBrowserStore.getState().activeColormap?.qualityFilters ?? [])
    .filter(f => f.enabled && f.minValue > 0).map(f => ({ layer: f.layer, quality_name: f.qualityName, min_value: f.minValue })));
}

it('nothing is actionable while a quality write is unanswered, failed, or unconfirmed (Codex r2 M7)', async () => {
  useConfirmedQualityFilters.setState({ pending: 1 });
  await act(async () => { root.render(<ScanDialog onClose={() => {}} />); });
  await act(async () => { await vi.advanceTimersByTimeAsync(300); });
  expect(api.plans.length).toBe(0);                          // no plan asked while a write is pending
  await act(async () => { useConfirmedQualityFilters.setState({ pending: 0, failed: 'HTTP 500' }); });
  await act(async () => { await vi.advanceTimersByTimeAsync(300); });
  expect(api.plans.length).toBe(0);
  expect(host.querySelector('[data-testid="hub-scan-quality-unconfirmed"]')).not.toBeNull();
  await act(async () => { useConfirmedQualityFilters.setState({ failed: null, key: null }); });
  await act(async () => { await vi.advanceTimersByTimeAsync(300); });
  expect(api.plans.length).toBe(0);                          // nothing confirmed yet is not "no filters" (Codex r3 M8)
  await act(async () => { useConfirmedQualityFilters.setState({ failed: null, key: 'something else' }); });
  await act(async () => { await vi.advanceTimersByTimeAsync(300); });
  expect(api.plans.length).toBe(0);                          // the confirmed filters are not the shown ones
  await act(async () => { useConfirmedQualityFilters.setState({ key: shownQuality() }); });
  await act(async () => { await vi.advanceTimersByTimeAsync(300); });
  expect(api.plans.length).toBe(1);
});

it('a plan for another read policy is not submitted (Codex r1 M9)', async () => {
  await act(async () => { root.render(<ScanDialog onClose={() => {}} />); });
  await act(async () => { await vi.advanceTimersByTimeAsync(300); });
  await act(async () => { api.plans.shift()!(PLAN); });
  expect(submit().disabled).toBe(false);
  await act(async () => { useBrowserStore.setState({ minFootprints: 0 }); });
  expect(submit().disabled).toBe(true);                       // stale while the new plan is asked
  await act(async () => { await vi.advanceTimersByTimeAsync(300); });
  await act(async () => { api.plans.shift()!(PLAN); });
  expect(submit().disabled).toBe(false);
});

it('the plan says why an opened scan made without Max gap is reused, or why it is not', async () => {
  await act(async () => { root.render(<ScanDialog onClose={() => {}} />); });
  await act(async () => { await vi.advanceTimersByTimeAsync(300); });
  const reused = 'Opened scan cli reused: it was made without Max gap, and no read it kept in these 3 units has a terminal gap above Max gap 500 bp';
  await act(async () => { api.plans.shift()!({ ...PLAN, coverage: { fp: { total: 1, precomputed: 1, cached: 0, toCompute: 0, precomputedBy: ['s'], reuse: reused, notReused: [] } } }); });
  expect(host.querySelector('[data-testid="hub-scan-reuse-fp"]')?.textContent).toBe(reused);
  expect(host.querySelector('[data-testid="hub-scan-not-reused-fp"]')).toBeNull();
  await act(async () => { useBrowserStore.setState({ minFootprints: 0 }); });
  await act(async () => { await vi.advanceTimersByTimeAsync(300); });
  const why = 'cli: a read in chrT:0-25000 has a terminal gap of 900 bp, above Max gap 500 bp: scanned again';
  await act(async () => { api.plans.shift()!({ ...PLAN, coverage: { fp: { total: 1, precomputed: 0, cached: 0, toCompute: 1, precomputedBy: [], reuse: null, notReused: [why] } } }); });
  expect(host.querySelector('[data-testid="hub-scan-reuse-fp"]')).toBeNull();
  expect(host.querySelector('[data-testid="hub-scan-not-reused-fp"]')?.textContent).toBe(why);
});
