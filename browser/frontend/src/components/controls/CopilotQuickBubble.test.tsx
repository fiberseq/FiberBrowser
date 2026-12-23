// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { CopilotQuickBubbleHost } from './CopilotQuickBubble';
import { closeCopilotBubble, useCopilotBubbleStore } from '../../utils/copilotBubbleStore';
import { writeCopilotMode } from '../../utils/copilotSettings';

const mockGetCapabilities = vi.fn();
const mockStream = vi.fn();
const mockExecuteAction = vi.fn();

vi.mock('../../api/naturalLanguage', () => ({
  getCopilotCapabilities: (...args: unknown[]) => mockGetCapabilities(...args),
  streamNaturalLanguageCommand: (...args: unknown[]) => mockStream(...args),
  startCopilotDownload: vi.fn(),
  getCopilotDownloadStatus: vi.fn(),
  startCopilotRuntimeInstall: vi.fn(),
  getCopilotRuntimeInstallStatus: vi.fn(),
}));

vi.mock('../../actions/browserActions', () => ({
  executeBrowserAction: (...args: unknown[]) => mockExecuteAction(...args),
}));

vi.mock('../../utils/copilotAnchors', () => ({
  COPILOT_ANCHORS: {},
  endPopoverSequence: vi.fn(),
}));

async function flushMicrotasks() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => { await Promise.resolve(); });
  }
}

describe('CopilotQuickBubbleHost', () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    closeCopilotBubble();
    writeCopilotMode('teach');
    mockGetCapabilities.mockResolvedValue({
      backend: 'mlx',
      copilot_ready: true,
      mlx_installed: true,
      available_models: ['default_model'],
      cached_models: [],
    });
    mockStream.mockReset();
    mockExecuteAction.mockReset().mockResolvedValue('Done');
    host = document.createElement('div');
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => { root.unmount(); });
    host.remove();
    closeCopilotBubble();
  });

  const q = (testId: string) => host.querySelector(`[data-testid="${testId}"]`) as HTMLElement | null;

  it('opens and toggles with Cmd+J / Ctrl+J and closes with Escape', async () => {
    await act(async () => { root.render(<CopilotQuickBubbleHost />); });
    expect(q('copilot-quick-bubble')).toBeNull();

    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'j', metaKey: true, bubbles: true, cancelable: true }));
    });
    expect(q('copilot-quick-bubble')).not.toBeNull();

    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    });
    expect(q('copilot-quick-bubble')).toBeNull();
  });

  it('in Guide me mode, launches the spotlight walkthrough and closes the bubble', async () => {
    mockStream.mockImplementation(async (_text, _ctx, onEvent) => {
      onEvent({
        event: 'plan',
        success: true,
        mode: 'teach',
        planner: 'mlx:default_model',
        summary: 'How to cluster reads',
        actions: [{ type: 'explain', anchor: 'cluster-button', text: 'Click Cluster to group reads.' }],
        warnings: [],
        needs_confirmation: true,
        original_text: 'How do I cluster reads?',
      });
    });

    await act(async () => { root.render(<CopilotQuickBubbleHost />); });
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'j', ctrlKey: true, bubbles: true, cancelable: true }));
    });
    await flushMicrotasks();

    const input = q('copilot-bubble-input') as HTMLInputElement;
    const nativeSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    await act(async () => {
      nativeSetter.call(input, 'How do I cluster reads?');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => {
      q('copilot-bubble-submit')!.click();
    });
    await flushMicrotasks();

    expect(mockExecuteAction).toHaveBeenCalledTimes(1);
    expect(mockExecuteAction.mock.calls[0][1]).toMatchObject({ tutorial: true, waitForClick: true, sequence: true });
    expect(useCopilotBubbleStore.getState().open).toBe(false);
  });

  it('in Run actions mode, shows a confirmation preview before running actions', async () => {
    mockStream.mockImplementation(async (_text, _ctx, onEvent) => {
      onEvent({
        event: 'plan',
        success: true,
        mode: 'act',
        planner: 'mlx:default_model',
        summary: 'Scan peaks',
        actions: [{ type: 'scan_peaks', scope: 'enabled_rules' }],
        warnings: [],
        needs_confirmation: true,
        original_text: 'Scan peaks',
      });
    });

    await act(async () => { root.render(<CopilotQuickBubbleHost />); });
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'j', metaKey: true, bubbles: true, cancelable: true }));
    });
    await flushMicrotasks();

    await act(async () => { q('copilot-bubble-mode-act')!.click(); });
    const input = q('copilot-bubble-input') as HTMLInputElement;
    const nativeSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    await act(async () => {
      nativeSetter.call(input, 'Scan peaks');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => { q('copilot-bubble-submit')!.click(); });
    await flushMicrotasks();

    expect(q('copilot-bubble-plan')).not.toBeNull();
    expect(mockExecuteAction).not.toHaveBeenCalled();

    await act(async () => { q('copilot-bubble-run')!.click(); });
    await flushMicrotasks();

    expect(mockExecuteAction).toHaveBeenCalledTimes(1);
    expect(mockExecuteAction.mock.calls[0][1]).toMatchObject({ tutorial: false });
  });
});
