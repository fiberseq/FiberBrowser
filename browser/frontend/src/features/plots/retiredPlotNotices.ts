/**
 * One-line notices for saved plots that named a builder option retired in 3.2 (plotModel `retiredPlotNotes`):
 * raised where saved plots load (a session, crash recovery, the Gallery), shown above the plot until dismissed.
 * Page state only, never saved.
 */
import { create } from 'zustand';
import { retiredPlotNotes } from './plotModel';

interface RetiredPlotNoticeState {
  /** By plot id: what changed. */
  notices: Record<string, string>;
  dismiss: (plotId: string) => void;
}

export const useRetiredPlotNotices = create<RetiredPlotNoticeState>((set) => ({
  notices: {},
  dismiss: (plotId) => set(s => {
    if (!(plotId in s.notices)) return s;
    const notices = { ...s.notices };
    delete notices[plotId];
    return { notices };
  }),
}));

/** Note what a saved plot (as stored) had retired, under the id it loaded with. */
export function noteRetiredPlotOptions(raw: unknown, plotId: string): void {
  const notes = retiredPlotNotes(raw);
  if (!notes.length) return;
  useRetiredPlotNotices.setState(s => ({ notices: { ...s.notices, [plotId]: notes.join(' ') } }));
}

/** A kept card opens in the builder under a new plot id: its notice goes with it. */
export function carryRetiredPlotNotice(fromId: string, toId: string): void {
  const text = useRetiredPlotNotices.getState().notices[fromId];
  if (!text || fromId === toId) return;
  useRetiredPlotNotices.setState(s => ({ notices: { ...s.notices, [toId]: text } }));
}
