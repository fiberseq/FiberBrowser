import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AppInfo, DownloadStatus, UpdateCheck, FiberhmmUpdateJob } from '../../api/appUpdate';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let check: UpdateCheck;
let info: AppInfo;
let download: DownloadStatus = { state: 'idle' };
const calls: string[] = [];
let saveError: Error | null = null;
let releaseSave: (() => void) | null = null;
let holdSave = false;
let fiberJob: FiberhmmUpdateJob = { state: 'idle' };
let holdFiberInstall = false;
let releaseFiberInstall: ((job: FiberhmmUpdateJob) => void) | null = null;

vi.mock('../../api/appUpdate', () => ({
  checkForUpdates: vi.fn(async (o: { startup?: boolean; force?: boolean }) => { calls.push(`check:${o.startup ? 'startup' : 'manual'}`); return check; }),
  getUpdateDownload: vi.fn(async () => download),
  startUpdateDownload: vi.fn(async () => { calls.push('download'); download = { state: 'done', name: 'FiberBrowser-3.0.1-arm64.dmg', path: '/tmp/Downloads/FiberBrowser-3.0.1-arm64.dmg' }; return { state: 'downloading', received: 0, total: 100 }; }),
  cancelUpdateDownload: vi.fn(async () => { calls.push('cancel'); download = { ...download, state: 'cancelled', error: 'Cancelled.' }; return download; }),
  openUpdateDownload: vi.fn(async () => { calls.push('open'); return { opened: 'x' }; }),
  startUpdateInstall: vi.fn(async () => { calls.push('install'); return { state: 'downloading', mode: 'install', name: 'update.zip' }; }),
  restartUpdateInstall: vi.fn(async () => { calls.push('restart'); return { ...download, state: 'restarting' }; }),
  quitForUpdate: vi.fn(async () => { calls.push('quit'); return { success: true }; }),
  getFiberhmmUpdate: vi.fn(async () => fiberJob),
  installFiberhmmUpdate: vi.fn(async () => {
    calls.push('fiberhmm-install');
    if (holdFiberInstall) return new Promise<FiberhmmUpdateJob>(resolve => { releaseFiberInstall = resolve; });
    return fiberJob;
  }),
  cancelFiberhmmInstall: vi.fn(async (install?: number) => { calls.push(`fiberhmm-cancel:${install}`); fiberJob = { state: 'cancelled', message: 'FiberHMM update cancelled. Nothing was changed.' }; return fiberJob; }),
  revertFiberhmmUpdate: vi.fn(async () => { calls.push('fiberhmm-revert'); return { state: 'ready', message: 'Bundled FiberHMM selected. Restart FiberBrowser to use it.' }; }),
  restartFiberhmmUpdate: vi.fn(async () => { calls.push('fiberhmm-restart'); return { state: 'restarting' }; }),
  getAppInfo: vi.fn(async () => info),
  setFiberhmmChoice: vi.fn(async (source: string, path: string) => { calls.push(`fiberhmm:${source}:${path}`); return { ...info, checked: { path, version: '3.0.0', missing: ['the extra engine'] } }; }),
  setUpdateSettings: vi.fn(async (values: Record<string, unknown>) => { calls.push(`settings:${JSON.stringify(values)}`); return { ...info, updates: { ...info.updates, ...values } }; }),
  saveGithubToken: vi.fn(async () => { calls.push('token'); return { auth: info.auth }; }),
  removeGithubToken: vi.fn(async () => ({ auth: info.auth })),
}));

vi.mock('../../hooks/useAutoSave', () => ({ autoSaveNow: vi.fn(async () => {
  calls.push('save');
  if (holdSave) await new Promise<void>(resolve => { releaseSave = resolve; });
  if (saveError) throw saveError;
}) }));
vi.mock('../../utils/launchSession', async orig => ({
  ...(await orig<typeof import('../../utils/launchSession')>()),
  markUpdateRestart: vi.fn(async (pending: boolean) => { calls.push(`reopen:${pending}`); }),
}));

import { AppUpdateHost, resetStartupCheckForTests, STARTUP_CHECK_DELAY_MS, updateSummary } from './AppUpdateHost';
import { useAppUpdateStore } from './appUpdateStore';
import { useFiberhmmUpdateStore } from './fiberhmmUpdateStore';
import { AppSettings } from '../controls/sidebar/analysis/AppSettings';
import { useBrowserStore } from '../../stores/browserStore';
import { runAppCommand } from '../../utils/appCommands';

const available: UpdateCheck = {
  status: 'update_available', current: '3.0.0', build: '20261001.1200', channel: 'lab', packaged: true,
  platform: 'macos-arm64', where: 'example-lab/FiberBrowser-private', private: true, message: null, latest: '3.0.1',
  latest_build: '20261005.1432', notes: 'Faster Find classes.', notes_url: 'https://example.org/notes',
  token_source: 'GitHub CLI', download: { name: 'FiberBrowser-3.0.1-arm64.dmg', kind: 'dmg', size: 190e6, sha256: 'a'.repeat(64) },
};

function appInfo(over: Partial<AppInfo> = {}): AppInfo {
  return {
    version: '3.0.0', packaged: true, build: { channel: 'lab', version: '3.0.0' }, platform: 'macos-arm64',
    fiberhmm: {
      pip_command: 'pip install -U "fiberhmm[consensus]>=3.2.2,<4"',
      packaged: true, requested: { source: 'app', path: '/src/Release' }, source: 'bundled', source_label: 'bundled with the app',
      root: null, package_dir: '/Applications/FiberBrowser.app/Contents/Resources/fiberhmm', version: '3.0.0',
      bundled: { path: '/Applications/FiberBrowser.app/Contents/Resources/fiberhmm', version: '3.0.0', kind: 'bundled' },
      requirements: ['FiberHMM 3.0 core'], missing: [],
      notices: ['Custom FiberHMM at /src/Release lacks the extra engine; using the bundled FiberHMM 3.0.0.'],
      app_choice: { source: 'custom', custom_path: '/src/Release', restart_needed: false },
      running: { available: true, version: '3.0.0', path: '/Applications/FiberBrowser.app/Contents/Resources/fiberhmm' },
    },
    updates: {
      check_at_startup: true, manifest_url: '', repo: '', channel: 'lab', source: 'github',
      where: 'example-lab/FiberBrowser-private or example-user/FiberBrowser', manifest_from: null, private: true, disabled: null,
      pip_command: 'pip install -U fiberbrowser',
    },
    auth: { gh: { installed: false, signed_in: false }, keychain: { name: 'macOS Keychain', available: true, reason: null, has_token: false }, device_flow: { configured: false } },
    ...over,
  };
}

let root: Root;
let host: HTMLDivElement;
const text = () => host.textContent ?? '';
const flush = async () => { for (let i = 0; i < 5; i++) await act(async () => { await Promise.resolve(); }); };
const click = async (el: Element | null | undefined) => { expect(el).toBeTruthy(); await act(async () => { (el as HTMLElement).click(); }); await flush(); };
const button = (label: string) => [...host.querySelectorAll('button')].find(b => b.textContent?.includes(label));

beforeEach(() => {
  calls.length = 0;
  fiberJob = { state: 'idle' }; holdFiberInstall = false; releaseFiberInstall = null;
  useFiberhmmUpdateStore.setState({ job: { state: 'idle' }, error: null, restartBusy: false });
  saveError = null; releaseSave = null; holdSave = false;
  download = { state: 'idle' };
  check = available;
  info = appInfo();
  resetStartupCheckForTests();
  useAppUpdateStore.setState({ dialogOpen: false, check: null, checking: false, error: null, download: { state: 'idle' }, bannerDismissed: false, openError: null });
  useBrowserStore.setState({ publicMode: false });
  host = document.createElement('div');
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.useRealTimers();
});

describe('update check in the window', () => {
  it('runs the quiet check once at startup and shows a banner, then the dialog with notes and a verified download', async () => {
    vi.useFakeTimers();
    await act(async () => { root.render(<AppUpdateHost />); });
    expect(calls).toEqual([]);
    await act(async () => { vi.advanceTimersByTime(STARTUP_CHECK_DELAY_MS + 10); });
    vi.useRealTimers();
    await flush();
    expect(calls).toEqual(['check:startup']);
    expect(host.querySelector('[data-testid="app-update-banner"]')?.textContent).toContain('FiberBrowser 3.0.1 is available (you have 3.0.0).');
    await click(button('View'));
    const dialog = host.querySelector('[data-testid="app-update-dialog"]');
    expect(dialog?.textContent).toContain('Faster Find classes.');
    expect(dialog?.querySelector('a[href="https://example.org/notes"]')).toBeTruthy();
    expect(text()).toContain('checked against its sha256 before it opens');
    expect(text()).toContain('signed in with GitHub CLI');
    await click(host.querySelector('[data-testid="app-update-download"]'));
    expect(calls).toContain('download');
    await act(async () => { useAppUpdateStore.setState({ download: { state: 'done', name: 'FiberBrowser-3.0.1-arm64.dmg', sha256: 'a'.repeat(64), path: '/tmp/Downloads/FiberBrowser-3.0.1-arm64.dmg' } }); });
    await flush();
    expect(text()).toContain('Downloaded and verified');
    await click(host.querySelector('[data-testid="app-update-open"]'));
    expect(calls).toContain('open');
  });


  it('offers install and download, shows progress, then saves before restart and quit', async () => {
    vi.useFakeTimers();
    check = { ...available, installable: true, install_download: { name: 'update.zip', kind: 'zip', size: 100, sha256: 'b'.repeat(64) } };
    await act(async () => { root.render(<AppUpdateHost />); useAppUpdateStore.setState({ check, dialogOpen: true }); });
    expect(host.querySelector('[data-testid="app-update-download"]')).toBeTruthy();
    await click(host.querySelector('[data-testid="app-update-install"]'));
    expect(text()).toContain('Downloading…');
    expect(calls).toEqual(['install']);
    download = { state: 'verifying', mode: 'install', name: 'update.zip' };
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(text()).toContain('Verifying checksum and signature');
    holdSave = true;
    download = { state: 'ready', mode: 'install', name: 'update.zip' };
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(text()).toContain('Ready. Saving session');
    expect(calls).toEqual(['install', 'save']);
    await act(async () => { releaseSave?.(); });
    await flush();
    expect(calls).toEqual(['install', 'save', 'reopen:true', 'restart', 'quit']);
    expect(text()).toContain('Restarting FiberBrowser');
  });

  it('cancels while session saving and never restarts', async () => {
    vi.useFakeTimers();
    check = { ...available, installable: true, install_download: { name: 'update.zip', kind: 'zip', size: 100, sha256: 'b'.repeat(64) } };
    await act(async () => { root.render(<AppUpdateHost />); useAppUpdateStore.setState({ check, dialogOpen: true }); });
    await click(host.querySelector('[data-testid="app-update-install"]'));
    holdSave = true;
    download = { state: 'ready', mode: 'install', name: 'update.zip' };
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    await click(button('Cancel'));
    await act(async () => { releaseSave?.(); });
    await flush();
    expect(calls).toContain('cancel');
    expect(calls).not.toContain('restart');
    expect(text()).toContain('Cancelled.');
  });

  it('blocks restart on a failed save, explains the error, and allows retry', async () => {
    vi.useFakeTimers();
    check = { ...available, installable: true, install_download: { name: 'update.zip', kind: 'zip', size: 100, sha256: 'b'.repeat(64) } };
    await act(async () => { root.render(<AppUpdateHost />); useAppUpdateStore.setState({ check, dialogOpen: true }); });
    saveError = new Error('Session storage is full');
    await click(host.querySelector('[data-testid="app-update-install"]'));
    download = { state: 'ready', mode: 'install', name: 'update.zip' };
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(text()).toContain('Session storage is full');
    expect(calls).not.toContain('restart');
    saveError = null;
    await click(button('Retry restart'));
    expect(calls.slice(-4)).toEqual(['save', 'reopen:true', 'restart', 'quit']);
  });


  it('resumes progress after reopening the update dialog', async () => {
    vi.useFakeTimers();
    check = { ...available, installable: true, install_download: { name: 'update.zip', kind: 'zip', size: 100, sha256: 'b'.repeat(64) } };
    download = { state: 'verifying', mode: 'install', name: 'update.zip' };
    await act(async () => { root.render(<AppUpdateHost />); useAppUpdateStore.getState().openDialog(false); });
    await flush();
    expect(text()).toContain('Verifying checksum and signature');
    download = { ...download, state: 'ready' };
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(calls.slice(-4)).toEqual(['save', 'reopen:true', 'restart', 'quit']);
  });

  it('shows verification failure while keeping the DMG fallback available', async () => {
    await act(async () => {
      root.render(<AppUpdateHost />);
      useAppUpdateStore.setState({ check: { ...available, installable: true }, dialogOpen: true,
        download: { state: 'done', mode: 'download', fallback: true, name: available.download!.name,
          error: 'Install failed: spctl assessment failed. The disk image has been opened.' } });
    });
    expect(text()).toContain('spctl assessment failed');
    expect(host.querySelector('[data-testid="app-update-open"]')).toBeTruthy();
    expect(host.querySelector('[data-testid="app-update-install"]')).toBeNull();
  });

  it('keeps source and pip runs on the pip command without install or download', async () => {
    await act(async () => {
      root.render(<AppUpdateHost />);
      useAppUpdateStore.setState({ check: { ...available, packaged: false, download: null, pip_command: 'pip install -U fiberbrowser' }, dialogOpen: true });
    });
    expect(text()).toContain('pip install -U fiberbrowser');
    expect(host.querySelector('[data-testid="app-update-install"]')).toBeNull();
    expect(host.querySelector('[data-testid="app-update-download"]')).toBeNull();
  });

  it('does not offer to open an earlier release downloaded before a newer check', async () => {
    await act(async () => { root.render(<AppUpdateHost />); });
    await act(async () => {
      useAppUpdateStore.setState({ dialogOpen: true, check: { ...available, latest: '3.0.2', download: { ...available.download!, name: 'FiberBrowser-3.0.2-arm64.dmg', sha256: 'b'.repeat(64) } },
        download: { state: 'done', name: 'FiberBrowser-3.0.1-arm64.dmg', sha256: 'a'.repeat(64), path: '/x/FiberBrowser-3.0.1-arm64.dmg' } });
    });
    expect(host.querySelector('[data-testid="app-update-open"]')).toBeNull();
    expect(host.querySelector('[data-testid="app-update-download"]')?.textContent).toContain('Download 3.0.2');
  });

  it('says to sign in when a private channel has no GitHub access, never silently', async () => {
    check = { ...available, status: 'auth_required', latest: undefined, download: null,
      message: 'Sign in to check for lab updates: sign in with the GitHub CLI (gh auth login) or add a read-only GitHub token in Settings > Updates.' };
    await act(async () => { root.render(<AppUpdateHost />); });
    await act(async () => { await useAppUpdateStore.getState().runCheck({ startup: true }); });
    expect(host.querySelector('[data-testid="app-update-banner"]')?.textContent).toContain('Sign in to check for lab updates');
  });

  it('shows nothing when the check is turned off, and the menu command opens the dialog', async () => {
    check = { ...available, status: 'disabled', message: 'The check at startup is turned off.', download: null, latest: undefined };
    await act(async () => { root.render(<AppUpdateHost />); });
    await act(async () => { await useAppUpdateStore.getState().runCheck({ startup: true }); });
    expect(host.querySelector('[data-testid="app-update-banner"]')).toBeNull();
    check = { ...available, status: 'up_to_date', download: null };
    await act(async () => { expect(runAppCommand('check-updates')).toBe(true); });
    await flush();
    expect(calls).toContain('check:manual');
    expect(host.querySelector('[data-testid="app-update-summary"]')?.textContent).toBe('FiberBrowser 3.0.0 is up to date (lab channel).');
  });

  it('is not offered on a public server', () => {
    useBrowserStore.setState({ publicMode: true });
    expect(runAppCommand('check-updates')).toBe(false);
  });

  it('sums up a lab rebuild of the same version by its build', () => {
    expect(updateSummary({ ...available, latest: '3.0.0' })).toBe('FiberBrowser 3.0.0 (build 20261005.1432) is available (you have 3.0.0).');
  });
});

describe('FiberHMM & Updates settings', () => {
  const openSection = async () => {
    localStorage.setItem('fiberhmm_sidebar_analysis.app_collapsed', '0');
    await act(async () => { root.render(<AppSettings />); });
    await flush();
  };

  it('shows which FiberHMM is in use, the fallback notice and the bundled/custom choice', async () => {
    await openSection();
    expect(host.querySelector('[data-testid="app-fiberhmm-in-use"]')?.textContent).toContain('In use: FiberHMM 3.0.0 · bundled with the app');
    expect(text()).toContain('Custom FiberHMM at /src/Release lacks the extra engine; using the bundled FiberHMM 3.0.0.');
    const select = host.querySelector('[data-testid="app-fiberhmm-choice"]') as HTMLSelectElement;
    expect(select.value).toBe('custom');
    expect((host.querySelector('[data-testid="app-fiberhmm-path"]') as HTMLInputElement).value).toBe('/src/Release');
    await click(button('Use'));
    expect(calls).toContain('fiberhmm:custom:/src/Release');
    expect(text()).toContain("That FiberHMM lacks the extra engine; the app will keep using its bundled FiberHMM.");
  });

  it('asks to sign in for a private channel, keeps the token out of the page and has the privacy note', async () => {
    await openSection();
    expect(text()).toContain('Sign in to check for lab updates: run gh auth login, or paste a read-only GitHub token below.');
    expect((host.querySelector('input[type="password"]') as HTMLInputElement)).toBeTruthy();
    expect(text()).toContain('Privacy: a check is a plain request for the update manifest');
    const toggle = host.querySelector('[data-setting-id="app.update-check-startup"] input[type="checkbox"]') as HTMLInputElement;
    expect(toggle.checked).toBe(true);
    await click(toggle);
    expect(calls).toContain('settings:{"check_at_startup":false}');
  });

  it('a source run explains its own rules instead of the app choice', async () => {
    info = appInfo({ packaged: false, auth: null });
    info.fiberhmm = { ...info.fiberhmm, packaged: false, source: 'settings', notices: [], app_choice: null };
    info.updates = { ...info.updates, private: false };
    await openSection();
    expect(host.querySelector('[data-testid="app-fiberhmm-choice"]')).toBeNull();
    expect(text()).toContain('from browser_settings.json');
    expect(text()).toContain('pip install -U "fiberhmm[consensus]>=3.2.2,<4"');
  });
});


describe('independent FiberHMM updates', () => {
  it('bounds long update dialogs to the viewport with an independently scrolling body', async () => {
    await act(async () => {
      root.render(<AppUpdateHost />);
      useAppUpdateStore.setState({ dialogOpen: true, check: { ...available, notes: 'Long release notes\n'.repeat(1000) } });
    });
    const dialog = host.querySelector('[data-testid="app-update-dialog"]')!;
    expect(dialog.classList.contains('max-h-[calc(100dvh-2rem)]')).toBe(true);
    expect(dialog.classList.contains('flex-col')).toBe(true);
    const body = host.querySelector('[data-testid="app-update-content"]')!;
    expect(body.classList.contains('min-h-0')).toBe(true);
    expect(body.classList.contains('overflow-y-auto')).toBe(true);
    expect(body.querySelector('button')?.textContent).toBeTruthy();
    expect(dialog.querySelector('[aria-label="Close software update"]')).toBeTruthy();
  });

  const offer = () => {
    check = { ...available, status: 'up_to_date', fiberhmm: {
      status: 'update_available', current: '3.0.3', latest: '3.1.0', packaged: true, blocked: false,
      pip_command: 'pip install -U "fiberhmm[consensus]>=3.2.2,<4"',
    } };
    info.fiberhmm = { ...info.fiberhmm, requested: { source: 'bundled', path: null }, source: 'bundled',
      app_choice: { source: 'bundled', custom_path: '', restart_needed: false }, notices: [] };
  };

  it('announces a FiberHMM release even when FiberBrowser is current, and renders installing then needs-app-update', async () => {
    offer();
    holdFiberInstall = true;
    await act(async () => { root.render(<AppUpdateHost />); });
    await act(async () => { await useAppUpdateStore.getState().runCheck(); });
    expect(text()).toContain('FiberHMM 3.1.0 is available');
    await click(button('View'));
    await click(button('Update FiberHMM to 3.1.0'));
    expect(text()).toContain('Downloading FiberHMM');
    expect((button('Update FiberHMM to 3.1.0') as HTMLButtonElement).disabled).toBe(true);
    await act(async () => { releaseFiberInstall?.({ state: 'needs_app_update', message: 'FiberHMM 3.1.0 needs a newer FiberBrowser app; update the app' }); });
    await flush();
    expect(text()).toContain('needs a newer FiberBrowser app; update the app');
    expect(button('Restart FiberBrowser')).toBeUndefined();
  });

  it('shows the wheel download in bytes and cancels it', async () => {
    offer();
    holdFiberInstall = true;
    await act(async () => { root.render(<AppUpdateHost />); });
    await act(async () => { await useAppUpdateStore.getState().runCheck(); });
    await click(button('View'));
    await click(button('Update FiberHMM to 3.1.0'));
    await act(async () => { releaseFiberInstall?.({ state: 'installing', version: '3.1.0', stage: 'downloading', received: 1_200_000, total: 3_900_000, install: 4 }); });
    await flush();
    expect(text()).toContain('Downloading FiberHMM 3.1.0');
    expect(text()).toContain('1.2 / 3.9 MB completed');
    expect(document.querySelector('[data-testid="fiberhmm-install"] [role="progressbar"]')?.getAttribute('aria-valuenow')).toBe('31');
    await click(button('Cancel'));
    await flush();
    expect(calls).toContain('fiberhmm-cancel:4');
    expect(text()).toContain('FiberHMM update cancelled. Nothing was changed.');
  });

  it('a Cancel pressed before the server names the install waits for it, never sent unqualified (audit 63 g1)', async () => {
    offer();
    holdFiberInstall = true;
    await act(async () => { root.render(<AppUpdateHost />); });
    await act(async () => { await useAppUpdateStore.getState().runCheck(); });
    await click(button('View'));
    await click(button('Update FiberHMM to 3.1.0'));
    await click(button('Cancel'));                     // the optimistic "installing": no install id yet
    await flush();
    expect(calls.filter(c => c.startsWith('fiberhmm-cancel'))).toEqual([]);
    await act(async () => { releaseFiberInstall?.({ state: 'installing', version: '3.1.0', stage: 'downloading', received: 0, total: null, install: 7 }); });
    await flush();
    expect(calls.filter(c => c.startsWith('fiberhmm-cancel'))).toEqual(['fiberhmm-cancel:7']);
    expect(text()).toContain('FiberHMM update cancelled. Nothing was changed.');
  });

  it('does not announce a FiberHMM release the person reverted from, and names one that needs a newer app', async () => {
    offer();
    check.fiberhmm = { ...check.fiberhmm!, reverted: true, needs_app_update: { version: '3.9.0', unmet: ['numpy>=9'] } };
    await act(async () => { root.render(<AppUpdateHost />); });
    await act(async () => { await useAppUpdateStore.getState().runCheck(); });
    expect(host.querySelector('[data-testid="app-update-banner"]')).toBeNull();
    await act(async () => { useAppUpdateStore.getState().openDialog(false); });
    await flush();
    expect(text()).toContain('FiberHMM 3.1.0 is available');
    expect(text()).toContain('You went back to the bundled FiberHMM from 3.1.0.');
    expect(text()).toContain('FiberHMM 3.9.0 needs a newer FiberBrowser app.');
    expect(button('Update FiberHMM to 3.1.0')).toBeTruthy();
  });

  it('shows active overlay and revert in Settings, then saves the session before restart and quit', async () => {
    offer();
    info.fiberhmm = { ...info.fiberhmm, source: 'updated', version: '3.1.0',
      app_choice: { source: 'updated', custom_path: '', overlay_version: '3.1.0', restart_needed: false } };
    localStorage.setItem('fiberhmm_sidebar_analysis.app_collapsed', '0');
    await act(async () => { root.render(<AppSettings />); });
    await flush();
    expect(text()).toContain('FiberHMM in use: updated 3.1.0');
    await click(button('Use bundled FiberHMM'));
    expect(calls).toContain('fiberhmm-revert');
    expect(text()).toContain('Bundled FiberHMM selected');
    await click(button('Restart FiberBrowser'));
    expect(calls.slice(-4)).toEqual(['save', 'reopen:true', 'fiberhmm-restart', 'quit']);
  });

  it('holds the restart handoff until the durable save finishes and retains a retry on save failure', async () => {
    offer(); holdSave = true;
    fiberJob = { state: 'ready', message: 'FiberHMM update saved.' };
    await act(async () => { root.render(<AppUpdateHost />); });
    await act(async () => { useAppUpdateStore.getState().openDialog(); });
    await flush();
    await click(button('Restart FiberBrowser'));
    expect(calls).toContain('save');
    expect(calls).not.toContain('fiberhmm-restart');
    saveError = new Error('disk full');
    await act(async () => { releaseSave?.(); });
    await flush();
    expect(text()).toContain('Could not restart');
    expect(calls).not.toContain('quit');
    expect(calls).toContain('reopen:false');
    holdSave = false; saveError = null;
    await click(button('Restart FiberBrowser'));
    expect(calls.slice(-4)).toEqual(['save', 'reopen:true', 'fiberhmm-restart', 'quit']);
  });

  it('shows a compatible pip command without install controls for source runs', async () => {
    offer();
    check.fiberhmm!.packaged = false;
    await act(async () => { root.render(<AppUpdateHost />); });
    await act(async () => { useAppUpdateStore.getState().openDialog(); });
    await flush();
    expect(text()).toContain('pip install -U "fiberhmm[consensus]>=3.2.2,<4"');
    expect(button('Update FiberHMM to')).toBeUndefined();
  });

  it.each(['custom', 'env'])('respects %s source precedence', async source => {
    offer();
    if (source === 'custom') info.fiberhmm.app_choice!.source = 'custom';
    else info.fiberhmm.requested.source = 'env';
    await act(async () => { root.render(<AppUpdateHost />); });
    await act(async () => { useAppUpdateStore.getState().openDialog(); });
    await flush();
    expect(text()).toContain('takes precedence');
    expect(button('Update FiberHMM to')).toBeUndefined();
    expect(button('Use bundled FiberHMM')).toBeUndefined();
  });
});
