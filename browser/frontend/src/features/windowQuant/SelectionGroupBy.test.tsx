/** Quantify by selection's grouping control (owner answer Q10): the first class by default, any class, or every combination. */
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';
import { SelectionGroupByControl } from './SelectionGroupBy';
import { selectionPlan } from './selection';
import { normalizeQuantSpec } from './spec';
import type { ClassColumn } from '../classSelect/model';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const col = (key: string, short: string): ClassColumn => ({ key, short, label: short, kind: 'fp-class', typeId: 'fp.class', refs: [] });
const COLUMNS = [col('k1', 'G1'), col('k2', 'FP3'), col('k3', 'N1 V1')];

describe('SelectionGroupByControl', () => {
  it('lists each class (carriers vs non-carriers) and every combination; the first class is the default; picking writes selectionGroupBy', async () => {
    const host = document.createElement('div');
    const root = createRoot(host);
    const onChange = vi.fn();
    const spec = normalizeQuantSpec({ comparison: 'selection' });
    await act(async () => root.render(<SelectionGroupByControl spec={spec} plan={selectionPlan(COLUMNS, spec.selectionGroupBy, 6)} onChange={onChange} />));
    const select = host.querySelector('select')!;
    expect([...select.options].map(o => o.textContent)).toEqual(['G1 carriers vs non-carriers', 'FP3 carriers vs non-carriers', 'N1 V1 carriers vs non-carriers', 'every combination (8 at most)']);
    expect(select.value).toBe('k1');
    const pick = async (v: string) => { await act(async () => { select.value = v; select.dispatchEvent(new Event('change', { bubbles: true })); }); };
    await pick('*');
    expect(onChange).toHaveBeenLastCalledWith({ selectionGroupBy: ['*'], reference: null });
    await pick('k2');
    expect(onChange).toHaveBeenLastCalledWith({ selectionGroupBy: ['k2'], reference: null });
    await pick('k1');
    expect(onChange).toHaveBeenLastCalledWith({ selectionGroupBy: [], reference: null });
    await act(async () => root.render(<SelectionGroupByControl spec={spec} plan={selectionPlan([], [], 6)} onChange={onChange} />));
    expect(host.textContent).toContain('no classes selected');
    act(() => root.unmount());
  });
});
