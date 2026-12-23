/**
 * A page opened before any dataset was loaded (it shows the Welcome card) takes the datasets loaded on the server
 * since (by a script, the command line of another launcher, another tab), as it would have had it opened later:
 * the same `setDatasets` the startup uses. Only an empty page, never one with datasets of its own.
 */
import { getDatasets } from '../api/datasets';
import { getStatus } from '../api/status';
import { useBrowserStore } from '../stores/browserStore';
import { useOpeningStore } from '../stores/openingStore';
import { shouldAdoptServerDatasets, useServerDatasetsStore } from '../stores/serverDatasetsStore';
import { useStartupStore } from '../stores/startupStore';
import { useLaunchUiStore } from './launchSession';
import { sessionRestoresInFlight } from './sessionRestore';
import {
  autoJumpAllowed,
  startupDatasetsGuard,
  startupHydrationsInFlight,
  viewportMoveGeneration,
} from './startupDatasets';

let inflight = false;
const ADOPT_DATASETS_TIMEOUT_MS = 10_000;
const ADOPT_STATUS_TIMEOUT_MS = 5_000;

function busy(): boolean {
  const launch = useLaunchUiStore.getState();
  const startup = useStartupStore.getState();
  return Boolean(
    launch.deciding
    || launch.restoring
    || startup.hydrating
    || startup.error
    || sessionRestoresInFlight() > 0
    || startupHydrationsInFlight() > 0
    || useOpeningStore.getState().opening.length,
  );
}

async function boundedInitialPosition(): Promise<{ chrom: string; start: number; end: number } | null> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), ADOPT_STATUS_TIMEOUT_MS);
  try {
    const status = await getStatus(true, { signal: controller.signal }).catch(() => null);
    return status?.initial_position ?? null;
  } finally {
    clearTimeout(timer);
  }
}

export async function adoptServerDatasetsIfEmpty(): Promise<boolean> {
  const ctx = () => ({ pageDatasets: useBrowserStore.getState().datasets.length, busy: busy(),
    steady: useServerDatasetsStore.getState().steady });
  if (inflight || !shouldAdoptServerDatasets(ctx())) return false;
  inflight = true;
  // Capture navigation and dataset generations BEFORE any async boundary so explicit navigation
  // or a dataset/session change during getDatasets() or getStatus() is never clobbered.
  const startViewportGen = viewportMoveGeneration();
  const dsGuard = startupDatasetsGuard();
  const dsController = new AbortController();
  const dsTimer = setTimeout(() => dsController.abort(), ADOPT_DATASETS_TIMEOUT_MS);
  try {
    let datasets;
    try {
      ({ datasets } = await getDatasets({ signal: dsController.signal }));
    } finally {
      clearTimeout(dsTimer);
    }
    if (!datasets.length || !dsGuard.stillApplies() || !shouldAdoptServerDatasets(ctx())) return false;
    const renderMode = typeof window !== 'undefined'
      && Boolean((window as unknown as { __FIBERBROWSER_RENDER_MODE?: boolean }).__FIBERBROWSER_RENDER_MODE);
    let targetPos: { chrom: string; start: number; end: number } | null = null;
    if (!renderMode && autoJumpAllowed(startViewportGen)) {
      targetPos = await boundedInitialPosition();
      if (!dsGuard.stillApplies() || !shouldAdoptServerDatasets(ctx())) return false;
    }
    // Apply the read-covered viewport BEFORE mounting datasets so newly created panels fetch
    // directly at the read locus instead of firing a wasted read request on the default empty locus.
    if (targetPos && !renderMode && autoJumpAllowed(startViewportGen)) {
      const now = useBrowserStore.getState();
      if (now.chrom !== targetPos.chrom || now.start !== targetPos.start || now.end !== targetPos.end) {
        now.setViewport(targetPos.chrom, targetPos.start, targetPos.end);
      }
    }
    useBrowserStore.getState().setDatasets(datasets);
    return true;
  } catch {
    return false;
  } finally {
    inflight = false;
  }
}
