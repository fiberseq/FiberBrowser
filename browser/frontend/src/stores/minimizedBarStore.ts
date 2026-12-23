/**
 * The minimized-panels bar (3.2, DESIGN_POPOUT_CHECKPOINTS §2): where it sits, and the transient notice and pulse
 * that follow a minimize.
 *
 * Position: a per-viewer UI preference like the panel launcher (localStorage), never part of a session.
 *   'below-datasets' (default): directly below the dataset panels, above the analysis panels;
 *   'above-datasets': between the main controls and the datasets.
 * Python sets it with BrowserClient.set_minimized_bar_position (the `minimized_bar_position` setting).
 *
 * The announce funnel: setPanelCollapsed (the panel header's Minimize, the Layout panel, the bar itself, anything a
 * notebook drives) calls announcePanelCollapse *before* it changes the store, so a listener can still measure the
 * panel (or its label) where it is. Folds a split, a comparison, a graph, an undo or a session make set `collapsed`
 * themselves and stay silent.
 */
import { create } from 'zustand';

export type MinimizedBarPosition = 'below-datasets' | 'above-datasets';
export const MINIMIZED_BAR_POSITIONS: readonly MinimizedBarPosition[] = ['below-datasets', 'above-datasets'];
export const DEFAULT_MINIMIZED_BAR_POSITION: MinimizedBarPosition = 'below-datasets';
export const MINIMIZED_BAR_STORAGE_KEY = 'fiberbrowser_minimized_bar';
/** How long the bar pulses after a minimize, and how long the notice stays (it waits while hovered or focused). */
export const MINIMIZED_PULSE_MS = 700;
export const MINIMIZED_NOTICE_MS = 6000;

export const isMinimizedBarPosition = (value: unknown): value is MinimizedBarPosition =>
  value === 'below-datasets' || value === 'above-datasets';

export function initialMinimizedBarPosition(): MinimizedBarPosition {
  try {
    const saved = localStorage.getItem(MINIMIZED_BAR_STORAGE_KEY);
    if (isMinimizedBarPosition(saved)) return saved;
  } catch { /* storage blocked */ }
  return DEFAULT_MINIMIZED_BAR_POSITION;
}

export interface MinimizedNotice {
  id: number;
  /** The panels it names (Restore brings back these). */
  panelIds: string[];
}

interface MinimizedBarState {
  position: MinimizedBarPosition;
  setPosition: (position: MinimizedBarPosition) => void;
  notice: MinimizedNotice | null;
  /** Counts up on each pulse; 0 = not pulsing. */
  pulse: number;
  showNotice: (panelIds: string[]) => void;
  dismissNotice: (id?: number) => void;
  pauseNotice: () => void;
  resumeNotice: () => void;
  startPulse: () => void;
}

let noticeTimer: ReturnType<typeof setTimeout> | null = null;
let pulseTimer: ReturnType<typeof setTimeout> | null = null;
let nextNoticeId = 1;

export const useMinimizedBarStore = create<MinimizedBarState>((set, get) => {
  const arm = () => {
    if (noticeTimer) clearTimeout(noticeTimer);
    const id = get().notice?.id;
    noticeTimer = setTimeout(() => { if (get().notice?.id === id) set({ notice: null }); }, MINIMIZED_NOTICE_MS);
  };
  return {
    position: initialMinimizedBarPosition(),
    setPosition: (position) => {
      if (!isMinimizedBarPosition(position)) return;
      try { localStorage.setItem(MINIMIZED_BAR_STORAGE_KEY, position); } catch { /* per-viewer preference */ }
      set({ position });
    },
    notice: null,
    pulse: 0,
    showNotice: (panelIds) => {
      if (!panelIds.length) return;
      set({ notice: { id: nextNoticeId++, panelIds: [...panelIds] } });
      arm();
    },
    dismissNotice: (id) => {
      if (id != null && get().notice?.id !== id) return;
      if (noticeTimer) clearTimeout(noticeTimer);
      noticeTimer = null;
      set({ notice: null });
    },
    pauseNotice: () => { if (noticeTimer) clearTimeout(noticeTimer); noticeTimer = null; },
    resumeNotice: () => { if (get().notice) arm(); },
    startPulse: () => {
      if (pulseTimer) clearTimeout(pulseTimer);
      set(s => ({ pulse: s.pulse + 1 }));
      pulseTimer = setTimeout(() => set({ pulse: 0 }), MINIMIZED_PULSE_MS);
    },
  };
});

// ---------------------------------------------------------------------------------------------------------------
// The announce funnel (see the file comment).

export interface PanelCollapseEvent {
  panelId: string;
  /** true: being minimized; false: being restored. */
  collapsed: boolean;
}
type Listener = (event: PanelCollapseEvent) => void;
const listeners = new Set<Listener>();

/** Called by setPanelCollapsed before it changes the store (the DOM still shows the old layout). */
export function announcePanelCollapse(event: PanelCollapseEvent): void {
  for (const fn of [...listeners]) {
    try { fn(event); } catch { /* a listener never breaks the minimize */ }
  }
}

export function onPanelCollapse(fn: Listener): () => void {
  listeners.add(fn);
  return () => { listeners.delete(fn); };
}
