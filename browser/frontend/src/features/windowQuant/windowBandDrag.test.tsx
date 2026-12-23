/**
 * A drag on the window band survives a re-render mid-drag (new geometry/view objects): before the fix the effect
 * cleanup removed the window's pointer listeners, so the pointerup was lost, the draft stayed and Select window stayed
 * on (window-quant-multi, under load in the full e2e run).
 */
import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { WindowBand } from './WindowBand';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement, root: Root;
beforeEach(() => { host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host); });
afterEach(() => { act(() => root.unmount()); host.remove(); });

const pointer = (type: string, clientX: number) => new MouseEvent(type, { bubbles: true, clientX, clientY: 10 }) as unknown as PointerEvent;

describe('window band drag', () => {
  it('commits the window and stops selecting even when the band re-renders during the drag', () => {
    useBrowserStore.getState().setQuantSelecting?.(true);
    const view = { chrom: 'chrT', start: 1000, end: 2000 };
    const render = () => act(() => root.render(<WindowBand geom={{ left: 0, width: 1000, top: 0, height: 20 }} view={{ ...view }} reversed={false} armed={false} testId="b" />));
    render();
    const capture = host.querySelector('[data-testid="b-capture"]') as HTMLElement;
    expect(capture).toBeTruthy();
    act(() => { capture.dispatchEvent(pointer('pointerdown', 250)); });
    act(() => { window.dispatchEvent(pointer('pointermove', 300)); });
    render();   // new geom and view objects mid-drag
    act(() => { window.dispatchEvent(pointer('pointermove', 350)); });
    act(() => { window.dispatchEvent(pointer('pointerup', 350)); });
    const st = useBrowserStore.getState() as any;
    expect(st.quantSelecting).toBeFalsy();
    const w = st.windowQuant?.window;
    expect(w && [w.from, w.to]).toEqual([1250, 1350]);
  });
});
