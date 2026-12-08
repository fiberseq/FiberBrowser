/**
 * The relative axis band under the main view's metaprofile rows (relativeAxisBand.ts), for the track dispatcher: the
 * band a row gets for a panel's view (null: none), and the row's content with the band under it. The dispatcher adds
 * the band's height to the row's slot (render and fixed height alike), so the plot keeps its height and the tracks
 * under it move down.
 *
 * Each panel's band follows that panel: its orientation (panelReversed, as its reads and curves) and, for a panel at
 * its own locus (Each panel navigates, a split moved elsewhere) or on another assembly, genes loaded for its own view.
 * The genes come from anchorGenes.ts, the same source the window band, the window fields and the quantification use.
 */
import { useCallback } from 'react';
import type { ReactNode } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { panelReversed } from '../../hooks/usePanelDisplayStore';
import { isOwnView, ownViewGenes, useAnchorGenesTick } from './anchorGenes';
import type { Gene } from '../../types';
import { isMetaChrom } from '../metaLocus/metaChrom';
import { DEFAULT_AXIS_FRAME, type AxisFrame, type ResolvedAnchor } from './axisFrame';
import { relativeAxisHeight, relativeAxisRowAnchor } from './relativeAxisBand';
import { RelativeAxisRow } from './RelativeAxisRow';

export interface MetaprofileAxisBand { anchor: ResolvedAnchor; height: number; view: { chrom: string; start: number; end: number }; reversed: boolean }

export { ANCHOR_GENE_PAD, anchorGeneRange, resetOwnViewGenesForTests } from './anchorGenes';

const needsGenes = (f: AxisFrame) => f.mode === 'relative' && f.ruler !== false && (f.anchor === 'tss' || f.anchor === 'gene-end');

export function useMetaprofileAxisBand(): {
  bandFor: (view: { chrom: string; start: number; end: number }, panelId?: string | null, genome?: string | null) => MetaprofileAxisBand | null;
  withBand: (content: ReactNode, band: MetaprofileAxisBand, plotHeight: number, width: number, gutter: number) => ReactNode;
} {
  const frame = useBrowserStore(s => s.windowQuant?.axis ?? DEFAULT_AXIS_FRAME);
  const genes = useBrowserStore(s => s.genes);
  const isReversed = useBrowserStore(s => s.isReversed);
  const navigationMode = useBrowserStore(s => s.navigationMode);
  const panels = useBrowserStore(s => s.panels);
  const mainChrom = useBrowserStore(s => s.chrom);
  const mainStart = useBrowserStore(s => s.start);
  const mainEnd = useBrowserStore(s => s.end);
  const gtfGeneration = useBrowserStore(s => s.refreshGeneration);
  const geneTick = useAnchorGenesTick();
  const bandFor = useCallback((view: { chrom: string; start: number; end: number }, panelId?: string | null, genome?: string | null) => {
    const meta = isMetaChrom(view.chrom);
    // Another locus, or another assembly at the same coordinates: its own genes (Codex port-3.2 MED).
    const own = isOwnView(view, genome, { chrom: mainChrom, start: mainStart, end: mainEnd });
    let source: readonly Gene[] = genes;
    if (own && !meta && needsGenes(frame)) {
      const g = ownViewGenes(genome, view, gtfGeneration);
      if (!g) return null;
      source = g;
    }
    const anchor = relativeAxisRowAnchor(frame, view, source, meta);
    if (!anchor) return null;
    const reversed = panelReversed({ panels, navigationMode, isReversed }, panelId ?? null);
    return { anchor, height: relativeAxisHeight(frame), view, reversed };
  }, [frame, genes, panels, navigationMode, isReversed, mainChrom, mainStart, mainEnd, gtfGeneration, geneTick]);   // eslint-disable-line react-hooks/exhaustive-deps
  const withBand = useCallback((content: ReactNode, band: MetaprofileAxisBand, plotHeight: number, width: number, gutter: number) => (
    <div className="flex flex-col" data-testid="metaprofile-axis-slot" style={{ width, height: plotHeight + band.height }}>
      <div className="relative" data-testid="metaprofile-plot-area" style={{ height: plotHeight, flex: '0 0 auto' }}>{content}</div>
      <RelativeAxisRow width={width} height={band.height} gutter={gutter} view={band.view} reversed={band.reversed} anchor={band.anchor} />
    </div>
  ), []);
  return { bandFor, withBand };
}
