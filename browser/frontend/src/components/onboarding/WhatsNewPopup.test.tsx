// @vitest-environment jsdom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mockRunCommand = vi.fn();
vi.mock('../../utils/appCommands', () => ({
  runAppCommand: (...args: unknown[]) => mockRunCommand(...args),
}));

import {
  WhatsNewHost,
  WHATS_NEW_VERSION,
  closeWhatsNewPopup,
  openWhatsNewPopup,
  useWhatsNewStore,
} from './WhatsNewPopup';

describe('WhatsNewHost', () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    window.localStorage.clear();
    useWhatsNewStore.setState({ open: false, step: 0 });
    mockRunCommand.mockClear();
    host = document.createElement('div');
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => { root.unmount(); });
    host.remove();
    closeWhatsNewPopup(false);
  });

  const q = (testId: string) => host.querySelector(`[data-testid="${testId}"]`) as HTMLElement | null;

  it('steps through the 3.2 update tour and opens MCP setup from slide 1', async () => {
    await act(async () => {
      root.render(<WhatsNewHost />);
      openWhatsNewPopup(0);
    });
    expect(q('whats-new-popup')).not.toBeNull();
    expect(q('whats-new-popup')?.textContent).toContain('Antigravity (agy)');

    await act(async () => { q('whats-new-next')!.click(); });
    expect(q('whats-new-popup')?.textContent).toContain('Cluster pop-outs');

    await act(async () => { q('whats-new-next')!.click(); });
    expect(q('whats-new-popup')?.textContent).toContain('Offline Copilot');

    await act(async () => { q('whats-new-primary')!.click(); });
    expect(mockRunCommand).toHaveBeenCalledWith('connect-mcp');
    expect(q('whats-new-popup')).toBeNull();
    expect(window.localStorage.getItem('fiberbrowser_whats_new_seen_version')).toBe(WHATS_NEW_VERSION);
  });

  it('auto-shows once when unseen and stays closed after dismissal', async () => {
    vi.useFakeTimers();
    try {
      await act(async () => { root.render(<WhatsNewHost />); });
      expect(q('whats-new-popup')).toBeNull();

      await act(async () => { vi.advanceTimersByTime(1000); });
      expect(q('whats-new-popup')).not.toBeNull();

      await act(async () => { q('whats-new-close')!.click(); });
      expect(q('whats-new-popup')).toBeNull();
      expect(window.localStorage.getItem('fiberbrowser_whats_new_seen_version')).toBe(WHATS_NEW_VERSION);
    } finally {
      vi.useRealTimers();
    }
  });
});
