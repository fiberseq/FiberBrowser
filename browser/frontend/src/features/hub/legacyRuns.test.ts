/**
 * 3.2 P8: a public server or a tour tab never asks for the legacy runs (owner-only: the route returns host paths). The
 * tour tab's full-window hub sent GET /api/hub/legacy and got 403 on every hub render.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { refreshLegacyRuns, resetLegacyRuns, useLegacyRuns } from './legacyRuns';

afterEach(() => { vi.restoreAllMocks(); useBrowserStore.setState({ publicMode: false } as never); resetLegacyRuns(); });

describe('legacy runs', () => {
  it('are fetched on a local server', async () => {
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ runs: [{ kind: 'consensus', jobId: 'j', path: 'x', active: true, mappings: [] }], problems: [] }), { status: 200 }));
    await refreshLegacyRuns();
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(String(fetch.mock.calls[0][0])).toContain('/api/hub/legacy');
    expect(useLegacyRuns.getState().data.runs).toHaveLength(1);
  });

  it('are not asked for in public mode (a --public server or a tour tab)', async () => {
    useBrowserStore.setState({ publicMode: true } as never);
    const fetch = vi.spyOn(globalThis, 'fetch');
    await refreshLegacyRuns();
    expect(fetch).not.toHaveBeenCalled();
    expect(useLegacyRuns.getState().data.runs).toEqual([]);
  });
});
