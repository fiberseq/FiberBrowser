import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { MinFootprintsControl, MIN_FOOTPRINTS_SETTINGS } from './MinFootprintsControl';
import { FootprintReadFilters, FOOTPRINT_FILTER_SETTINGS } from './sidebar/view/FootprintReadFilters';
import { useBrowserStore } from '../../stores/browserStore';
import { DEFAULT_MIN_FOOTPRINTS, MIN_FOOTPRINTS_ALL_READS } from '../../stores/uiSlice';
import { openMinFootprintsSetting } from '../../utils/minFootprintsSummary';
import { findSetting } from '../../utils/settingsRegistry';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const counts = (kept: number, uncalled: number, fewer: number, threshold = 5) => ({
  total: kept, kept, hidden: 0, background: 0, detectable: 0, unclassified: 0, unscored: 0, unknown: kept, structure_scored: 0,
  uncalled, uncalled_hidden: uncalled, min_footprints: threshold, min_footprints_hidden: fewer, few_footprints: fewer,
});

const RESET = {
  minFootprints: DEFAULT_MIN_FOOTPRINTS, minFootprintsAuto: true, minFootprintsNotice: null, minFootprintsRelaxed: null,
  minFootprintsAutoRelax: true, minFootprintsBeforeAllReads: DEFAULT_MIN_FOOTPRINTS, signalCounts: {},
  datasets: [{ id: 'ds1', label: 'Sample A', data_type: 'bam' }],
};

let container: HTMLDivElement;
let root: Root;
const q = (id: string) => container.querySelector<HTMLElement>(`[data-testid="${id}"]`);

beforeEach(() => {
  useBrowserStore.setState(RESET as any);
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => root.render(<MinFootprintsControl />));
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  useBrowserStore.setState({ ...RESET, datasets: [] } as any);
});

describe('Min footprints in the toolbar', () => {
  it('shows the default as an active filter, marked as the default, with what it hides in view', () => {
    const chip = q('min-footprints-chip')!;
    expect(chip.textContent).toBe('Min footprints 5(default)');
    expect(chip.dataset.default).toBe('true');
    expect(chip.getAttribute('data-setting-id') ?? chip.parentElement!.getAttribute('data-setting-id')).toBe('view.min-footprints');
    act(() => useBrowserStore.getState().setSignalCounts('ds1', { datasetId: 'ds1', locus: 'chr19|1|2|ds1|||', counts: counts(3202, 3, 26) as any }));
    expect(q('min-footprints-badge')!.textContent).toBe('29 of 3,202 hidden');
    expect(q('min-footprints-badge')!.title).toBe('');
    expect(chip.title).toContain('3 without footprint calls, 26 with fewer than 5 footprint calls');
    // Never worded as a problem.
    expect(chip.title.toLowerCase()).not.toMatch(/warning|error|problem/);
  });

  it('sums the read panels in view, counting each view of a dataset once (split and strand panels)', () => {
    act(() => {
      const s = useBrowserStore.getState();
      s.setSignalCounts('ds1', { datasetId: 'ds1', locus: 'chr19|1|2|ds1|||', counts: counts(1000, 2, 10) as any });
      s.setSignalCounts('ds1:fwd', { datasetId: 'ds1', locus: 'chr19|1|2|ds1|||+', counts: counts(1000, 2, 10) as any });
      s.setSignalCounts('ds2', { datasetId: 'ds2', locus: 'chr19|1|2|ds2|||', counts: counts(500, 0, 40) as any });
    });
    expect(q('min-footprints-badge')!.textContent).toBe('52 of 1,500 hidden');
    expect(q('min-footprints-chip')!.title).toContain('across 2 datasets');
  });

  it('keeps the last count while a new view is counted, never another threshold\'s, nor past the read limit', () => {
    const s = () => useBrowserStore.getState();
    useBrowserStore.setState({ chrom: 'chr1', start: 0, end: 4000, maxRegionForReads: 100_000 } as any);
    act(() => s().setSignalCounts('ds1', { datasetId: 'ds1', locus: 'a', counts: counts(100, 1, 9) as any }));
    // A pan: the counts are cleared, the new ones not in yet.
    act(() => { useBrowserStore.setState({ start: 500, end: 4500 } as any); s().setSignalCounts('ds1', null); });
    expect(q('min-footprints-badge')!.textContent).toBe('10 of 100 hidden');
    expect(q('min-footprints-badge')!.className).toContain('opacity-60');
    // Zoomed out past the read limit: no reads, no counts, nothing claimed.
    act(() => useBrowserStore.setState({ start: 0, end: 500_000 } as any));
    expect(q('min-footprints-badge')).toBeNull();
    act(() => { useBrowserStore.setState({ start: 0, end: 4000 } as any); s().setSignalCounts('ds1', { datasetId: 'ds1', locus: 'a', counts: counts(100, 1, 9) as any }); });
    act(() => { s().setSignalCounts('ds1', null); s().setMinFootprints(10); });
    expect(q('min-footprints-badge')).toBeNull();
  });

  it('says "none hidden" quietly when nothing is hidden, and shows a set threshold without "(default)"', () => {
    act(() => useBrowserStore.getState().setMinFootprints(2));
    act(() => useBrowserStore.getState().setSignalCounts('ds1', { datasetId: 'ds1', locus: 'a', counts: counts(80, 0, 0, 2) as any }));
    expect(q('min-footprints-chip-value')!.textContent).toBe('Min footprints 2');
    expect(q('min-footprints-chip-note')).toBeNull();
    expect(q('min-footprints-badge')!.textContent).toBe('none hidden');
    expect(q('min-footprints-badge')!.className).toContain('fb-minfp-badge-quiet');
  });

  it('opens on one click with the threshold, the default, Reset, All reads and auto-relax', () => {
    act(() => q('min-footprints-chip')!.click());
    const pop = q('min-footprints-popover')!;
    expect(q('min-footprints-help')!.textContent).toMatch(/^Hides reads with fewer footprint calls/);
    expect(q('min-footprints-default')!.textContent).toBe('Default: 5');
    const input = q('min-footprints-input') as HTMLInputElement;
    expect(input.value).toBe('5');
    expect((q('min-footprints-reset') as HTMLButtonElement).disabled).toBe(true);
    expect(q('min-footprints-all-reads')!.textContent).toBe('All reads, including uncalled');
    expect(pop.textContent).toContain('Auto-relax');
    // Escape closes it.
    act(() => { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })); });
    expect(q('min-footprints-popover')).toBeNull();
  });

  it('All reads, including uncalled sets -1 and leaving it returns to the threshold before', () => {
    act(() => useBrowserStore.getState().setMinFootprints(3));
    act(() => q('min-footprints-chip')!.click());
    const box = q('min-footprints-all-reads')!.querySelector<HTMLInputElement>('input')!;
    act(() => box.click());
    expect(useBrowserStore.getState().minFootprints).toBe(MIN_FOOTPRINTS_ALL_READS);
    expect((q('min-footprints-input') as HTMLInputElement).disabled).toBe(true);
    expect(q('min-footprints-chip-value')!.textContent).toBe('All reads');
    expect(q('min-footprints-chip')!.dataset.allReads).toBe('true');
    act(() => box.click());
    expect(useBrowserStore.getState().minFootprints).toBe(3);
  });

  it('Reset to default goes back to 5 and keeps it (auto-relax does not lower it again)', () => {
    act(() => useBrowserStore.getState().setMinFootprints(12));
    act(() => q('min-footprints-chip')!.click());
    act(() => q('min-footprints-reset')!.click());
    const s = useBrowserStore.getState();
    expect(s.minFootprints).toBe(DEFAULT_MIN_FOOTPRINTS);
    expect(s.minFootprintsAuto).toBe(false);
    expect(s.relaxDefaultMinFootprints({ datasetId: 'ds1', label: 'Sample A', hidden: 50 })).toBe(false);
    expect(q('min-footprints-chip-note')!.textContent).toBe('(default)');
  });

  it('says when auto-relax lowered the default, until the setting changes', () => {
    act(() => { useBrowserStore.getState().relaxDefaultMinFootprints({ datasetId: 'ds1', label: 'Sample A', hidden: 4873 }); });
    expect(useBrowserStore.getState().minFootprints).toBe(0);
    const chip = q('min-footprints-chip')!;
    expect(chip.dataset.relaxed).toBe('true');
    expect(q('min-footprints-chip-note')!.textContent).toBe('(auto-relaxed from 5)');
    expect(chip.title).toContain('no read of Sample A in view had 5 footprint calls');
    act(() => chip.click());
    expect(q('min-footprints-relaxed-note')!.textContent).toContain('Sample A');
    // The record outlives the panel's dismissable notice.
    act(() => useBrowserStore.getState().dismissMinFootprintsNotice());
    expect(q('min-footprints-chip')!.dataset.relaxed).toBe('true');
    act(() => useBrowserStore.getState().setMinFootprints(3));
    expect(q('min-footprints-chip')!.dataset.relaxed).toBe('false');
    expect(useBrowserStore.getState().minFootprintsRelaxed).toBeNull();
  });

  it('auto-relax off: the default stays, whatever it hides', () => {
    act(() => q('min-footprints-chip')!.click());
    const box = q('min-footprints-auto-relax')!.querySelector<HTMLInputElement>('input')!;
    expect(box.checked).toBe(true);
    act(() => box.click());
    expect(useBrowserStore.getState().minFootprintsAutoRelax).toBe(false);
    expect(useBrowserStore.getState().relaxDefaultMinFootprints({ datasetId: 'ds1', label: 'A', hidden: 100 })).toBe(false);
    expect(useBrowserStore.getState().minFootprints).toBe(DEFAULT_MIN_FOOTPRINTS);
  });

  it('opens from elsewhere (the sidebar pointer, a read panel\'s notice)', () => {
    act(() => openMinFootprintsSetting('test'));
    expect(q('min-footprints-popover')).not.toBeNull();
  });

  it('a threshold typed and left by a click elsewhere is applied; Escape drops it', () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    const type = (v: string) => {
      const input = q('min-footprints-input') as HTMLInputElement;
      act(() => { setter.call(input, v); input.dispatchEvent(new Event('input', { bubbles: true })); });
    };
    act(() => q('min-footprints-chip')!.click());
    type('7');
    act(() => { document.body.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true })); });
    expect(q('min-footprints-popover')).toBeNull();
    expect(useBrowserStore.getState().minFootprints).toBe(7);
    act(() => q('min-footprints-chip')!.click());
    type('9');
    act(() => { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })); });
    expect(q('min-footprints-popover')).toBeNull();
    expect(useBrowserStore.getState().minFootprints).toBe(7);
  });

  it('typing a threshold applies it on Enter', () => {
    act(() => q('min-footprints-chip')!.click());
    const input = q('min-footprints-input') as HTMLInputElement;
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    act(() => { setter.call(input, '8'); input.dispatchEvent(new Event('input', { bubbles: true })); });
    act(() => { input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); });
    expect(useBrowserStore.getState().minFootprints).toBe(8);
    expect(q('min-footprints-chip-value')!.textContent).toBe('Min footprints 8');
  });
});

describe('one source of truth', () => {
  it('the sidebar no longer edits it: it says where it is and opens the toolbar control', () => {
    const side = document.createElement('div');
    const sideRoot = createRoot(side);
    act(() => sideRoot.render(<FootprintReadFilters />));
    try {
      expect(side.querySelector('[data-testid="min-footprints-input"]')).toBeNull();
      expect(side.querySelector('[data-setting-id="view.min-footprints"]')).toBeNull();
      expect(side.querySelector('[data-testid="min-footprints-sidebar-pointer"]')!.textContent)
        .toContain('Min footprints (5, the default) is in the toolbar’s Filter group'.replace('’', "'"));
      act(() => side.querySelector<HTMLButtonElement>('[data-testid="min-footprints-sidebar-open"]')!.click());
      expect(q('min-footprints-popover')).not.toBeNull();
    } finally {
      act(() => sideRoot.unmount());
    }
  });

  it('the setting is the toolbar\'s, under its old id, found by the uncalled words', () => {
    const def = findSetting('view.min-footprints')!;
    expect(def).toBe(MIN_FOOTPRINTS_SETTINGS.minFootprints);
    expect(def.location).toMatchObject({ kind: 'toolbar', group: 'filter' });
    expect(def.keywords).toContain('all reads, including uncalled');
    expect((FOOTPRINT_FILTER_SETTINGS as Record<string, unknown>).minFootprints).toBeUndefined();
    expect('hideUncalledReads' in useBrowserStore.getState()).toBe(false);
  });

  it('settings search and ⌘K land on the toolbar control', async () => {
    const { revealSetting } = await import('../../utils/revealSetting');
    container.setAttribute('data-testid', 'operations-toolbar');
    const ok = await revealSetting(MIN_FOOTPRINTS_SETTINGS.minFootprints);
    expect(ok).toBe(true);
    expect(q('min-footprints-chip')!.hasAttribute('data-setting-revealed')).toBe(true);
    expect(document.activeElement).toBe(q('min-footprints-chip'));
  });

  it('the automatic relax never turns on All reads (0 keeps uncalled reads hidden)', () => {
    useBrowserStore.setState({ minFootprints: MIN_FOOTPRINTS_ALL_READS, minFootprintsAuto: true } as any);
    expect(useBrowserStore.getState().relaxDefaultMinFootprints({ datasetId: 'ds', label: 'ds', hidden: 100 })).toBe(false);
  });
});

describe('copilot set_min_footprints', () => {
  it('accepts the "All reads, including uncalled" choice by name or as -1', async () => {
    const { executeBrowserAction } = await import('../../actions/browserActions');
    for (const value of ['all', 'All reads, including uncalled', -1]) {
      useBrowserStore.setState({ minFootprints: 5 } as any);
      const message = await executeBrowserAction({ type: 'set_min_footprints', value } as any);
      expect(useBrowserStore.getState().minFootprints).toBe(MIN_FOOTPRINTS_ALL_READS);
      expect(String(message)).toContain('All reads, including uncalled');
    }
    await executeBrowserAction({ type: 'set_min_footprints', value: 0 } as any);
    expect(useBrowserStore.getState().minFootprints).toBe(0);
  });
});
