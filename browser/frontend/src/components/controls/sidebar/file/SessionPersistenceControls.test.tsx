import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const fetchApiResponse = vi.fn();
vi.mock('../../../../api/sharedFetch', () => ({ fetchApiResponse: (...args: unknown[]) => fetchApiResponse(...args) }));
vi.mock('./LabSessionShelf', () => ({ LabSessionShelf: () => null }));

import { SessionPersistenceControls } from './SessionPersistenceControls';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

describe('New Independent Workspace', () => {
  let container: HTMLDivElement;
  let root: Root;
  let opened: Array<string | URL | undefined>;
  let tab: { location: { href: string }; close: ReturnType<typeof vi.fn> };

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    opened = [];
    tab = { location: { href: '' }, close: vi.fn() };
    vi.spyOn(window, 'open').mockImplementation(((url?: string | URL) => {
      opened.push(url);
      return tab as unknown as Window;
    }) as typeof window.open);
    fetchApiResponse.mockReset();
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    delete (window as any).__FIBERBROWSER_LAB__;
    vi.restoreAllMocks();
  });

  const click = async () => {
    await act(async () => {
      (container.querySelector('[data-testid="new-workspace"]') as HTMLButtonElement).click();
    });
  };

  it('opens /?workspace=new on a personal server', async () => {
    act(() => root.render(<SessionPersistenceControls setError={vi.fn()} />));
    await click();
    expect(opened).toEqual(['/?workspace=new']);
    expect(fetchApiResponse).not.toHaveBeenCalled();
  });

  it('starts it with a POST on a lab server (a page load never creates one there)', async () => {
    (window as any).__FIBERBROWSER_LAB__ = { user: 'alice', role: 'member', auth: 'accounts', anonymous: false, jobs: false };
    fetchApiResponse.mockResolvedValue(new Response(JSON.stringify({ success: true, id: 'ws-x', url: '/?workspace=ws-abcdefghijklmnop' }),
      { status: 200 }));
    act(() => root.render(<SessionPersistenceControls setError={vi.fn()} />));
    await click();
    expect(fetchApiResponse).toHaveBeenCalledWith('/api/workspaces', { method: 'POST' });
    expect(opened).toEqual(['']);
    expect(tab.location.href).toContain('/?workspace=ws-abcdefghijklmnop');
  });

  it('closes the blank tab and reports a refusal', async () => {
    (window as any).__FIBERBROWSER_LAB__ = { user: 'alice', role: 'member', auth: 'accounts', anonymous: false, jobs: false };
    fetchApiResponse.mockResolvedValue(new Response(JSON.stringify({ detail: 'This server already has 8 workspaces open.' }),
      { status: 503 }));
    const setError = vi.fn();
    act(() => root.render(<SessionPersistenceControls setError={setError} />));
    await click();
    expect(tab.close).toHaveBeenCalled();
    expect(setError).toHaveBeenCalledWith('This server already has 8 workspaces open.');
  });
});

describe('New Window', () => {
  let container: HTMLDivElement;
  let root: Root;
  let opened: Array<string | URL | undefined>;
  let tab: { closed: boolean; opener: unknown; document: { title: string; body: { textContent: string } };
    location: { href: string }; close: ReturnType<typeof vi.fn> } | null;

  beforeEach(() => {
    vi.useFakeTimers();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    opened = [];
    tab = { closed: false, opener: window, document: { title: '', body: { textContent: '' } }, location: { href: '' }, close: vi.fn() };
    vi.spyOn(window, 'open').mockImplementation(((url?: string | URL) => {
      opened.push(url);
      return tab as unknown as Window;
    }) as typeof window.open);
    fetchApiResponse.mockReset();
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  const click = async () => {
    await act(async () => {
      (container.querySelector('[data-testid="new-window"]') as HTMLButtonElement).click();
    });
  };

  it('opens the tab during the click and points it at the new instance once the server says it listens', async () => {
    let answer: (r: Response) => void = () => {};
    fetchApiResponse.mockReturnValue(new Promise<Response>(resolve => { answer = resolve; }));
    act(() => root.render(<SessionPersistenceControls setError={vi.fn()} />));
    await click();
    // before the server answered (still the user's click): about:blank, not '' (a workspace tab rewrites '' to itself)
    expect(opened).toEqual(['about:blank']);
    expect(tab!.document.body.textContent).toContain('Starting a new FiberBrowser window');
    expect(tab!.opener).toBeNull();
    expect(container.textContent).toContain('Launching...');
    await act(async () => {
      answer(new Response(JSON.stringify({ url: 'http://localhost:8757/?token=c', port: 8757, ready: true }), { status: 200 }));
    });
    expect(fetchApiResponse).toHaveBeenCalledWith('/api/new-window', { method: 'POST' });
    expect(tab!.location.href).toBe('http://localhost:8757/?token=c');
    expect(opened).toEqual(['about:blank']);
  });

  it('keeps the delay for a server that does not wait (no ready field)', async () => {
    fetchApiResponse.mockResolvedValue(new Response(JSON.stringify({ url: 'http://localhost:8757/', port: 8757 }), { status: 200 }));
    act(() => root.render(<SessionPersistenceControls setError={vi.fn()} />));
    await click();
    expect(tab!.location.href).toBe('');
    await act(async () => { vi.advanceTimersByTime(1500); });
    expect(tab!.location.href).toBe('http://localhost:8757/');
  });

  it('falls back to a new tab when the browser blocked the first one', async () => {
    tab = null;
    fetchApiResponse.mockResolvedValue(new Response(JSON.stringify({ url: 'http://localhost:8757/?token=c', ready: true }), { status: 200 }));
    act(() => root.render(<SessionPersistenceControls setError={vi.fn()} />));
    await click();
    expect(opened).toEqual(['about:blank', 'http://localhost:8757/?token=c']);
  });

  it('closes the tab and shows the error of a server that stopped while starting', async () => {
    const setError = vi.fn();
    fetchApiResponse.mockResolvedValue(new Response(JSON.stringify({ error: "The new window's server stopped while starting (exit code 1)." }),
      { status: 200 }));
    act(() => root.render(<SessionPersistenceControls setError={setError} />));
    await click();
    expect(tab!.close).toHaveBeenCalled();
    expect(setError).toHaveBeenCalledWith("The new window's server stopped while starting (exit code 1).");
  });
});
