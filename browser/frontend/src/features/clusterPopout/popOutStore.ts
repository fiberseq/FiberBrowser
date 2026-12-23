/** UI state for the Pop out clusters picker dialog (3.2). */
import { create } from 'zustand';

interface ClusterPopoutStoreState {
  open: boolean;
  invokedPanelId: string | null;
  initialClusterIds: number[] | null;
  openPicker: (opts?: { invokedPanelId?: string | null; clusterIds?: number[] | null }) => void;
  closePicker: () => void;
}

export const useClusterPopoutStore = create<ClusterPopoutStoreState>((set) => ({
  open: false,
  invokedPanelId: null,
  initialClusterIds: null,
  openPicker: (opts) => set({
    open: true,
    invokedPanelId: opts?.invokedPanelId ?? null,
    initialClusterIds: opts?.clusterIds ?? null,
  }),
  closePicker: () => set({ open: false, invokedPanelId: null, initialClusterIds: null }),
}));
