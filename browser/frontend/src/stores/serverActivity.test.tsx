/**
 * Server progress visibility tests:
 * - Merging /api/activity entries with client requests & mirrors (no duplicates, server phase/progress wins)
 * - Labels & formatting ("Loading reads… 12,400 / 36,915", "Waiting for another job…",
 *   "Clustering 2 panels… fit 3/8", "Opening Sample A… reading index")
 * - Adaptive polling backoff (1 s when pending, 2 s -> 4 s -> 8 s -> 15 s when idle)
 * - Stall reassurance after >10 s without progress ("Still working (server busy: <label>)")
 * - StartupOverlay (reveal, elapsed timer, determinate bar, Retry button on Failed to fetch)
 * - Remaining 3.1.5 loading-feedback coverage (/api/status, pipeline submit/cancel/retry, consensus download, matrix images)
 */
import { act, createRef } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  ACTIVITY_STALL_MS,
  activityDisplayText,
  activityText,
  beginActivity,
  flushActivities,
  markServerActivityUnreachable,
  panelActivity,
  remapServerActivityPanels,
  resetActivities,
  stallStatusText,
  syncActivity,
  syncServerActivities,
  useActivityStore,
  visibleActivities,
} from './activityStore';
import { useBrowserStore } from './browserStore';
import { useStartupStore } from './startupStore';
import { useServerDatasetsStore } from './serverDatasetsStore';
import { adoptServerDatasetsIfEmpty } from '../utils/adoptServerDatasets';
import { ingestHeartbeatActivity, nextActivityPollDelayMs, POLL_ACTIVE_MS, POLL_IDLE_BACKOFF_MS, resolveServerActivityPanels } from '../hooks/useServerActivity';
import { isQuietRequest, defaultActivityLabel } from '../api/trackedFetch';
import { downloadConsensusExport } from '../api/consensusWorkflow';
import { PanelBusy, ToolbarActivity } from '../components/ActivityFeedback';
import { StartupOverlay } from '../components/StartupOverlay';
import { formatRequestError, isNetworkOrTimeoutError } from '../utils/networkError';
import type { ServerActivityItem } from '../api/activity';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeServerItem(overrides: Partial<ServerActivityItem> = {}): ServerActivityItem {
  return {
    id: 'srv-1',
    kind: 'reads_compact',
    label: 'Loading reads…',
    dataset: 'ds1',
    datasets: ['ds1'],
    panel: null,
    panels: [],
    started: 1_700_000_000,
    started_ms: 1_700_000_000_000,
    elapsed_ms: 1_500,
    phase: 'decoding reads',
    done: 12_400,
    total: 36_915,
    unit: 'reads',
    waiting_on_lock: null,
    background: false,
    ...overrides,
  };
}

describe('server activity merge, formatting, and backoff', () => {
  beforeEach(() => {
    resetActivities();
    useStartupStore.getState().resetStartup();
  });
  afterEach(() => vi.unstubAllGlobals());

  it('formats read progress, lock waits, clustering fit phases, and startup opening phases', () => {
    expect(activityText({
      label: 'Loading reads…',
      serverKind: 'reads_compact',
      phase: 'decoding reads',
      progress: { done: 12_400, total: 36_915, unit: 'reads' },
    })).toBe(`Loading reads… ${(12_400).toLocaleString()} / ${(36_915).toLocaleString()}`);

    expect(activityText({
      label: 'Loading reads…',
      waitingOnLock: 'Waiting for another job…',
      progress: { done: 0, total: 100, unit: 'reads' },
    })).toBe('Waiting for another job…');

    expect(activityText({
      label: 'Clustering 2 panels…',
      serverKind: 'cluster_fit',
      phase: 'fit 3/8',
      progress: { done: 3, total: 8, unit: 'fits' },
    })).toBe('Clustering 2 panels… fit 3/8');

    expect(activityText({
      label: 'Opening Sample A…',
      serverKind: 'initial_position',
      phase: 'reading index',
    })).toBe('Opening Sample A… reading index');
  });

  it('merges server activities into the tracker, superseding generic client mirrors without duplicates', () => {
    const t0 = 1_000_000;
    // Client mirror & request already active for panel A (dataset ds1)
    syncActivity('m:reads:panelA', {
      label: 'Loading reads…',
      scope: ['panelA'],
      rank: 1,
      claims: ['@readtrack#ds1'],
    });
    beginActivity({
      label: 'Loading reads…',
      path: '/api/reads/compact',
      datasetIds: ['ds1'],
      tag: 'readtrack',
      startedAt: t0,
    });
    flushActivities();

    const panels = [{ contentType: 'dataset', datasetId: 'ds1', stateKey: 'panelA' }];
    syncServerActivities(
      [makeServerItem({ id: 'srv-7', dataset: 'ds1', datasets: ['ds1'], done: 12_400, total: 36_915 })],
      item => resolveServerActivityPanels(item, panels),
      t0 + 2_000,
    );

    const visible = visibleActivities(useActivityStore.getState().activities, t0 + 2_500);
    // Only the rich server activity is shown — neither m:reads:panelA nor the raw request duplicates it.
    expect(visible).toHaveLength(1);
    expect(visible[0].id).toBe('srv:srv-7');
    expect(activityText(visible[0])).toBe(`Loading reads… ${(12_400).toLocaleString()} / ${(36_915).toLocaleString()}`);

    const onPanel = panelActivity(useActivityStore.getState().activities, 'panelA', t0 + 2_500);
    expect(onPanel?.id).toBe('srv:srv-7');

    // Clearing from server removes srv:srv-7 cleanly.
    syncServerActivities([], item => resolveServerActivityPanels(item, panels), t0 + 3_000);
    expect(useActivityStore.getState().activities['srv:srv-7']).toBeUndefined();
  });

  it('surfaces server work started outside this page (Python client / other window / startup)', () => {
    const t0 = 500_000;
    const panels = [
      { contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1' },
      { contentType: 'dataset', datasetId: 'ds2', stateKey: 'ds2' },
    ];
    syncServerActivities(
      [makeServerItem({
        id: 'srv-ext',
        kind: 'cluster_fit',
        label: 'Clustering 2 panels…',
        dataset: 'ds1',
        datasets: ['ds1', 'ds2'],
        phase: 'fit 3/8',
        done: 3,
        total: 8,
        unit: 'fits',
        elapsed_ms: 2_000,
      })],
      item => resolveServerActivityPanels(item, panels),
      t0,
    );
    const vis = visibleActivities(useActivityStore.getState().activities, t0);
    expect(vis).toHaveLength(1);
    expect(activityText(vis[0])).toBe('Clustering 2 panels… fit 3/8');
    expect(panelActivity(useActivityStore.getState().activities, 'ds1', t0)?.id).toBe('srv:srv-ext');
    expect(panelActivity(useActivityStore.getState().activities, 'ds2', t0)?.id).toBe('srv:srv-ext');
  });

  it('uses 1 s polling while pending and backs off cleanly when idle', () => {
    expect(nextActivityPollDelayMs({ hasPending: true, consecutiveIdle: 0 })).toBe(POLL_ACTIVE_MS);
    expect(nextActivityPollDelayMs({ hasPending: true, consecutiveIdle: 5 })).toBe(POLL_ACTIVE_MS);
    expect(nextActivityPollDelayMs({ hasPending: false, consecutiveIdle: 1 })).toBe(POLL_IDLE_BACKOFF_MS[0]);
    expect(nextActivityPollDelayMs({ hasPending: false, consecutiveIdle: 2 })).toBe(POLL_IDLE_BACKOFF_MS[1]);
    expect(nextActivityPollDelayMs({ hasPending: false, consecutiveIdle: 3 })).toBe(POLL_IDLE_BACKOFF_MS[2]);
    expect(nextActivityPollDelayMs({ hasPending: false, consecutiveIdle: 4 })).toBe(POLL_IDLE_BACKOFF_MS[3]);
    expect(nextActivityPollDelayMs({ hasPending: false, consecutiveIdle: 99 })).toBe(POLL_IDLE_BACKOFF_MS[3]);
  });

  it('shows "Still working (server busy: <label>)" when pending > 10 s with no server progress, and resets on progress', () => {
    const t0 = 1_000_000;
    const srv = makeServerItem({ id: 'srv-9', label: 'Clustering 2 panels…', phase: 'fit 3/8', done: 3, total: 8 });
    syncServerActivities([srv], () => ['panelA'], t0);

    const act = useActivityStore.getState().activities['srv:srv-9'];
    expect(stallStatusText(act, [srv], t0 + ACTIVITY_STALL_MS - 1)).toBeNull();
    expect(activityDisplayText(act, [srv], t0 + ACTIVITY_STALL_MS)).toBe(
      'Still working (server busy: Clustering 2 panels… fit 3/8)',
    );

    // Progress advances: stall timer resets!
    const srvNext = { ...srv, phase: 'fit 4/8', done: 4 };
    syncServerActivities([srvNext], () => ['panelA'], t0 + ACTIVITY_STALL_MS + 100);
    const updated = useActivityStore.getState().activities['srv:srv-9'];
    expect(stallStatusText(updated, [srvNext], t0 + ACTIVITY_STALL_MS + 5_000)).toBeNull();
    expect(activityDisplayText(updated, [srvNext], t0 + ACTIVITY_STALL_MS + 5_000)).toBe('Clustering 2 panels… fit 4/8');
  });

  it('tracks startup status, pipeline mutations, consensus downloads, and keeps /api/activity quiet', async () => {
    // Startup /api/status is NOT quiet (tracked!)
    expect(isQuietRequest('/api/status')).toBe(false);
    expect(defaultActivityLabel('/api/status')).toBe('Checking the server…');
    // Subsystem status polls remain quiet
    expect(isQuietRequest('/api/dafc/status')).toBe(true);
    expect(isQuietRequest('/api/graph/status')).toBe(true);
    // /api/activity itself is quiet so polling never triggers indicators
    expect(isQuietRequest('/api/activity')).toBe(true);

    // Pipeline: GET list & GET single job poll stay quiet; POST submit/cancel/retry & DELETE are tracked!
    expect(isQuietRequest('/api/pipeline/jobs', { method: 'GET' })).toBe(true);
    expect(isQuietRequest('/api/pipeline/jobs/job123', { method: 'GET' })).toBe(true);
    expect(isQuietRequest('/api/pipeline/jobs', { method: 'POST' })).toBe(false);
    expect(isQuietRequest('/api/pipeline/jobs/job123/cancel', { method: 'POST' })).toBe(false);
    expect(isQuietRequest('/api/pipeline/jobs/job123/retry', { method: 'POST' })).toBe(false);
    expect(isQuietRequest('/api/pipeline/jobs/job123', { method: 'DELETE' })).toBe(false);
    expect(defaultActivityLabel('/api/pipeline/jobs/job123/cancel')).toBe('Cancelling FiberHMM run…');
    expect(defaultActivityLabel('/api/pipeline/jobs/job123/retry')).toBe('Retrying FiberHMM run…');

    // Consensus export downloads through trackedFetch until blob completes
    let resolveBlob!: (r: Response) => void;
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(r => { resolveBlob = r; })));
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const prevCreate = URL.createObjectURL;
    const prevRevoke = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => 'blob:test');
    URL.revokeObjectURL = vi.fn();
    try {
      const p = downloadConsensusExport('job42');
      await Promise.resolve();
      await Promise.resolve();
      flushActivities();
      expect(Object.values(useActivityStore.getState().activities).some(a => a.label === 'Exporting footprint classes…')).toBe(true);
      resolveBlob(new Response(new Blob(['gz']), { status: 200 }));
      await p;
      flushActivities();
      expect(useActivityStore.getState().activities).toEqual({});
      expect(clickSpy).toHaveBeenCalledTimes(1);
    } finally {
      clickSpy.mockRestore();
      URL.createObjectURL = prevCreate;
      URL.revokeObjectURL = prevRevoke;
    }
  });

  it('formats Failed to fetch / timeout into a clear retry message', () => {
    expect(isNetworkOrTimeoutError(new TypeError('Failed to fetch'))).toBe(true);
    expect(isNetworkOrTimeoutError(new DOMException('timed out', 'TimeoutError'))).toBe(true);
    expect(formatRequestError(new TypeError('Failed to fetch'))).toMatch(/Could not reach the FiberBrowser server.*Retry/i);
  });
});

describe('StartupOverlay and determinate PanelBusy rendering', () => {
  let root: Root;
  let host: HTMLDivElement;

  beforeEach(() => {
    vi.useFakeTimers();
    resetActivities();
    useStartupStore.getState().resetStartup();
    useBrowserStore.setState({ exportInProgress: false, datasets: [], panels: [], clusterRefill: true, clusterFocus: {} } as never);
    host = document.createElement('div');
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.useRealTimers();
  });

  it('renders StartupOverlay with live server phase and elapsed time, and clears when datasets arrive', () => {
    act(() => root.render(<StartupOverlay />));
    act(() => {
      useStartupStore.getState().beginHydration();
      useStartupStore.getState().noteStartupDatasets(['Sample A']);
      syncServerActivities([makeServerItem({
        id: 'srv-init',
        kind: 'initial_position',
        label: 'Opening Sample A…',
        phase: 'reading index',
        done: null,
        total: null,
        elapsed_ms: 0,
      })]);
    });
    // Under 250 ms: hidden (no flash for fast standalone launch)
    expect(host.querySelector('[data-testid="startup-overlay"]')).toBeNull();

    act(() => { vi.advanceTimersByTime(1200); });
    const overlay = host.querySelector('[data-testid="startup-overlay"]') as HTMLElement;
    expect(overlay).not.toBeNull();
    expect(host.querySelector('[data-testid="startup-overlay-label"]')!.textContent).toBe('Opening Sample A… reading index');
    expect(host.querySelector('[data-testid="startup-overlay-elapsed"]')!.textContent).toBe('1 s');

    act(() => { useStartupStore.getState().finishHydration(); });
    expect(host.querySelector('[data-testid="startup-overlay"]')).toBeNull();
  });

  it('renders StartupOverlay error state with Retry button on Failed to fetch', () => {
    act(() => root.render(<StartupOverlay />));
    act(() => {
      useStartupStore.getState().setStartupError(formatRequestError(new TypeError('Failed to fetch')));
    });
    expect(host.querySelector('[data-testid="startup-error-message"]')!.textContent).toMatch(/Could not reach the FiberBrowser server/i);
    const btn = host.querySelector('[data-testid="startup-retry-button"]') as HTMLButtonElement;
    expect(btn).not.toBeNull();
    const before = useStartupStore.getState().retryToken;
    act(() => { btn.click(); });
    expect(useStartupStore.getState().retryToken).toBe(before + 1);
    expect(useStartupStore.getState().hydrating).toBe(true);
  });

  it('renders determinate progress bar on PanelBusy and >10 s stall message on ToolbarActivity', () => {
    const bodyRef = createRef<HTMLDivElement>() as React.RefObject<HTMLDivElement>;
    act(() => root.render(<>
      <ToolbarActivity legacy={null} />
      <PanelBusy stateKey="panelA" bodyRef={bodyRef} />
      <div ref={bodyRef} data-panel-body />
    </>));

    act(() => {
      syncServerActivities([makeServerItem({
        id: 'srv-read',
        kind: 'reads_compact',
        label: 'Loading reads…',
        phase: 'decoding reads',
        done: 12_400,
        total: 36_915,
        elapsed_ms: 500,
      })], () => ['panelA']);
      vi.advanceTimersByTime(300);
    });

    const fill = host.querySelector('.fb-busy-bar-fill') as HTMLElement | null;
    expect(fill).not.toBeNull();
    expect(fill!.style.width).toBe('34%');
    expect(host.querySelector('[data-testid="panel-busy"]')!.textContent).toBe(
      `Loading reads… ${(12_400).toLocaleString()} / ${(36_915).toLocaleString()}`,
    );

    // Advance > 10 s with no further server progress updates -> stall reassurance appears!
    act(() => { vi.advanceTimersByTime(10_500); });
    expect(host.querySelector('[data-testid="panel-busy"]')!.textContent).toContain('Still working (server busy:');
    expect(host.querySelector('[data-testid="activity-indicator-label"]')!.textContent).toContain('Still working (server busy:');
  });

  it('keeps startup initial_position off mounted panels so panel read/lock/cluster progress wins', () => {
    const t0 = 1_000_000;
    const panels = [
      { contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1' },
      { contentType: 'dataset', datasetId: 'ds2', stateKey: 'ds2' },
    ];
    const initItem = makeServerItem({
      id: 'srv-init',
      kind: 'initial_position',
      label: 'Opening Sample A…',
      dataset: 'ds1',
      datasets: ['ds1', 'ds2'],
      phase: 'sampling covered regions',
      done: 2,
      total: 6,
      unit: 'regions',
      elapsed_ms: 12_000,
    });
    const readItem = makeServerItem({
      id: 'srv-read',
      kind: 'reads_compact',
      label: 'Loading reads…',
      dataset: 'ds1',
      datasets: ['ds1'],
      phase: 'decoding reads',
      done: 12_400,
      total: 36_915,
      unit: 'reads',
      elapsed_ms: 2_000,
    });
    expect(resolveServerActivityPanels(initItem, panels)).toEqual([]);
    syncServerActivities([initItem, readItem], item => resolveServerActivityPanels(item, panels), t0);
    // Panel ds1 sees its read progress, NOT startup initial_position
    expect(panelActivity(useActivityStore.getState().activities, 'ds1', t0)?.id).toBe('srv:srv-read');
    // Toolbar still lists both activities
    expect(visibleActivities(useActivityStore.getState().activities, t0).map(a => a.id)).toEqual(['srv:srv-init', 'srv:srv-read']);
  });

  it('discards out-of-order snapshots with older revisions, clears stale entries on disconnect, and isolates split panels', async () => {
    const t0 = 2_000_000;
    const panels = [
      { contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1::MAT' },
      { contentType: 'dataset', datasetId: 'ds1', stateKey: 'ds1::PAT' },
    ];
    useBrowserStore.setState({ panels: panels as never, datasets: [] as never });

    // Explicit panel scope is exclusive: MAT work does not bleed onto PAT sharing ds1
    const matOnly = makeServerItem({ id: 'srv-mat', dataset: 'ds1', datasets: ['ds1'], panel: 'ds1::MAT', panels: ['ds1::MAT'], done: 40, total: 100 });
    expect(resolveServerActivityPanels(matOnly, panels)).toEqual(['ds1::MAT']);

    // Monotonic revision ordering: older heartbeat (rev 5) cannot overwrite newer poll (rev 10)
    syncServerActivities([matOnly], item => resolveServerActivityPanels(item, panels), t0, 10);
    expect(useActivityStore.getState().activities['srv:srv-mat']?.progress?.done).toBe(40);
    const staleOlder = makeServerItem({ id: 'srv-mat', dataset: 'ds1', datasets: ['ds1'], panel: 'ds1::MAT', panels: ['ds1::MAT'], done: 10, total: 100 });
    ingestHeartbeatActivity([staleOlder], 5);
    expect(useActivityStore.getState().activities['srv:srv-mat']?.progress?.done).toBe(40);

    // Client request + server job active -> disconnect with clearStale removes srv:* while keeping client request
    const clientHandle = beginActivity({ label: 'Saving…', startedAt: t0 });
    flushActivities();
    markServerActivityUnreachable(false);
    expect(useActivityStore.getState().serverReachable).toBe(false);
    // Remapping panel layout while unreachable must NOT falsely flip serverReachable back to true
    remapServerActivityPanels(item => resolveServerActivityPanels(item, panels));
    expect(useActivityStore.getState().serverReachable).toBe(false);
    markServerActivityUnreachable(true);
    expect(useActivityStore.getState().activities['srv:srv-mat']).toBeUndefined();
    expect(useActivityStore.getState().activities[clientHandle.id]).toBeDefined();
    clientHandle.end();
    flushActivities();

    // Heartbeat dataset adoption must NOT bypass startup hydration or dismiss startup error card
    useServerDatasetsStore.getState().setKey('k1');
    useServerDatasetsStore.getState().setKey('k1'); // steady = true
    useStartupStore.getState().beginHydration();
    expect(await adoptServerDatasetsIfEmpty()).toBe(false);
    useStartupStore.getState().setStartupError('Could not reach server');
    expect(await adoptServerDatasetsIfEmpty()).toBe(false);
  });

  it('resets revision ordering cleanly when server_id changes after a server restart', () => {
    const t0 = 5_000_000;
    syncServerActivities([makeServerItem({ id: 'srv-old', label: 'Old work…' })], () => [], t0, 500, 'inst-aaa');
    expect(useActivityStore.getState().activities['srv:srv-old']).toBeTruthy();

    // Out-of-order lower rev from the SAME server_id is discarded.
    syncServerActivities([], () => [], t0 + 100, 499, 'inst-aaa');
    expect(useActivityStore.getState().activities['srv:srv-old']).toBeTruthy();

    // Server restarts with a new server_id and rev=5 (much lower than 500): accepted immediately.
    syncServerActivities([makeServerItem({ id: 'srv-new', label: 'New work…' })], () => [], t0 + 200, 5, 'inst-bbb');
    expect(useActivityStore.getState().activities['srv:srv-old']).toBeUndefined();
    expect(useActivityStore.getState().activities['srv:srv-new']?.label).toBe('New work…');
  });
});
