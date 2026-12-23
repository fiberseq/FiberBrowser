/**
 * Quantify a window's state (a browser-store extension): the window (genomic bp, shared by every metaprofile in the
 * set: the main track and the cluster profiles), the spec, and whether the results card is open. Saved with the
 * session as `frontend.windowQuant = { version: 2, window, windows, activeWindowId, spec, openIn, axis }`; a session without it loads with no window
 * and the defaults. Never changes what the read lanes show (refreshFree); undo / redo leave it alone.
 */
import { registerStoreExtension } from '../../stores/storeExtensions';
import type { BrowserState } from '../../stores/browserStore';
import { DEFAULT_AXIS_FRAME, normalizeAxisFrame, type AxisFrame } from './axisFrame';
import { DEFAULT_QUANT_SPEC, nextWindowColor, normalizeNamedWindows, normalizeQuantSpec, normalizeQuantWindow, type NamedWindow, type QuantSpec, type QuantWindow } from './spec';

export const WINDOW_QUANT_VERSION = 2;

export interface WindowQuantState {
  version: number;
  /** The active window (the one typed fields and drags edit): kept in step with its entry in `windows`, and saved for
   *  readers of version 1 sessions (headless set_quant_window writes it). */
  window: QuantWindow | null;
  /** Every named window (version 2): each its own box on the metaprofiles and its own bars. */
  windows: NamedWindow[];
  activeWindowId: string | null;
  spec: QuantSpec;
  /** Where the results card is shown (Quantify window was pressed there): the cluster profiles, the metaprofile
   *  track's card, or nowhere. */
  openIn: 'cluster' | 'track' | null;
  /** The metaprofiles' x-axis: genome coordinates or relative to an anchor (the window is then stored relative too). */
  axis: AxisFrame;
}

export const emptyWindowQuant = (): WindowQuantState => ({ version: WINDOW_QUANT_VERSION, window: null, windows: [], activeWindowId: null, spec: { ...DEFAULT_QUANT_SPEC, measures: [] }, openIn: null, axis: { ...DEFAULT_AXIS_FRAME } });

export function normalizeWindowQuant(raw: unknown): WindowQuantState {
  if (!raw || typeof raw !== 'object') return emptyWindowQuant();
  const r = raw as Record<string, unknown>;
  const win = normalizeQuantWindow(r.window);
  let windows = normalizeNamedWindows(r.windows);
  // A version 1 session: its one window is the first named window.
  if (!windows.length && win) windows = normalizeNamedWindows([{ ...win, id: 'w1', name: 'Window 1' }]);
  const active = typeof r.activeWindowId === 'string' && windows.some(w => w.id === r.activeWindowId) ? r.activeWindowId : windows[0]?.id ?? null;
  const aw = windows.find(w => w.id === active);
  return { version: WINDOW_QUANT_VERSION, window: aw ? spanOf(aw) : null, windows, activeWindowId: active, spec: normalizeQuantSpec(r.spec), openIn: r.openIn === 'cluster' || r.openIn === 'track' ? r.openIn : null, axis: normalizeAxisFrame(r.axis) };
}

const spanOf = (w: QuantWindow): QuantWindow => ({ chrom: w.chrom, from: w.from, to: w.to, ...(w.relative ? { relative: true } : {}) });

/** Set the active window's span (creating the first window when there is none); null clears the active window. */
export function withActiveSpan(st: WindowQuantState, w: QuantWindow | null): WindowQuantState {
  const span = normalizeQuantWindow(w);
  if (!span) {
    const windows = st.windows.filter(x => x.id !== st.activeWindowId);
    const next = windows[windows.length - 1] ?? null;
    return { ...st, windows, activeWindowId: next?.id ?? null, window: next ? spanOf(next) : null };
  }
  const cur = st.windows.find(x => x.id === st.activeWindowId);
  if (cur) return { ...st, windows: st.windows.map(x => (x.id === cur.id ? { ...x, ...spanOf(span), relative: span.relative } : x)), window: span };
  const id = newWindowId(st.windows);
  const nw: NamedWindow = { ...span, id, name: `Window ${st.windows.length + 1}`, measures: [], stat: 'mean', color: nextWindowColor(st.windows.map(x => x.color)) };
  return { ...st, windows: [...st.windows, nw], activeWindowId: id, window: span };
}

export function newWindowId(ws: readonly NamedWindow[]): string {
  let i = ws.length + 1;
  while (ws.some(w => w.id === `w${i}`)) i++;
  return `w${i}`;
}

declare module '../../stores/browserStore' {
  interface BrowserState {
    windowQuant: WindowQuantState;
    setQuantWindow: (w: QuantWindow | null) => void;
    /** Add a window (no span yet: the next drag or typed span sets it) and make it the active one. */
    addQuantWindow: (init?: Partial<NamedWindow>) => string;
    updateQuantWindow: (id: string, patch: Partial<Omit<NamedWindow, 'id'>>) => void;
    removeQuantWindow: (id: string) => void;
    setActiveQuantWindow: (id: string | null) => void;
    updateQuantSpec: (patch: Partial<QuantSpec>) => void;
    setQuantOpen: (where: 'cluster' | 'track' | null) => void;
    setQuantAxis: (patch: Partial<AxisFrame>) => void;
    /** "Select window" armed: the next drag on a metaprofile (the main track too, without Shift) sets the window. */
    quantSelecting: boolean;
    setQuantSelecting: (on: boolean) => void;
  }
}

let registered = false;

export function registerWindowQuantState(): void {
  if (registered) return;
  registered = true;
  registerStoreExtension({
    id: 'windowQuant',
    keys: ['windowQuant'],
    refreshFree: true,
    create: set => ({
      windowQuant: emptyWindowQuant(),
      setQuantWindow: (w: QuantWindow | null) => set(s => ({ windowQuant: withActiveSpan(s.windowQuant, w) })),
      addQuantWindow: (init?: Partial<NamedWindow>) => {
        let id = '';
        set(s => {
          const st = s.windowQuant;
          id = newWindowId(st.windows);
          // A window starts as the active one with the active window's span shifted, or none (drag or type to set it).
          return { windowQuant: { ...st, activeWindowId: id, window: null, windows: [...st.windows.filter(w => Number.isFinite(w.from)),
            { chrom: init?.chrom ?? '', from: NaN, to: NaN, ...init, id, name: init?.name ?? `Window ${st.windows.length + 1}`, measures: init?.measures ?? [], stat: init?.stat ?? 'mean',
              color: init?.color ?? nextWindowColor(st.windows.map(w => w.color)) } as NamedWindow] } };
        });
        return id;
      },
      updateQuantWindow: (id: string, patch: Partial<Omit<NamedWindow, 'id'>>) => set(s => {
        const windows = s.windowQuant.windows.map(w => (w.id === id ? { ...w, ...patch } : w));
        const aw = windows.find(w => w.id === s.windowQuant.activeWindowId);
        return { windowQuant: { ...s.windowQuant, windows, window: aw && Number.isFinite(aw.from) ? spanOf(aw) : null } };
      }),
      removeQuantWindow: (id: string) => set(s => {
        const windows = s.windowQuant.windows.filter(w => w.id !== id);
        const active = s.windowQuant.activeWindowId === id ? windows[windows.length - 1]?.id ?? null : s.windowQuant.activeWindowId;
        const aw = windows.find(w => w.id === active);
        return { windowQuant: { ...s.windowQuant, windows, activeWindowId: active, window: aw && Number.isFinite(aw.from) ? spanOf(aw) : null } };
      }),
      setActiveQuantWindow: (id: string | null) => set(s => {
        const aw = s.windowQuant.windows.find(w => w.id === id);
        return { windowQuant: { ...s.windowQuant, activeWindowId: aw ? aw.id : null, window: aw && Number.isFinite(aw.from) ? spanOf(aw) : null } };
      }),
      updateQuantSpec: (patch: Partial<QuantSpec>) => set(s => ({ windowQuant: { ...s.windowQuant, spec: normalizeQuantSpec({ ...s.windowQuant.spec, ...patch }) } })),
      setQuantOpen: (where: 'cluster' | 'track' | null) => set(s => ({ windowQuant: { ...s.windowQuant, openIn: where } })),
      setQuantAxis: (patch: Partial<AxisFrame>) => set(s => ({ windowQuant: { ...s.windowQuant, axis: normalizeAxisFrame({ ...s.windowQuant.axis, ...patch }) } })),
      quantSelecting: false,
      setQuantSelecting: (on: boolean) => set({ quantSelecting: on }),
    }),
    serialize: (s: BrowserState) => ({ windowQuant: s.windowQuant }),
    restoreSnapshot: () => ({}),
    importSession: frontend => ({ windowQuant: normalizeWindowQuant(frontend?.windowQuant) }),
  });
}
