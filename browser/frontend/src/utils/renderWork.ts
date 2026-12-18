/**
 * Background work a headless render must wait for.
 *
 * Some work that changes what the tracks draw runs after the view's own
 * fetches settle, behind timers: the automatic peak scan waits a debounce, an
 * idle callback and a quiet API interval before it fetches, then colours the
 * reads' footprints by the peaks it finds. The render worker
 * (scripts/render-headless.mjs) only sees fetches in flight, so it could
 * capture before or after that work landed, and two renders of the same
 * request differed.
 *
 * In render mode (?render=1) such work is counted from the moment it is
 * scheduled until its result is applied, on `__FIBERBROWSER_PENDING_WORK`,
 * and the worker captures only once that count has stayed at zero. Outside
 * render mode this does nothing.
 */
declare global {
  interface Window {
    __FIBERBROWSER_PENDING_WORK?: number;
    __FIBERBROWSER_WORK_DONE?: number;
  }
}

/** How long a headless render's automatic scan waits for a read view to be drawn before it gives up (utils/viewIdle). */
export const RENDER_SCAN_PAINT_WAIT_MS = 5000;

/** Count one piece of pending work; call the returned function (any number of times) when it is done or dropped. */
export function beginRenderWork(): () => void {
  if (typeof window === 'undefined' || !window.__FIBERBROWSER_RENDER_MODE) return () => undefined;
  window.__FIBERBROWSER_PENDING_WORK = (window.__FIBERBROWSER_PENDING_WORK ?? 0) + 1;
  let open = true;
  return () => {
    if (!open) return;
    open = false;
    window.__FIBERBROWSER_PENDING_WORK = Math.max(0, (window.__FIBERBROWSER_PENDING_WORK ?? 0) - 1);
    window.__FIBERBROWSER_WORK_DONE = (window.__FIBERBROWSER_WORK_DONE ?? 0) + 1;
  };
}
