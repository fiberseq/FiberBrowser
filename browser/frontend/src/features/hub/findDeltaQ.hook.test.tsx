/**
 * The Find tables' Δ/q hook follows the class run's memberships: a catalog reload (a changed membership tier or edited
 * assignments) keeps the run id and class keys but computes again, so the table never shows the previous Δ.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const answer = { delta: 0.8 };
const fetchJson = vi.fn(async () => ({ rows: [{ key: 'class_003', label: 'class_003', kind: null, chrom: 'chrS', start: 0, end: 1, kA: 0, nA: 50, kB: 0, nB: 50,
  fracA: 0.5 + answer.delta / 2, fracB: 0.5 - answer.delta / 2, delta: answer.delta, deltaLo: null, deltaHi: null, log2or: null, log2orLo: null, log2orHi: null,
  p: 0.01, q: 0.01, strata: null, testable: true, reason: null }] }));
vi.mock('../../api/sharedFetch', () => ({ fetchJson: (...a: unknown[]) => (fetchJson as any)(...a) }));

import { useBrowserStore } from '../../stores/browserStore';
import { useConsensusViewStore } from '../../stores/consensusViewStore';
import { clearFindDeltaQCache, useFindDeltaQ, type FindFeature } from './findDeltaQ';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const F: FindFeature[] = [{ key: 'class_003', label: 'Class 3', kind: 'fp.class', chrom: 'chrS', start: 100, end: 140,
  refs: [{ kind: 'fp-class', source: 'job1', id: 'class_003', datasetId: 'dsA' }, { kind: 'fp-class', source: 'job1', id: 'class_003', datasetId: 'dsB' }] as never }];

let seen: number | null = null;
function Probe() { const dq = useFindDeltaQ('job1', F, { datasets: ['dsA', 'dsB'] }); seen = dq.cellsFor('class_003').dsB?.delta ?? null; return null; }

let root: Root; let host: HTMLDivElement;
beforeEach(() => {
  clearFindDeltaQCache(); fetchJson.mockClear(); answer.delta = 0.8; seen = null;
  useBrowserStore.setState({ datasets: [{ id: 'dsA', label: 'A' }, { id: 'dsB', label: 'B' }] } as never);
  useConsensusViewStore.setState({ jobId: 'job1', catalogRevision: 1, curation: null } as never);
  host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host);
});
afterEach(() => { act(() => root.unmount()); host.remove(); });

const settle = async () => { for (let i = 0; i < 4; i++) await act(async () => { await Promise.resolve(); }); };

describe('useFindDeltaQ follows the class run’s memberships', () => {
  it('a catalog reload (membership tier changed) shows the new −0.8, not the cached +0.8', async () => {
    act(() => root.render(<Probe />));
    await settle();
    expect(seen).toBeCloseTo(0.8, 12);
    expect(fetchJson).toHaveBeenCalledTimes(1);
    answer.delta = -0.8;
    act(() => useConsensusViewStore.setState({ catalogRevision: 2 } as never));
    expect(seen).toBeNull();   // the previous Δ is not shown while the new one computes
    await settle();
    expect(fetchJson).toHaveBeenCalledTimes(2);
    expect(seen).toBeCloseTo(-0.8, 12);
  });
});

describe('Codex audit 63 G6 #16: a Δ taken against another dataset says so in the cell', () => {
  it('shows "vs <dataset>" under the value', async () => {
    const { DeltaQCell } = await import('./findDeltaQCell');
    const div = document.createElement('div');
    const r = createRoot(div);
    const value = { delta: 0.2, deltaLo: 0.1, deltaHi: 0.3, q: 0.01, fracA: 0.1, fracB: 0.3, nA: 30, nB: 30, testable: true, reason: null, against: 'A' };
    act(() => r.render(<DeltaQCell as="span" value={value} againstLabel="Sample A" />));
    expect(div.querySelector('[data-testid="find-delta-q-against"]')?.textContent).toBe('vs Sample A');
    act(() => r.unmount());
  });
});
