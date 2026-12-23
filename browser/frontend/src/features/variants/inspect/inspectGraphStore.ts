/**
 * What Inspect › Graph resolved for a focus (3.2.1, V4), so the variant card above it can copy the carried allele's
 * bases and show its source span without asking again. This page only, by focus id.
 */
import { create } from 'zustand';

export interface ResolvedGraph {
  /** The carried allele's bases (loaded on request). */
  loadSequence?: () => Promise<string>;
  /** Move a source or path view to the carried allele's span. */
  showSource?: () => void;
}

export const useInspectGraph = create<{ byFocus: Record<string, ResolvedGraph | null>; put: (focusId: string, g: ResolvedGraph | null) => void }>(set => ({
  byFocus: {},
  put: (focusId, g) => set(s => ({ byFocus: { ...s.byFocus, [focusId]: g } })),
}));
