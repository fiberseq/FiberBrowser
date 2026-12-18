/** Loading feedback UI: the 250 ms delay (no flicker), the panel's bar, label and dimming, the toolbar's chip and its
 * job list, and no feedback in a figure capture. */
import { act, createRef } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { PanelBusy, ToolbarActivity } from './ActivityFeedback';
import { beginActivity as beginRaw, flushActivities, resetActivities, syncActivity } from '../stores/activityStore';

/** Activities are published once per microtask: publish at once here (inside act). */
function beginActivity(a: Parameters<typeof beginRaw>[0]) {
  const h = beginRaw(a);
  flushActivities();
  return { ...h, update: (p: Parameters<typeof h.update>[0]) => { h.update(p); flushActivities(); },
    end: () => { h.end(); flushActivities(); } };
}
import { useBrowserStore } from '../stores/browserStore';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root; let host: HTMLDivElement;
const q = (id: string) => host.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;

function Panel({ k }: { k: string }) {
  const body = createRef<HTMLDivElement>() as React.RefObject<HTMLDivElement>;
  return <div><PanelBusy stateKey={k} bodyRef={body} /><div ref={body} data-panel-body data-testid="body" /></div>;
}

describe('loading feedback', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resetActivities();
    useBrowserStore.setState({ exportInProgress: false, clusterRefill: true, clusterFocus: {} } as never);
    host = document.createElement('div'); document.body.appendChild(host);
    root = createRoot(host);
  });
  afterEach(() => { act(() => root.unmount()); host.remove(); vi.useRealTimers(); });

  it('a panel shows nothing under 250 ms, then its bar and label, and dims its content; all clear when it ends', () => {
    act(() => root.render(<Panel k="A" />));
    let h!: ReturnType<typeof beginActivity>;
    act(() => { h = beginActivity({ label: 'Filling from all reads…', scope: ['A'] }); });
    act(() => { vi.advanceTimersByTime(200); });
    expect(q('panel-busy')).toBeNull();
    expect(q('body')!.dataset.busy).toBeUndefined();
    act(() => { vi.advanceTimersByTime(80); });
    expect(q('panel-busy')!.textContent).toBe('Filling from all reads…');
    expect(host.querySelector('.fb-busy-bar')).not.toBeNull();
    expect(q('body')!.dataset.busy).toBe('1');
    act(() => h.update({ progress: { done: 1200, total: 24112, unit: 'reads' } }));
    expect(q('panel-busy')!.textContent).toContain(`${(1200).toLocaleString()} / ${(24112).toLocaleString()} reads`);
    act(() => h.end());
    expect(q('panel-busy')).toBeNull();
    expect(q('body')!.dataset.busy).toBeUndefined();
  });

  it('work that ends within 250 ms never shows', () => {
    act(() => root.render(<Panel k="A" />));
    act(() => { const h = beginActivity({ label: 'Loading reads…', scope: ['A'] }); vi.advanceTimersByTime(240); h.end(); });
    act(() => { vi.advanceTimersByTime(500); });
    expect(q('panel-busy')).toBeNull();
  });

  it('work that ended under 250 ms never shows, even before its end is published', () => {
    act(() => root.render(<Panel k="A" />));
    act(() => { const h = beginRaw({ label: 'Updating reads…', scope: ['A'] }); flushActivities(); vi.advanceTimersByTime(220); h.end(); });
    // The end is not published yet (the publication throttle): the reveal timer fires at 250 ms.
    act(() => { vi.advanceTimersByTime(40); });
    expect(q('panel-busy')).toBeNull();
    act(() => { vi.advanceTimersByTime(200); });
    expect(q('panel-busy')).toBeNull();
  });

  it('a state that restarts under the same id is shown for its new run\'s age, not the old one\'s', () => {
    act(() => root.render(<Panel k="A" />));
    const reads = { label: 'Updating reads…', scope: ['A'] };
    act(() => { syncActivity('m:reads:A', reads); vi.advanceTimersByTime(220); syncActivity('m:reads:A', null); });
    act(() => { vi.advanceTimersByTime(15); syncActivity('m:reads:A', reads); });
    act(() => { vi.advanceTimersByTime(25); });
    expect(q('panel-busy')).toBeNull();
    act(() => { vi.advanceTimersByTime(40); });
    expect(q('panel-busy')).toBeNull();
    act(() => { vi.advanceTimersByTime(300); });
    expect(q('panel-busy')!.textContent).toBe('Updating reads…');
  });

  it('the toolbar shows a run of short requests in a row once the run lasts 250 ms', () => {
    act(() => root.render(<ToolbarActivity legacy={null} />));
    act(() => {
      for (let i = 0; i < 8; i++) { const h = beginRaw({ label: 'Exporting…', path: '/api/reads/export_bam' }); vi.advanceTimersByTime(190); h.end(); }
    });
    // (Checked while the eighth is running.)
    act(() => { beginRaw({ label: 'Exporting…', path: '/api/reads/export_bam' }); vi.advanceTimersByTime(120); });
    expect(q('activity-indicator')!.style.visibility).toBe('visible');
    expect(q('activity-indicator-label')!.textContent).toBe('Exporting…');
  });

  it('another panel\'s work does not show on this one', () => {
    act(() => root.render(<Panel k="A" />));
    act(() => { beginActivity({ label: 'Loading reads…', scope: ['B'] }); vi.advanceTimersByTime(300); });
    expect(q('panel-busy')).toBeNull();
  });

  it('the toolbar chip names the oldest job, counts the rest, and lists them on hover', () => {
    act(() => root.render(<ToolbarActivity legacy={null} />));
    expect(q('activity-indicator')!.style.visibility).toBe('hidden');
    act(() => { beginActivity({ label: 'Clustering…' }); vi.advanceTimersByTime(10); beginActivity({ label: 'Loading reads…', scope: ['A'] }); });
    act(() => { vi.advanceTimersByTime(300); });
    expect(q('activity-indicator')!.style.visibility).toBe('visible');
    expect(q('activity-indicator-label')!.textContent).toBe('Clustering…');
    expect(q('activity-indicator-more')!.textContent).toBe('+1');
    act(() => { q('activity-indicator')!.dispatchEvent(new MouseEvent('mouseover', { bubbles: true })); });
    expect([...host.querySelectorAll('[data-testid="activity-list-item"]')].map(e => e.textContent)).toEqual([
      expect.stringContaining('Clustering…'), expect.stringContaining('Loading reads…'),
    ]);
  });

  it('a panel re-renders only for its own work, not for unrelated requests', () => {
    let renders = 0;
    function Probe() { renders += 1; return <PanelBusy stateKey="A" bodyRef={createRef<HTMLDivElement>() as React.RefObject<HTMLDivElement>} />; }
    act(() => root.render(<Probe />));
    const before = renders;
    act(() => { for (let i = 0; i < 5; i++) beginActivity({ label: 'Computing variants…' }).end(); });
    expect(renders).toBe(before);
  });

  it('the old status line keeps its test id and shows at once', () => {
    act(() => root.render(<ToolbarActivity legacy="Clustering..." />));
    expect(q('nav-status')!.textContent).toBe('Clustering...');
  });

  it('nothing shows while a figure is captured', () => {
    act(() => root.render(<><Panel k="A" /><ToolbarActivity legacy={null} /></>));
    act(() => { useBrowserStore.setState({ exportInProgress: true } as never); beginActivity({ label: 'Loading reads…', scope: ['A'] }); vi.advanceTimersByTime(400); });
    expect(q('panel-busy')).toBeNull();
    expect(q('body')!.dataset.busy).toBeUndefined();
    expect(q('activity-indicator')!.style.visibility).toBe('hidden');
    expect(q('activity-status')).toBeNull();
  });
});
