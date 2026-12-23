/**
 * The Combinations tab (3.2) asks for the selected classes' states again when the read filters change (3.1.3: every
 * analysis follows the read filters): its table never keeps counts read under other filters.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';

const calls: string[] = [];
vi.mock('../../api/features', async (orig) => ({
  ...(await orig<typeof import('../../api/features')>()),
  getFeatureStates: vi.fn(async () => {
    calls.push('states');
    return { features: [], by_dataset: {} };
  }),
}));

import { useBrowserStore } from '../../stores/browserStore';
import { CombosTab } from './CombosTab';
import type { FeatureRef } from '../../stores/featureStore';

const ref: FeatureRef = { kind: 'fp-class', source: 'job-fp', id: 'fam3', datasetId: 'dsA', chrom: 'chrS', start: 2000, end: 2040, label: 'Class 3', colour: '#aa0000' };

describe('Combinations follow the read filters', () => {
  it('a Min footprints change asks for the states again', async () => {
    vi.useFakeTimers();
    useBrowserStore.setState({ chrom: 'chrS', start: 0, end: 10000, datasets: [{ id: 'dsA', label: 'A' }], selectedFeatures: [ref], minFootprints: 5 } as never);
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    act(() => root.render(<CombosTab pairs={false} />));
    await act(async () => { await vi.advanceTimersByTimeAsync(300); });
    expect(calls.length).toBe(1);
    act(() => useBrowserStore.getState().setMinFootprints(10));
    await act(async () => { await vi.advanceTimersByTimeAsync(300); });
    expect(calls.length).toBe(2);
    act(() => root.unmount());
    host.remove();
    vi.useRealTimers();
  });
});
