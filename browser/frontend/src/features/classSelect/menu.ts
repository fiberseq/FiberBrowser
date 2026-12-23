/**
 * Right-click on a class in a track above the reads (footprint classes, NFR variants, regularity geometries): the
 * class joins the selection, and the track's menu opens with the class actions first (TrackContextMenuHost draws it,
 * with the track's own common items after them; never a native dialog). Shift / cmd-click toggles without the menu.
 */
import type React from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import type { FeatureRef } from '../../stores/featureStore';
import { useTrackMenuStore } from '../../stores/trackMenuStore';
import type { SubTrackType } from '../../types';
import type { ContextMenuEntry } from '../../components/tracks/read-track/ReadContextMenu';
import { addClasses, isSelected, runAndReport, selectedColumns, toggleClasses } from './actions';
import { classColumns, classMenuEntries } from './model';

/** The entries for a right-click on `refs` (one class), with the selection as it is now. */
export function classMenuFor(refs: FeatureRef[]): ContextMenuEntry[] {
  const s = useBrowserStore.getState();
  const clicked = classColumns(refs)[0]?.short ?? 'this class';
  const { columns } = selectedColumns();
  return classMenuEntries({ clicked, inSelection: isSelected(refs, s.selectedFeatures), selection: columns.map(c => c.short),
    maxK: s.classSelectParams.maxK, defaultFilter: s.classSelectParams.defaultFilter }) as ContextMenuEntry[];
}

/** A right-click on a class: select it, then open the menu at the pointer (`bare`: the class actions only, for a class
 * list outside the track rows). */
export function openClassMenu(e: React.MouseEvent | MouseEvent, at: { panelId?: string | null; type: SubTrackType; bare?: boolean }, refs: FeatureRef[]): void {
  e.preventDefault();
  e.stopPropagation();
  if (!refs.length) return;
  addClasses(refs);
  const target = e.currentTarget as Element | null;
  const fromRow = target && typeof target.closest === 'function' ? target.closest('[data-track-panel]')?.getAttribute('data-track-panel') : null;
  const panelId = at.panelId ?? fromRow ?? useBrowserStore.getState().panels.find(p => p.contentType === 'dataset')?.id;
  if (!panelId) return;
  const name = classColumns(refs)[0]?.short ?? 'Class';
  useTrackMenuStore.getState().openMenu({
    panelId, type: at.type, x: e.clientX, y: e.clientY, title: `${name} · class selection`,
    own: classMenuFor(refs),
    onOwn: action => runAndReport(action, refs),
    ...(at.bare ? { bare: true } : {}),
  });
}

/** A click with shift / cmd / ctrl: toggle the class in the selection (true: handled). */
export function toggleOnModifier(e: { shiftKey: boolean; metaKey: boolean; ctrlKey: boolean }, refs: FeatureRef[]): boolean {
  if (!(e.shiftKey || e.metaKey || e.ctrlKey) || !refs.length) return false;
  toggleClasses(refs);
  return true;
}
