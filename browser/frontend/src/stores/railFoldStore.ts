/**
 * Which rail groups the viewer folded or unfolded (plugins/railGroups). A per-viewer preference like the launcher
 * mode: localStorage `fiberbrowser_rail_folds`, never part of a session (BrowserClient has no method for it).
 */
import { create } from 'zustand';
import { readRailFolds, writeRailFolds, type RailFoldOverrides, type RailGroup } from '../plugins/railGroups';

interface RailFoldState {
  /** The viewer's own toggles (a group not listed takes its default). */
  folds: RailFoldOverrides;
  /** railAutoFold: the group of an open panel never folds. */
  autoFold: boolean;
  /** Fold or unfold one group (remembered for this viewer). */
  setFolded: (group: RailGroup, folded: boolean) => void;
  setAutoFold: (on: boolean) => void;
  /** Read the stored preference again (another tab changed it; tests). */
  reload: () => void;
}

const initial = readRailFolds();

export const useRailFoldStore = create<RailFoldState>((set, get) => ({
  folds: initial.folds,
  autoFold: initial.autoFold,
  setFolded: (group, folded) => {
    const folds = { ...get().folds, [group]: folded };
    writeRailFolds({ folds, autoFold: get().autoFold });
    set({ folds });
  },
  setAutoFold: (on) => {
    writeRailFolds({ folds: get().folds, autoFold: on });
    set({ autoFold: on });
  },
  reload: () => set(readRailFolds()),
}));
