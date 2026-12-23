/** Audit 63 e4: the FiberHMM updater card never shows a stale answer (overlapping status loads, a late revert, a
 *  rejected Cancel of an older attempt). */
import { describe, expect, it, vi } from 'vitest';
import type { FiberhmmUpdateJob } from '../../api/appUpdate';

const loads: Array<{ ok: (j: FiberhmmUpdateJob) => void }> = [];
const installs: Array<(j: FiberhmmUpdateJob) => void> = [];
const reverts: Array<(j: FiberhmmUpdateJob) => void> = [];
const cancels: Array<{ fail: (e: Error) => void }> = [];
vi.mock('../../api/appUpdate', () => ({
  getFiberhmmUpdate: vi.fn(() => new Promise<FiberhmmUpdateJob>(ok => { loads.push({ ok }); })),
  installFiberhmmUpdate: vi.fn(() => new Promise<FiberhmmUpdateJob>(ok => { installs.push(ok); })),
  cancelFiberhmmInstall: vi.fn(() => new Promise<FiberhmmUpdateJob>((_ok, fail) => { cancels.push({ fail }); })),
  revertFiberhmmUpdate: vi.fn(() => new Promise<FiberhmmUpdateJob>(ok => { reverts.push(ok); })),
  restartFiberhmmUpdate: vi.fn(), quitForUpdate: vi.fn(),
}));
vi.mock('../../hooks/useAutoSave', () => ({ autoSaveNow: vi.fn() }));
vi.mock('../../utils/launchSession', () => ({ markUpdateRestart: vi.fn() }));

import { useFiberhmmUpdateStore } from './fiberhmmUpdateStore';

const tick = () => new Promise(r => setTimeout(r, 0));

describe('FiberHMM updater stale answers (audit 63 e4)', () => {
  it('an older status answer arriving after a newer one never replaces it', async () => {
    const s = useFiberhmmUpdateStore.getState();
    const older = s.load();
    const newer = s.load();
    loads[1].ok({ state: 'installing', install: 4 });   // the newer load answers first
    await newer;
    loads[0].ok({ state: 'idle' });                      // then the older one
    await older;
    expect(useFiberhmmUpdateStore.getState().job).toMatchObject({ state: 'installing', install: 4 });
    loads.length = 0;
  });

  it('a revert answer arriving after a newer install started is not shown', async () => {
    useFiberhmmUpdateStore.setState({ job: { state: 'ready' } as FiberhmmUpdateJob });
    const s = useFiberhmmUpdateStore.getState();
    const rv = s.revert();
    const inst = s.install();
    installs[0]({ state: 'installing', install: 7 });
    await inst;
    reverts[0]({ state: 'ready' });
    await rv;
    expect(useFiberhmmUpdateStore.getState().job).toMatchObject({ state: 'installing', install: 7 });
    loads.length = 0;
    installs.length = 0;
  });

  it('a rejected Cancel of an older attempt never writes its error into the newer one', async () => {
    useFiberhmmUpdateStore.setState({ job: { state: 'installing', install: 7 } as FiberhmmUpdateJob, error: null });
    const s = useFiberhmmUpdateStore.getState();
    const c = s.cancelInstall();
    await tick();
    const inst = s.install();                            // a newer attempt
    installs[0]({ state: 'installing', install: 8 });
    await inst;
    cancels[0].fail(new Error('cancel of 7 failed'));
    await c;
    expect(useFiberhmmUpdateStore.getState().error).toBeNull();
    expect(useFiberhmmUpdateStore.getState().job).toMatchObject({ install: 8 });
  });

  it('a status read mid-revert never leaves the card stuck at reverting (audit 63 e5)', async () => {
    loads.length = 0; reverts.length = 0;
    useFiberhmmUpdateStore.setState({ job: { state: 'ready' } as FiberhmmUpdateJob, error: null });
    const s = useFiberhmmUpdateStore.getState();
    const rv = s.revert();
    const ld = s.load();                                  // a remount's status, sent after the revert
    loads[0].ok({ state: 'reverting' });
    await ld;
    reverts[0]({ state: 'idle' });                        // the revert's own answer
    await rv;
    expect(useFiberhmmUpdateStore.getState().job.state).toBe('idle');
  });

  it('a Cancel rejected after another install is shown never writes its error (audit 63 e5)', async () => {
    cancels.length = 0; loads.length = 0;
    useFiberhmmUpdateStore.setState({ job: { state: 'installing', install: 11 } as FiberhmmUpdateJob, error: null });
    const s = useFiberhmmUpdateStore.getState();
    const c = s.cancelInstall();
    await tick();
    const ld = s.load();
    loads[0].ok({ state: 'installing', install: 12 });   // another window's install, shown now
    await ld;
    cancels[0].fail(new Error('cancel of 11 failed'));
    await c;
    expect(useFiberhmmUpdateStore.getState().error).toBeNull();
  });

  it('a late revert answer never replaces another window\'s install shown since (audit 63 e6)', async () => {
    loads.length = 0; reverts.length = 0;
    useFiberhmmUpdateStore.setState({ job: { state: 'ready' } as FiberhmmUpdateJob, error: null });
    const s = useFiberhmmUpdateStore.getState();
    const rv = s.revert();
    const ld = s.load();
    loads[0].ok({ state: 'installing', install: 12 });
    await ld;
    reverts[0]({ state: 'ready' });
    await rv;
    expect(useFiberhmmUpdateStore.getState().job).toMatchObject({ state: 'installing', install: 12 });
  });
});
