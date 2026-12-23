/** Merge audit 63 Codex r1 #3 / #7: the states request asks the run's population when told to, and carries the view
 *  only with Spanning reads only on (the server keeps a run's reads that span it). */
import '../features/testSetup';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../stores/browserStore';
import { getFeatureStates } from './features';

afterEach(() => { vi.restoreAllMocks(); useBrowserStore.setState({ spanningOnly: false } as never); });

const bodyOf = (spy: ReturnType<typeof vi.spyOn>) => JSON.parse(String((spy.mock.calls.at(-1)![1] as RequestInit).body));

describe('the states request body', () => {
  it('view with Spanning reads only; population run when asked', async () => {
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(JSON.stringify({ features: [], by_dataset: {} }), { status: 200 }));
    const ref = [{ kind: 'fp-class', source: 'j', id: 'A', datasetId: 'd' }] as never;
    useBrowserStore.setState({ spanningOnly: false, chrom: 'chr1', start: 100.4, end: 900.6 } as never);
    await getFeatureStates(ref);
    expect(bodyOf(spy).view).toBeUndefined();
    expect(bodyOf(spy).population).toBeUndefined();
    useBrowserStore.setState({ spanningOnly: true } as never);
    await getFeatureStates(ref, 'run');
    expect(bodyOf(spy).view).toEqual({ chrom: 'chr1', start: 100, end: 901 });
    expect(bodyOf(spy).population).toBe('run');
  });
});
