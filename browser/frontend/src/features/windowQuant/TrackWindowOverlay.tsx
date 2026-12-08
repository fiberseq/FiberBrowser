/**
 * The quantification window on a metaprofile row (the default metaprofile composite row and the legacy MetaTrack).
 *
 * 3.1.2: the row carries no controls. The x-axis, Select window, the window's coordinates and Quantify live in the
 * Quantify window panel, and the relative axis has its own band under the plot (RelativeAxisRow). Here, only while
 * that panel is on screen (open, not minimized, not behind another drawer tab): the window's band with its handles (a drag in Select window mode, or Shift + drag, sets it and
 * never zooms or pans), and while selecting, a short hint. With the panel closed the row is the plain plot.
 * Hidden while a figure or panel is exported.
 */
import { useEffect, useState } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { useDrawerTabsStore } from '../../stores/drawerTabsStore';
import { QUANT_PANEL } from './panel';
import { WindowBand } from './WindowBand';
import { SELECT_HINT } from './AxisControls';

export function TrackWindowOverlay({ width, height, sidebarWidth, view, reversed }: {
  width: number; height: number; sidebarWidth: number; view: { chrom: string; start: number; end: number; genome?: string | null }; reversed: boolean;
}) {
  const [shiftDown, setShiftDown] = useState(false);
  const panelId = useBrowserStore(s => s.panels.find(p => p.contentType === QUANT_PANEL && !p.collapsed)?.id ?? null);
  const behindTab = useDrawerTabsStore(s => (panelId ? s.hidden[panelId] != null : false));
  const panelOpen = !!panelId && !behindTab;
  useEffect(() => {
    if (!panelOpen) return;
    const on = (e: KeyboardEvent) => setShiftDown(e.shiftKey);
    const blur = () => setShiftDown(false);
    window.addEventListener('keydown', on); window.addEventListener('keyup', on); window.addEventListener('blur', blur);
    return () => { window.removeEventListener('keydown', on); window.removeEventListener('keyup', on); window.removeEventListener('blur', blur); };
  }, [panelOpen]);
  const selecting = useBrowserStore(s => !!s.quantSelecting);
  const exporting = useBrowserStore(s => s.exportInProgress);
  if (exporting || !(panelOpen || selecting)) return null;
  const plotW = Math.max(1, width - sidebarWidth);
  return (
    <>
      <WindowBand geom={{ left: sidebarWidth, width: plotW, top: 0, height }} view={view} reversed={reversed} armed={shiftDown || selecting} testId="quant-track-band" />
      {selecting && (
        <div className="pointer-events-none absolute left-1/2 top-1 z-10 -translate-x-1/2 rounded bg-amber-100/95 px-2 py-0.5 text-[10px] font-medium text-amber-950 shadow-sm dark:bg-amber-900/90 dark:text-amber-50"
          data-testid="quant-track-select-hint">{SELECT_HINT}</div>
      )}
    </>
  );
}
