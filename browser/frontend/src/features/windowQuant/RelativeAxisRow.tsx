/**
 * The relative x-axis under a metaprofile plot in the main view (relativeAxisBand.ts): drawn like the genome ruler
 * (AxisTrack: the same background, 9px #666 labels, #ccc ticks and baseline), in its own band under the plot.
 */
import { useEffect, useRef } from 'react';
import { setupHighDpiCanvas, useCanvasRenderVersion } from '../../utils/canvasUtils';
import { TRACK_BACKGROUND } from '../../components/tracks/TrackContainerConstants';
import type { ResolvedAnchor } from './axisFrame';
import { relativeAxisLabel, relativeAxisTicks } from './relativeAxisBand';

const FONT = '9px sans-serif';

export function RelativeAxisRow({ width, height, gutter, view, reversed, anchor, testId = 'quant-track-axis' }: {
  width: number; height: number; gutter: number; view: { start: number; end: number }; reversed: boolean; anchor: ResolvedAnchor; testId?: string;
}) {
  const ref = useRef<HTMLCanvasElement>(null);
  const renderVersion = useCanvasRenderVersion();
  const label = relativeAxisLabel(anchor);
  // The label's right edge (9px sans-serif is about 4.6 px a character; the canvas measures it when it draws).
  const labelRight = gutter + 4 + label.length * 4.6 + 8;
  const ticks = relativeAxisTicks(view, reversed, anchor, width, gutter, { labelRight });
  useEffect(() => {
    const canvas = ref.current;
    if (!canvas) return;
    const ctx = setupHighDpiCanvas(canvas, width, height);
    if (!ctx) return;
    ctx.fillStyle = TRACK_BACKGROUND.axis;
    ctx.fillRect(0, 0, width, height);
    // The baseline on the plot's bottom edge, ticks down, labels under them.
    ctx.strokeStyle = '#ccc';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(gutter, 0.5);
    ctx.lineTo(width, 0.5);
    ctx.stroke();
    ctx.textBaseline = 'top';
    ctx.textAlign = 'center';
    for (const t of ticks) {
      const x = Math.round(t.x) + 0.5;
      ctx.strokeStyle = t.zero ? '#666' : '#ccc';
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, 5);
      ctx.stroke();
      ctx.fillStyle = t.zero ? '#333' : '#666';
      ctx.font = t.zero ? `bold ${FONT}` : FONT;
      ctx.fillText(t.label, x, 6);
    }
    ctx.textAlign = 'left';
    ctx.fillStyle = '#666';
    ctx.font = FONT;
    ctx.fillText(label, gutter + 4, 6);
  }, [width, height, gutter, label, JSON.stringify(ticks), renderVersion]);   // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <canvas ref={ref} width={width} height={height} className="block select-none" style={{ width, height }}
      data-testid={testId} data-ticks={JSON.stringify(ticks.map(t => [+t.t.toFixed(4), t.label]))} data-anchor-label={anchor.axisLabel}
      aria-label={anchor.axisLabel} role="img" />
  );
}
