/**
 * Horizontal placement of a dropdown or popover under its button that never runs off the window (ToolbarGroups'
 * ClampedDropdown, the Min footprints popover): the shift, in the element's own CSS px, that keeps it 8 px inside the
 * window. Screen px are converted with the element's zoom (CSS ``zoom`` on an ancestor: its rect is in screen px, its
 * offsetWidth in its own), and it is placed again on a window resize and whenever its size changes.
 */
import { useLayoutEffect, useRef, useState, type RefObject } from 'react';

/** The shift (own CSS px) for an element whose screen rect is ``left``..``right`` with ``current`` applied. */
export function clampShift(left: number, right: number, zoom: number, current: number, windowWidth: number, margin = 8): number {
  const z = zoom > 0 ? zoom : 1;
  const l = left - current * z;
  const r = right - current * z;
  const over = r - (windowWidth - margin);
  return over > 0 ? Math.max(-over, margin - l) / z : l < margin ? (margin - l) / z : 0;
}

export function useClampedShift(ref: RefObject<HTMLElement | null>): number {
  const [shift, setShift] = useState(0);
  const shiftRef = useRef(0);
  useLayoutEffect(() => {
    const place = () => {
      const el = ref.current;
      if (!el || typeof window === 'undefined') return;
      const rect = el.getBoundingClientRect();
      if (rect.width === 0) return;
      const zoom = el.offsetWidth > 0 ? rect.width / el.offsetWidth : 1;
      const next = clampShift(rect.left, rect.right, zoom, shiftRef.current, window.innerWidth);
      if (Math.abs(next - shiftRef.current) > 0.5) { shiftRef.current = next; setShift(next); }
    };
    place();
    window.addEventListener('resize', place);
    const ro = typeof ResizeObserver !== 'undefined' && ref.current ? new ResizeObserver(place) : null;
    if (ro && ref.current) ro.observe(ref.current);
    return () => { window.removeEventListener('resize', place); ro?.disconnect(); };
  }, [ref]);
  return shift;
}
