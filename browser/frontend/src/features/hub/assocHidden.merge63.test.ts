/** Merge audit 63 Codex r2 #5 (blocking): every association request carries the reads hidden with Hide read in any
 *  panel (assocHidden.ts), a rerun rebuilds them from the display, and a pair plan sends one set for all its runs. */
import '../testSetup';
import { beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { assocHiddenKey, assocHiddenReads } from './assocHidden';
import { useAssocJob } from './assocJob';
import type { AssocRequest } from './assocApi';
import { withCurrentPolicy } from './assocRequest';
import { runPairRequests } from '../classSelect/pairwise';

const REQ: AssocRequest = { mode: 'M1', a: { kind: 'scan', setId: 'a' }, b: { kind: 'scan', setId: 'b' }, scope: { kind: 'view' } };

describe('association and Hide read', () => {
  beforeEach(() => {
    useBrowserStore.setState({ datasets: [{ id: 'dsA' }, { id: 'dsB' }], panels: [
      { id: 'p1', contentType: 'dataset', datasetId: 'dsA' }, { id: 'p2', contentType: 'dataset', datasetId: 'dsA', stateKey: 'dsA::copy' },
      { id: 'p3', contentType: 'dataset', datasetId: 'dsB' }] } as never);
    useReadActionsStore.setState({ excludedReadIds: {} } as never);
  });

  it('a read hidden in any panel of a dataset is hidden for the association', () => {
    expect(assocHiddenReads(useBrowserStore.getState())).toBeUndefined();
    useReadActionsStore.setState({ excludedReadIds: { 'dsA::copy': new Set(['r2', 'r1']), dsB: new Set() } } as never);
    expect(assocHiddenReads(useBrowserStore.getState())).toEqual({ dsA: ['r1', 'r2'] });
    expect(assocHiddenKey({ dsA: ['r2', 'r1'], dsB: [] })).toBe(assocHiddenKey({ dsA: ['r1', 'r2'] }));
    expect(assocHiddenKey(undefined)).toBe('null');
  });

  it('a rerun reads without the reads hidden now, not those of the kept run', () => {
    useReadActionsStore.setState({ excludedReadIds: { dsA: new Set(['r9']) } } as never);
    const again = withCurrentPolicy({ ...REQ, hidden_reads: { dsA: ['r1'] } }, useBrowserStore.getState());
    expect(again.hidden_reads).toEqual({ dsA: ['r9'] });
    useReadActionsStore.setState({ excludedReadIds: {} } as never);
    expect(withCurrentPolicy({ ...REQ, hidden_reads: { dsA: ['r1'] } }, useBrowserStore.getState()).hidden_reads).toBeUndefined();
  });

  it('every run of a pair plan is sent the hidden reads captured at its start', async () => {
    const sent: AssocRequest[] = [];
    useAssocJob.setState({ error: '', submit: async (r: AssocRequest) => {
      sent.push(r);
      // a read hidden mid-plan reaches no run of it
      useReadActionsStore.setState({ excludedReadIds: { dsA: new Set(['r1', 'late']) } } as never);
      useAssocJob.setState({ job: { job_id: `j${sent.length}`, status: 'complete' } as never });
    } } as never);
    useReadActionsStore.setState({ excludedReadIds: { dsA: new Set(['r1']) } } as never);
    expect(await runPairRequests([REQ, { ...REQ, hidden_reads: { dsB: ['x'] } }])).toBeNull();
    expect(sent.map(r => r.hidden_reads)).toEqual([{ dsA: ['r1'] }, { dsA: ['r1'] }]);
  });
});
