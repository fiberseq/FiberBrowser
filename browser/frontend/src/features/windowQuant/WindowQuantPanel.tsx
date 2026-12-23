/**
 * Quantify window as an analysis panel (3.1.2; it was a floating card over the reads): the metaprofile and its x-axis
 * (the relative axis band under the metaprofiles is turned on and sized here), Select window, the window's
 * coordinates and + Window (3.2: several windows), then the Quantify card. The hub's Compare › Quantify shows the same
 * Metaprofile section and links here for the windows. The panel's own header closes, minimizes and docks it like every other
 * analysis panel; its body scrolls, so picking measures or a result arriving never resizes the panel.
 */
import { useEffect } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { DEFAULT_METAPROFILE_ID } from '../../types';
import { usePlotTargets } from '../plots/usePlotTargets';
import type { AnalysisPanelProps } from '../../plugins/types';
import { QuantifyCard, QuantWindowBar } from './QuantifyCard';
import { DEFAULT_AXIS_FRAME } from './axisFrame';
import { RELATIVE_AXIS_ROW_MAX, RELATIVE_AXIS_ROW_MIN, relativeAxisHeight } from './relativeAxisBand';

const box = 'rounded-md border border-gray-200 p-2 dark:border-gray-700';

/**
 * Show the default metaprofile, and the relative axis band under the metaprofiles (with its height). The panel's
 * Metaprofile section, also shown in the hub's Compare › Quantify (`testId` = that host's prefix).
 */
export function MetaprofileDisplayControls({ testId = 'quant-panel' }: { testId?: string }) {
  const meta = useBrowserStore(s => s.compositeTracks.find(c => c.id === DEFAULT_METAPROFILE_ID) ?? null);
  const updateComposite = useBrowserStore(s => s.updateComposite);
  const frame = useBrowserStore(s => s.windowQuant?.axis ?? DEFAULT_AXIS_FRAME);
  const setAxis = useBrowserStore(s => s.setQuantAxis);
  const relative = frame.mode === 'relative';
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px]" data-testid={`${testId}-metaprofile`}>
      {meta && (
        <label className="inline-flex items-center gap-1" title="The metaprofile row in the dataset panels (the profile of the active layers)">
          <input type="checkbox" data-testid={`${testId}-show-metaprofile`} checked={meta.visible !== false}
            onChange={e => updateComposite(DEFAULT_METAPROFILE_ID, { visible: e.target.checked })} />
          Metaprofile in the main view
        </label>
      )}
      <label className={`inline-flex items-center gap-1 ${relative ? '' : 'text-ink-muted'}`}
        title={relative ? 'A relative x-axis under each metaprofile in the main view (the row grows by its height; the plot keeps its size)' : 'Set the x-axis to Relative first'}>
        <input type="checkbox" data-testid={`${testId}-relative-axis`} disabled={!relative} checked={relative && frame.ruler !== false}
          onChange={e => setAxis({ ruler: e.target.checked })} />
        Relative axis under the metaprofiles
      </label>
      {relative && frame.ruler !== false && (
        <label className="inline-flex items-center gap-1" title="The axis band's height (px); the metaprofile row grows by it">
          height
          <input type="number" className="input-tool min-h-0 w-14 py-0.5 text-[11px]" data-testid={`${testId}-axis-height`} min={RELATIVE_AXIS_ROW_MIN} max={RELATIVE_AXIS_ROW_MAX}
            value={relativeAxisHeight(frame)} onChange={e => { const v = Number(e.target.value); if (Number.isFinite(v) && v > 0) setAxis({ rulerHeight: v }); }} />
          px
        </label>
      )}
    </div>
  );
}

export function WindowQuantPanel({ width }: AnalysisPanelProps) {
  // The view the card quantifies (the active panel's, as useWindowQuant reads it), so a typed window lands on it.
  const view = usePlotTargets().allReads;
  const setSelecting = useBrowserStore(s => s.setQuantSelecting);
  // Leaving the panel (closed or minimized) ends Select window mode: no armed drag is left behind on the reads.
  useEffect(() => () => setSelecting?.(false), [setSelecting]);
  const cardWidth = Math.max(280, Math.round((width ?? 640) - 24));
  return (
    <div className="flex flex-col gap-2 p-2" data-testid="quant-host">
      <section className={box} data-testid="quant-panel-display">
        <div className="mb-1 text-[10px] font-semibold uppercase tracking-wide text-ink-muted">Metaprofile</div>
        <MetaprofileDisplayControls />
      </section>
      <section className={box}>
        <QuantWindowBar view={{ chrom: view.chrom, start: view.start, end: view.end, genome: view.genome }} origin="track" testId="quant-host-window-bar" addButton />
      </section>
      <QuantifyCard origin="track" width={cardWidth} testId="quant-host-card" closable={false} />
    </div>
  );
}
