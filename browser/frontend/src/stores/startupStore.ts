/**
 * Initial startup hydration state (separate from browserStore so transient
 * startup status never touches undo history, autosave, or figure exports).
 */
import { create } from 'zustand';

interface StartupState {
  hydrating: boolean;
  datasetLabels: string[];
  startedAt: number | null;
  error: string | null;
  retryToken: number;
  beginHydration: () => void;
  noteStartupDatasets: (labels: string[]) => void;
  finishHydration: () => void;
  setStartupError: (message: string | null) => void;
  retryStartup: () => void;
  resetStartup: () => void;
}

export const useStartupStore = create<StartupState>(set => ({
  hydrating: false,
  datasetLabels: [],
  startedAt: null,
  error: null,
  retryToken: 0,
  beginHydration: () => set({ hydrating: true, startedAt: Date.now(), error: null }),
  noteStartupDatasets: labels => set({ datasetLabels: labels }),
  finishHydration: () => set({ hydrating: false }),
  setStartupError: message => set({ error: message, hydrating: false }),
  retryStartup: () => set(s => ({ hydrating: true, startedAt: Date.now(), error: null, retryToken: s.retryToken + 1 })),
  resetStartup: () => set({ hydrating: false, datasetLabels: [], startedAt: null, error: null, retryToken: 0 }),
}));
