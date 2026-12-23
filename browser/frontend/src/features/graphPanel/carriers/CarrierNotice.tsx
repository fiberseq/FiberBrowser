/** A carrier action's outcome on the graph panel (a plain notice, dismissible): e.g. no non-carriers here. */
import { useCarrierNotice } from './menu';

export function CarrierNotice() {
  const text = useCarrierNotice(s => s.text);
  const set = useCarrierNotice(s => s.set);
  if (!text) return null;
  return (
    <div data-testid="graph-carrier-notice" className="flex gap-2 px-2 py-1 text-xs text-slate-600 dark:text-slate-300">
      <span>{text}</span><button type="button" onClick={() => set(null)} aria-label="Dismiss notice">×</button>
    </div>
  );
}
