/**
 * Server-side activity polling API (`GET /api/activity`).
 *
 * The backend answers lock-free directly on its asyncio event loop without
 * touching state or BAM locks. Requests are marked quiet/background so polling
 * never creates its own loading indicator or delays foreground-idle hooks.
 */
import { trackedFetch } from './trackedFetch';

export interface ServerActivityItem {
  id: string;
  kind: string;
  label: string;
  dataset: string | null;
  datasets: string[];
  panel: string | null;
  panels: string[];
  started: number;
  started_ms: number;
  elapsed_ms: number;
  phase: string | null;
  done: number | null;
  total: number | null;
  unit: string | null;
  waiting_on_lock: string | null;
  background?: boolean;
}

export interface ServerActivityResponse {
  activities: ServerActivityItem[];
  rev: number;
  server_id?: string;
  server_time_ms: number;
}

export async function getServerActivity(signal?: AbortSignal): Promise<ServerActivityResponse> {
  const response = await trackedFetch('/api/activity', {
    credentials: 'include',
    priority: 'low',
    activity: { quiet: true, background: true },
    signal,
  });
  if (!response.ok) {
    throw new Error(`Activity request failed (${response.status})`);
  }
  const body = await response.json();
  return {
    activities: Array.isArray(body?.activities) ? body.activities : [],
    rev: typeof body?.rev === 'number' ? body.rev : 0,
    ...(typeof body?.server_id === 'string' && body.server_id ? { server_id: body.server_id } : {}),
    server_time_ms: typeof body?.server_time_ms === 'number' ? body.server_time_ms : Date.now(),
  };
}
