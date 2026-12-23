/**
 * The app's own settings and its update check (backend routers/app_info.py, services/app_update.py).
 *
 * Plain fetches, not sharedFetch's: the GitHub token a person pastes must never reach the activity log.
 */

import { trackedFetch } from './trackedFetch';
export interface FiberhmmSelection {
  pip_command?: string;
  packaged: boolean;
  requested: { source: string; path: string | null };
  source: 'env' | 'app' | 'settings' | 'bundled' | 'installed' | 'updated';
  source_label: string;
  root: string | null;
  package_dir: string | null;
  version: string | null;
  bundled: { path: string | null; version: string | null; kind: string };
  requirements: string[];
  missing: string[];
  notices: string[];
  app_choice: { source: 'bundled' | 'custom' | 'updated'; overlay_version?: string; custom_path: string; restart_needed: boolean } | null;
  running?: { available: boolean; version: string | null; path: string | null };
}

export interface AuthStatus {
  gh: { installed: boolean; signed_in: boolean };
  keychain: { name: string; available: boolean; reason: string | null; has_token: boolean };
  device_flow: { configured: boolean };
}

export interface AppInfo {
  version: string;
  packaged: boolean;
  build: { channel?: string; version?: string; build?: string; platform?: string } | null;
  platform: string;
  fiberhmm: FiberhmmSelection;
  updates: {
    check_at_startup: boolean;
    manifest_url: string;
    repo: string;
    channel: string;
    source: 'manifest' | 'github';
    where: string;
    manifest_from: string | null;
    private: boolean;
    disabled: string | null;
    pip_command: string;
    /** The check at startup when Settings haven't set it: on in a packaged app, off in a source run or pip install. */
    check_at_startup_default?: boolean;
    /** Settings set the check at startup (else it follows the kind of run). */
    check_at_startup_set?: boolean;
  };
  auth: AuthStatus | null;
  /** The download size warning (services/http_download.py): bytes in force (0: off), the default, the saved
   *  choice (null: the default), and whether FIBERBROWSER_DOWNLOAD_WARN_BYTES sets it for this run. */
  downloads?: { warn_bytes: number; default: number; saved: number | null; env: boolean };
}

export type UpdateStatus =
  | 'update_available' | 'up_to_date' | 'disabled' | 'auth_required' | 'auth_invalid' | 'not_published' | 'error';

export interface UpdateCheck {
  fiberhmm?: FiberhmmUpdateCheck;
  status: UpdateStatus;
  current: string;
  build: string | null;
  channel: string;
  packaged: boolean;
  platform: string;
  where: string;
  private: boolean;
  message: string | null;
  latest?: string;
  latest_build?: string | null;
  released?: string | null;
  notes?: string | null;
  notes_url?: string | null;
  from?: string | null;
  token_source?: string | null;
  pip_command?: string;
  download?: { name: string; kind: string; size: number | null; sha256: string } | null;
  installable?: boolean;
  install_download?: UpdateCheck['download'];
  cached?: boolean;
}

export interface DownloadStatus {
  state: 'idle' | 'downloading' | 'verifying' | 'ready' | 'restarting' | 'done' | 'error' | 'cancelled';
  mode?: 'install' | 'download';
  fallback?: boolean;
  name?: string;
  version?: string;
  received?: number;
  total?: number | null;
  path?: string | null;
  error?: string | null;
  sha256?: string;
}

async function call<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await trackedFetch(url, { ...(init ?? {}), credentials: 'include', cache: 'no-store' });
  let body: unknown = null;
  try { body = await response.json(); } catch { /* not JSON */ }
  if (!response.ok) {
    const detail = (body as { detail?: unknown; message?: unknown } | null);
    const text = typeof detail?.detail === 'string' ? detail.detail : typeof detail?.message === 'string' ? detail.message : '';
    throw new Error(text || `${response.status} ${response.statusText}`);
  }
  return body as T;
}

const json = (body: unknown): RequestInit => ({
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
});

export const getAppInfo = () => call<AppInfo>('/api/app/info');

export const setFiberhmmChoice = (source: 'bundled' | 'custom', customPath = '') =>
  call<AppInfo & { checked: { path: string; version: string | null; missing: string[] } | null }>(
    '/api/app/fiberhmm', json({ source, custom_path: customPath }));

export const checkForUpdates = ({ startup = false, force = false } = {}) =>
  call<UpdateCheck>(`/api/app/update?startup=${startup ? 1 : 0}&force=${force ? 1 : 0}`);

export const setUpdateSettings = (values: Partial<{ check_at_startup: boolean; manifest_url: string; repo: string }>) =>
  call<AppInfo>('/api/app/update/settings', json(values));

/** The download warning size in bytes (0: no warning; null: the default, 4 GB). */
export const setDownloadSettings = (values: { warn_bytes: number | null }) =>
  call<AppInfo>('/api/app/downloads', json(values));

export const saveGithubToken = (token: string) => call<{ auth: AuthStatus }>('/api/app/update/token', json({ token }));

export const removeGithubToken = () => call<{ auth: AuthStatus }>('/api/app/update/token', { method: 'DELETE' });

export const startUpdateDownload = () => call<DownloadStatus>('/api/app/update/download', { method: 'POST' });

export const getUpdateDownload = () => call<DownloadStatus>('/api/app/update/download');

export const cancelUpdateDownload = () => call<DownloadStatus>('/api/app/update/download/cancel', { method: 'POST' });

export const openUpdateDownload = () => call<{ opened: string }>('/api/app/update/open', { method: 'POST' });

export const startUpdateInstall = () => call<DownloadStatus>('/api/app/update/install', { method: 'POST' });
export const restartUpdateInstall = () => call<DownloadStatus>('/api/app/update/restart', { method: 'POST' });
export const quitForUpdate = () => call<{ success: boolean }>('/api/quit', { method: 'POST' });

export interface FiberhmmUpdateCheck {
  status: 'update_available' | 'up_to_date' | 'disabled' | 'unavailable';
  current: string | null;
  latest?: string;
  packaged: boolean;
  blocked: boolean;
  pip_command: string;
  /** The first FiberHMM version this FiberBrowser was not tested with: nothing at or above it is offered. */
  tested_below?: string;
  /** The person went back to the bundled FiberHMM from this release: offered here, not announced at every start. */
  reverted?: boolean;
  /** A newer release the bundled environment can't run (its Requires-Dist / Requires-Python): never offered. */
  needs_app_update?: { version: string; unmet: string[] };
  /** An overlay installed and selected, waiting for the restart: not offered again meanwhile. */
  pending_restart?: string;
}
export interface FiberhmmUpdateJob {
  state: 'idle' | 'installing' | 'ready' | 'needs_app_update' | 'error' | 'restarting' | 'cancelled' | 'reverting';
  version?: string;
  message?: string;
  /** While installing: the wheel download, then its checks. */
  stage?: 'downloading' | 'checking';
  received?: number;
  /** Content-Length; null when the server does not say. */
  total?: number | null;
  cancelling?: boolean;
  activating?: boolean;
  /** The install this job is (a Cancel names it, so it never stops a retry). */
  install?: number;
  /** An install answer for a request that joined another request's install (it started nothing). */
  joined?: boolean;
}
export const getFiberhmmUpdate = () => call<FiberhmmUpdateJob>('/api/app/fiberhmm/update');
export const installFiberhmmUpdate = () => call<FiberhmmUpdateJob>('/api/app/fiberhmm/install', { method: 'POST' });
export const cancelFiberhmmInstall = (install?: number) =>
  call<FiberhmmUpdateJob>(`/api/app/fiberhmm/install/cancel${install != null ? `?install=${encodeURIComponent(String(install))}` : ''}`, { method: 'POST' });
export const revertFiberhmmUpdate = () => call<FiberhmmUpdateJob>('/api/app/fiberhmm/revert', { method: 'POST' });
export const restartFiberhmmUpdate = () => call<FiberhmmUpdateJob>('/api/app/fiberhmm/restart', { method: 'POST' });
