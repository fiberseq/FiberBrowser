/**
 * The minimize / restore motion (3.2, DESIGN_POPOUT_CHECKPOINTS §2): a ghost in the dataset's colour shrinks from the
 * panel into its label in the minimized-panels bar (~300 ms), and grows back from the label to the panel on restore.
 * The panel's state changes at once (minimize keeps its state, restore is instant); the ghost is only a picture over
 * the page (pointer-events: none) and is removed when it ends. Nothing moves for a viewer who asked for reduced
 * motion, in figure renders and exports, or where the Web Animations API is missing.
 */
import { prefersReducedMotion } from '../../features/graphPanel/crossfade';

export const MINIMIZE_MOTION_MS = 300;

export interface Rect { left: number; top: number; width: number; height: number }

/** Motion is allowed: no reduced motion, not a figure render, not an export, and the Web Animations API is there. */
export function motionAllowed(exportInProgress = false): boolean {
  if (typeof window === 'undefined' || typeof document === 'undefined') return false;
  if ((window as unknown as { __FIBERBROWSER_RENDER_MODE?: boolean }).__FIBERBROWSER_RENDER_MODE) return false;
  if (exportInProgress) return false;
  if (prefersReducedMotion()) return false;
  return typeof (document.createElement('div') as HTMLElement).animate === 'function';
}

const cssEscape = (value: string) => (typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
  ? CSS.escape(value) : value.replace(/["\\]/g, '\\$&'));

function rectOf(el: Element | null): Rect | null {
  if (!el) return null;
  const r = el.getBoundingClientRect();
  if (!(r.width > 0 && r.height > 0)) return null;
  return { left: r.left, top: r.top, width: r.width, height: r.height };
}

/** The panel on the page (its rows), or null when it is not shown. */
export function panelRect(panelId: string): Rect | null {
  return rectOf(document.querySelector(`[data-panel-id="${cssEscape(panelId)}"]`));
}

/** The panel's label in the minimized-panels bar (the element), or null. */
export function labelElement(panelId: string): HTMLElement | null {
  return document.querySelector<HTMLElement>(`[data-minimized-label][data-panel-restore-id="${cssEscape(panelId)}"]`);
}

/** The panel's label in the minimized-panels bar, or null. */
export function labelRect(panelId: string): Rect | null {
  return rectOf(labelElement(panelId));
}

/** Fly a ghost from one box to the other. Returns the ghost (removed when the animation ends), or null. */
export function flyGhost(from: Rect, to: Rect, color: string, ms = MINIMIZE_MOTION_MS): HTMLElement | null {
  if (typeof document === 'undefined') return null;
  const ghost = document.createElement('div');
  ghost.setAttribute('data-minimize-ghost', '');
  ghost.setAttribute('aria-hidden', 'true');
  Object.assign(ghost.style, {
    position: 'fixed', left: `${from.left}px`, top: `${from.top}px`, width: `${from.width}px`, height: `${from.height}px`,
    border: `2px solid ${color}`, background: `${color}26`, borderRadius: '6px', pointerEvents: 'none', zIndex: '9999',
    transformOrigin: '0 0', boxSizing: 'border-box',
  } as Partial<CSSStyleDeclaration>);
  document.body.appendChild(ghost);
  if (typeof ghost.animate !== 'function') { ghost.remove(); return null; }
  const sx = Math.max(0.01, to.width / from.width);
  const sy = Math.max(0.01, to.height / from.height);
  const anim = ghost.animate([
    { transform: 'translate(0px, 0px) scale(1, 1)', opacity: 0.9 },
    { transform: `translate(${to.left - from.left}px, ${to.top - from.top}px) scale(${sx}, ${sy})`, opacity: 0.35 },
  ], { duration: ms, easing: 'cubic-bezier(0.2, 0.7, 0.3, 1)', fill: 'forwards' });
  const done = () => ghost.remove();
  anim.onfinish = done;
  anim.oncancel = done;
  // Never left behind (a background tab can hold animations).
  setTimeout(done, ms + 1000);
  return ghost;
}

/** After the next paint (the store's change has been drawn). */
export function afterPaint(fn: () => void): void {
  if (typeof requestAnimationFrame !== 'function') { setTimeout(fn, 0); return; }
  requestAnimationFrame(() => requestAnimationFrame(fn));
}
