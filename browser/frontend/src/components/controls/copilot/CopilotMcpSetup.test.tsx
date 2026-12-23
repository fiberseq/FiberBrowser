// @vitest-environment jsdom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { CopilotMcpSetup } from './CopilotMcpSetup';

describe('CopilotMcpSetup', () => {
  let host: HTMLDivElement;
  let root: Root;
  const writeText = vi.fn(() => Promise.resolve());

  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    host = document.createElement('div');
    document.body.appendChild(host);
    root = createRoot(host);
    writeText.mockClear();
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });
  });

  afterEach(() => {
    act(() => { root.unmount(); });
    host.remove();
  });

  const q = (testId: string) => host.querySelector(`[data-testid="${testId}"]`) as HTMLElement | null;

  it('shows Antigravity (agy) setup by default and switches snippets across clients', async () => {
    await act(async () => { root.render(<CopilotMcpSetup />); });
    expect(q('mcp-config-snippet')?.textContent).toBe('agy mcp add fiberbrowser -- fiberbrowser mcp');
    expect(q('mcp-config-secondary')?.textContent).toContain('"mcpServers"');

    await act(async () => { q('mcp-client-codex')!.click(); });
    expect(q('mcp-config-snippet')?.textContent).toBe('codex mcp add fiberbrowser -- fiberbrowser mcp');
    expect(q('mcp-config-secondary')?.textContent).toContain('[mcp_servers.fiberbrowser]');

    await act(async () => { q('mcp-client-claude-code')!.click(); });
    expect(q('mcp-config-snippet')?.textContent).toBe('claude mcp add fiberbrowser -- fiberbrowser mcp');

    await act(async () => { q('mcp-client-claude-desktop')!.click(); });
    expect(q('mcp-config-snippet')?.textContent).toContain('"mcpServers"');
    expect(q('mcp-config-snippet')?.textContent).toContain('"fiberbrowser"');
  });

  it('pins the current browser URL when requested and copies the snippet', async () => {
    await act(async () => { root.render(<CopilotMcpSetup />); });
    await act(async () => { q('mcp-pin-port')!.click(); });
    const pinned = q('mcp-config-snippet')?.textContent ?? '';
    expect(pinned).toContain('--url http');

    await act(async () => { q('mcp-copy-snippet')!.click(); });
    expect(writeText).toHaveBeenCalledWith(pinned);
  });

  it('uses the resolved absolute server executable across CLI, JSON, and Codex TOML snippets', async () => {
    const abs = {
      command: '/opt/conda/bin/python',
      args: ['/Users/me/FiberHMM v1.0/fiberbrowser/mcp_server.py'],
      resolution: 'script' as const,
    };
    await act(async () => { root.render(<CopilotMcpSetup mcpCommand={abs} />); });
    expect(q('mcp-config-snippet')?.textContent).toBe(
      "agy mcp add fiberbrowser -- /opt/conda/bin/python '/Users/me/FiberHMM v1.0/fiberbrowser/mcp_server.py'",
    );

    await act(async () => { q('mcp-client-codex')!.click(); });
    expect(q('mcp-config-snippet')?.textContent).toBe(
      "codex mcp add fiberbrowser -- /opt/conda/bin/python '/Users/me/FiberHMM v1.0/fiberbrowser/mcp_server.py'",
    );
    const toml = q('mcp-config-secondary')?.textContent ?? '';
    expect(toml).toContain('[mcp_servers.fiberbrowser]');
    expect(toml).toContain('command = "/opt/conda/bin/python"');
    expect(toml).toContain('args = ["/Users/me/FiberHMM v1.0/fiberbrowser/mcp_server.py"]');
  });
});
