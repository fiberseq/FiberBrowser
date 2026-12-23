import { describe, expect, it, vi } from 'vitest';
import type { FiberhmmUpdateJob } from '../../api/appUpdate';

const resolvers: ((job: FiberhmmUpdateJob) => void)[] = [];
const cancels: (number | undefined)[] = [];
let holdCancel = false;
const cancelResolvers: ((job: FiberhmmUpdateJob) => void)[] = [];
vi.mock('../../api/appUpdate', () => ({
  getFiberhmmUpdate: vi.fn(async () => ({ state: 'idle' })),
  installFiberhmmUpdate: vi.fn(() => new Promise<FiberhmmUpdateJob>(resolve => { resolvers.push(resolve); })),
  cancelFiberhmmInstall: vi.fn(async (install?: number) => {
    cancels.push(install);
    if (holdCancel) return new Promise<FiberhmmUpdateJob>(r => { cancelResolvers.push(r); });
    return { state: 'cancelled' };
  }),
  revertFiberhmmUpdate: vi.fn(), restartFiberhmmUpdate: vi.fn(), quitForUpdate: vi.fn(),
}));
vi.mock('../../hooks/useAutoSave', () => ({ autoSaveNow: vi.fn() }));
vi.mock('../../utils/launchSession', () => ({ markUpdateRestart: vi.fn() }));

import { useFiberhmmUpdateStore } from './fiberhmmUpdateStore';

describe('FiberHMM update Cancel before the install id (audit 63 o1)', () => {
  it('one install request at a time: a second Update while it is on its way starts nothing, its Cancel applies once', async () => {
    const first = useFiberhmmUpdateStore.getState().install();
    const second = useFiberhmmUpdateStore.getState().install();   // refused while the first is on its way
    await useFiberhmmUpdateStore.getState().cancelInstall();      // no id yet
    expect(resolvers).toHaveLength(1);
    expect(cancels).toEqual([]);
    resolvers[0]({ state: 'installing', install: 1 });
    await first;
    await second;
    expect(cancels).toEqual([1]);
  });

  it('a status answer during the install request never replaces the optimistic installing', async () => {
    resolvers.length = 0;
    cancels.length = 0;
    const a = useFiberhmmUpdateStore.getState().install();
    await useFiberhmmUpdateStore.getState().load();            // a poll answering "idle" meanwhile
    expect(useFiberhmmUpdateStore.getState().job.state).toBe('installing');
    resolvers[0]({ state: 'installing', install: 2 });
    await a;
  });

  it('an early Cancel never stops an install its request only joined (audit 63 e1)', async () => {
    resolvers.length = 0;
    cancels.length = 0;
    const a = useFiberhmmUpdateStore.getState().install();
    await useFiberhmmUpdateStore.getState().cancelInstall();      // pressed for A, no id yet
    resolvers[0]({ state: 'installing', install: 9, joined: true });   // A joined B's install 9
    await a;
    expect(cancels).toEqual([]);
  });

  it('an older Cancel answer never replaces a newer install, nor clears its early Cancel (audit 63 e3)', async () => {
    resolvers.length = 0;
    cancels.length = 0;
    holdCancel = true;
    const a = useFiberhmmUpdateStore.getState().install();
    await useFiberhmmUpdateStore.getState().cancelInstall();      // A's early Cancel
    resolvers[0]({ state: 'installing', install: 1 });
    await vi.waitFor(() => expect(cancels).toEqual([1]));      // A's Cancel sent, its answer held
    const b = useFiberhmmUpdateStore.getState().install();      // B starts
    await useFiberhmmUpdateStore.getState().cancelInstall();      // B's early Cancel
    cancelResolvers[0]({ state: 'cancelled' });                  // A's late answer
    await a;
    expect(useFiberhmmUpdateStore.getState().job.state).toBe('installing');
    holdCancel = false;
    resolvers[1]({ state: 'installing', install: 2 });
    await b;
    expect(cancels).toEqual([1, 2]);
  });
});
