import { apiIdleToken, readIdleToken } from '../api/sharedFetch';

let painted = false;
let scheduled = false;

/** Release background work after a completed read canvas reaches the screen. */
export function markReadViewDrawn(): void {
  if (painted || scheduled) return;
  scheduled = true;
  requestAnimationFrame(() => requestAnimationFrame(() => {
    painted = true;
    performance.mark?.('read-view-painted');
  }));
}

/**
 * Wait for the first view and a quiet API interval; cancellation always wakes it.
 * Resolves true once both hold, false when cancelled. With `paintDeadlineMs`
 * (headless renders only), it also gives up, resolving false, if no read view
 * has been drawn by then: a view without a linear read track (a graph host)
 * never draws one, and the render would otherwise wait out its timeout. The
 * quiet-API wait itself is not bounded.
 */
export function waitForViewIdle(signal: AbortSignal, readsOnly = false, paintDeadlineMs?: number): Promise<boolean> {
  return new Promise(resolve => {
    const idleToken = readsOnly ? readIdleToken : apiIdleToken;
    const started = Date.now();
    let token = idleToken();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const finish = (idle: boolean) => {
      if (timer !== undefined) clearTimeout(timer);
      signal.removeEventListener('abort', onAbort);
      resolve(idle);
    };
    const onAbort = () => finish(false);
    const check = () => {
      const current = idleToken();
      if (signal.aborted) return finish(false);
      if (painted && current !== undefined && current === token) return finish(true);
      if (!painted && paintDeadlineMs !== undefined && Date.now() - started >= paintDeadlineMs) return finish(false);
      token = current;
      timer = setTimeout(check, 750);
    };
    signal.addEventListener('abort', onAbort, { once: true });
    if (signal.aborted) finish(false);
    else timer = setTimeout(check, 750);
  });
}
