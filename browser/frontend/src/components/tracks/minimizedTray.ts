import type { Dataset, PanelConfig } from '../../types';
import type { MinimizedBarPosition } from '../../stores/minimizedBarStore';
import { getDatasetDisplayLabel, getDatasetHoverLabel } from '../../utils/datasetLabels';

/**
 * Minimized dataset panels are listed in one place (M18; 3.2 DESIGN_POPOUT_CHECKPOINTS §2): the minimized-panels bar,
 * directly below the dataset panels and above the analysis panels (or, by the setting, between the main controls and
 * the datasets). It replaced the analysis strip's buttons, the tray under the panels and the rail's round tiles.
 * The bar is there only while something is minimized.
 */
export function minimizedPanels<P extends Pick<PanelConfig, 'collapsed' | 'contentType'>>(panels: readonly P[]): P[] {
  return panels.filter(p => p.collapsed && p.contentType === 'dataset');
}

export function minimizedBarShown(panels: readonly Pick<PanelConfig, 'collapsed' | 'contentType'>[]): boolean {
  return panels.some(p => p.collapsed && p.contentType === 'dataset');
}

/**
 * Where the bar goes among the panel rows: the index of the row group it is drawn after, -1 for before every row.
 * 'below-datasets': after the last row that shows a dataset panel (before every row when none shows one, as when all
 * are minimized). 'above-datasets': before every row.
 */
export function minimizedBarSlot(
  rowGroups: readonly { panels: readonly Pick<PanelConfig, 'contentType'>[] }[],
  position: MinimizedBarPosition,
): number {
  if (position === 'above-datasets') return -1;
  let slot = -1;
  rowGroups.forEach((g, i) => { if (g.panels.some(p => p.contentType === 'dataset')) slot = i; });
  return slot;
}

export interface MinimizedLabel {
  panelId: string;
  name: string;
  hover: string;
  color: string;
  /** "pop-out of WT" for a pop-out (PanelConfig.popOutOf), else null. */
  popOutOf: string | null;
}

/** The bar's labels, in the panels' order (a session keeps that order). */
export function minimizedLabels(
  panels: readonly PanelConfig[],
  datasets: readonly Pick<Dataset, 'id' | 'label' | 'color'>[],
): MinimizedLabel[] {
  const byId = new Map(datasets.map(d => [d.id, d]));
  return minimizedPanels(panels).map(p => {
    const ds = p.datasetId ? byId.get(p.datasetId) : undefined;
    const subset = p.readSubset;
    const name = ds ? getDatasetDisplayLabel(ds as Dataset, 32) : (p.datasetId ?? 'Panel');
    const source = p.popOutOf ? byId.get(p.popOutOf) : undefined;
    return {
      panelId: p.id,
      name,
      hover: ds ? getDatasetHoverLabel(ds as Dataset) : name,
      color: subset?.colour || ds?.color || '#666666',
      popOutOf: p.popOutOf ? (source ? getDatasetDisplayLabel(source as Dataset, 24) : p.popOutOf) : null,
    };
  });
}

/**
 * Where the bar is drawn: the setting, except above the datasets while a panel is maximised in place (the rows under
 * it are hidden) or when, below the datasets, it would fall past the bottom of the panel area (rows at their minimum
 * height in a short window): never clipped out of reach.
 */
export function minimizedBarPlacement(position: MinimizedBarPosition, layout: {
  /** Each row group in order: folded, and whether it holds a dataset panel. */
  rows: readonly { folded: boolean; hasDataset: boolean }[];
  containerHeight: number;
  /** Above the rows: the analysis strip (0 in rail mode). */
  top: number;
  rowHeight: number;
  rowHeaderHeight: number;
  barHeight: number;
  fullView: boolean;
}): MinimizedBarPosition {
  if (position === 'above-datasets' || layout.fullView) return 'above-datasets';
  let slot = -1;
  layout.rows.forEach((r, i) => { if (r.hasDataset) slot = i; });
  let bottom = layout.top;
  for (let i = 0; i <= slot; i++) bottom += layout.rowHeaderHeight + (layout.rows[i].folded ? 0 : layout.rowHeight);
  return bottom + layout.barHeight > layout.containerHeight ? 'above-datasets' : 'below-datasets';
}
