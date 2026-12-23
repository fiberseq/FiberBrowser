import { create } from 'zustand';
import {
  cancelFiberhmmInstall, getFiberhmmUpdate, installFiberhmmUpdate, revertFiberhmmUpdate, restartFiberhmmUpdate, quitForUpdate,
  type FiberhmmUpdateJob,
} from '../../api/appUpdate';
import { autoSaveNow } from '../../hooks/useAutoSave';
import { markUpdateRestart } from '../../utils/launchSession';

interface State {
  job: FiberhmmUpdateJob;
  error: string | null;
  restartBusy: boolean;
  load: () => Promise<void>;
  install: () => Promise<void>;
  cancelInstall: () => Promise<void>;
  revert: () => Promise<void>;
  restart: () => Promise<void>;
}
let poll: ReturnType<typeof setTimeout> | null = null;
// One install request at a time: while it is on its way a status answer never replaces the optimistic "installing"
// (so a second Update can't be pressed), and a Cancel pressed before the server names the install waits for it
// (audit 63 e2: no per-attempt bookkeeping to interleave).
let installInFlight = false;
let cancelWanted = false;
// Bumped by every install request and its answer: a status or Cancel answer from before it is stale and never shown
// (audit 63 e3: a late older answer must not replace the install the card shows, nor stop its polling).
let jobEpoch = 0;
// Every status, revert and Cancel request takes a ticket; an answer is shown only when no later-sent request has been
// answered first (audit 63 e4: an older 'idle' after a newer 'installing' never clears the polling).
let ticketSeq = 0;
let shownTicket = 0;
function ticket(): { epoch: number; n: number } { return { epoch: jobEpoch, n: ++ticketSeq }; }
/** Whether an answer to the request ``t`` may be shown now (same install epoch, nothing newer shown); taking it. */
function current(t: { epoch: number; n: number }): boolean {
  if (t.epoch !== jobEpoch || t.n < shownTicket) return false;
  shownTicket = t.n;
  return true;
}
function follow(job: FiberhmmUpdateJob) {
  useFiberhmmUpdateStore.setState({ job });
  if (poll) clearTimeout(poll);
  // Polled while the server works (installing, or reverting: a status seen mid-revert is followed to its end).
  poll = job.state === 'installing' || job.state === 'reverting'
    ? setTimeout(() => void useFiberhmmUpdateStore.getState().load(), 500) : null;
}
async function sendCancel(install: number) {
  const t = ticket();
  try {
    const job = await cancelFiberhmmInstall(install);
    if (current(t)) follow(job);
  } catch (e) {
    // A Cancel of an attempt that is no longer the card's (another install shown since) never writes its error.
    if (t.epoch === jobEpoch && useFiberhmmUpdateStore.getState().job.install === install) {
      useFiberhmmUpdateStore.setState({ error: String(e) });
    }
  }
}
export const useFiberhmmUpdateStore = create<State>((set, get) => ({
  job: { state: 'idle' }, error: null, restartBusy: false,
  load: async () => {
    const t = ticket();
    try {
      const job = await getFiberhmmUpdate();
      if (installInFlight || !current(t)) return;      // the install request's own answer (or a newer one) decides
      follow(job);
    } catch (e) { if (t.epoch === jobEpoch) set({ error: String(e) }); }
  },
  install: async () => {
    if (installInFlight) return;
    installInFlight = true;
    cancelWanted = false;
    jobEpoch++;
    set({ error: null, job: { state: 'installing' } });
    let wanted = false;
    try {
      const job = await installFiberhmmUpdate();
      jobEpoch++;
      wanted = cancelWanted;
      installInFlight = false;
      cancelWanted = false;
      follow(job);
      // Cancel pressed before the server named the install: sent now, for that install only. A joined install
      // (another window's request started it) is not this one's: its early Cancel stops nothing.
      if (wanted && job.state === 'installing' && job.install != null && !job.joined) await sendCancel(job.install);
    } catch (e) {
      installInFlight = false;
      cancelWanted = false;
      set({ error: String(e), job: { state: 'error' } });
    }
  },
  cancelInstall: async () => {
    // The install the card shows: a Cancel that arrives after it ended never stops a retry. The optimistic
    // "installing" before the server answers has no install yet: the Cancel waits for it (never sent unqualified,
    // which would stop whichever install runs when it lands; audit 63 g1). An explicit Cancel of an install the
    // card shows (also one another window started) stops that install.
    const install = get().job.install;
    if (install == null) { if (installInFlight) cancelWanted = true; return; }
    await sendCancel(install);
  },
  revert: async () => {
    set({ error: null });
    // A revert answer that arrives after a newer install started (or a newer status was shown) is stale.
    const t = ticket();
    // The revert's own answer ends it: shown unless an install started since (a status read mid-revert, newer by
    // ticket, saw only 'reverting'; audit 63 e5).
    try {
      const job = await revertFiberhmmUpdate();
      // ...unless a status shown since names an install (another window's, which never moves this epoch): the
      // revert ended before it, and that install is the card's now (audit 63 e6).
      const newerInstall = shownTicket > t.n && useFiberhmmUpdateStore.getState().job.state === 'installing';
      if (t.epoch === jobEpoch && !newerInstall) { shownTicket = Math.max(shownTicket, t.n); follow(job); }
    }
    catch (e) { if (t.epoch === jobEpoch) set({ error: String(e) }); }
  },
  restart: async () => {
    if (get().restartBusy) return;
    set({ restartBusy: true, error: null });
    let handedOff = get().job.state === 'restarting';
    try {
      if (!handedOff) {
        // Same required durable save and reopen marker as the app updater.
        await autoSaveNow({ required: true });
        await markUpdateRestart(true);
        const job = await restartFiberhmmUpdate();
        set({ job });
        handedOff = true;
      }
      const result = await quitForUpdate();
      if (!result.success) throw new Error('The app refused to quit. Quit FiberBrowser to finish the update.');
    } catch (e) {
      if (!handedOff) await markUpdateRestart(false).catch(() => {});
      set({ error: `Could not restart: ${String(e)}` });
    } finally { set({ restartBusy: false }); }
  },
}));
