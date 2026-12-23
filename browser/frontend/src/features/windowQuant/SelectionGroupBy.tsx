/**
 * Quantify by selection's grouping: one selected class's carriers vs non-carriers (default: the first), or every
 * combination of the selected classes (owner answer Q10). Shown where the comparison is "the selected classes".
 */
import { selectionPlanText, SELECT_EVERY, type SelectionPlan } from './selection';
import type { QuantSpec } from './spec';

const sel = 'input-tool min-h-0 py-0.5 text-[11px]';

export function SelectionGroupByControl({ spec, plan, onChange, testId = 'quant-selection-group-by' }: {
  spec: QuantSpec; plan: SelectionPlan | null; onChange: (patch: Partial<QuantSpec>) => void; testId?: string;
}) {
  const columns = plan?.columns ?? [];
  if (!columns.length) return <span className="text-[11px] text-ink-muted" data-testid={testId}>groups from: no classes selected</span>;
  const value = plan!.mode === 'every' ? SELECT_EVERY : plan!.groupIdx.length === 1 ? columns[plan!.groupIdx[0]].key : 'custom';
  return (
    <label className="flex items-center gap-1 text-[11px]" title="Groups are the combinations of the selected classes, from the reads callable for every selected class (as Combinations counts them)">groups from
      <select className={sel} value={value} aria-label="Selection groups" data-testid={testId}
        onChange={e => onChange({ selectionGroupBy: e.target.value === SELECT_EVERY ? [SELECT_EVERY] : e.target.value === columns[0].key ? [] : [e.target.value], reference: null })}>
        {columns.map(c => <option key={c.key} value={c.key}>{c.short} carriers vs non-carriers</option>)}
        <option value={SELECT_EVERY}>every combination ({2 ** columns.length} at most)</option>
        {value === 'custom' && <option value="custom" disabled>{selectionPlanText(plan!)}</option>}
      </select>
      {spec.comparison === 'selection' && <span className="text-ink-muted">× dataset</span>}
    </label>
  );
}
