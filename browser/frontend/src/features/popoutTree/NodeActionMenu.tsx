import { useEffect, useRef, useState } from 'react';
import { Link, MoreHorizontal, Pencil, Trash } from '../../components/ui/Icons';
import { railTileColor } from '../../utils/railTileColor';
import { formatBytes, nodeDisplayName } from './popoutTreeModel';
import type { PopoutNodeLiveStatus, PopoutTreeFolder, TwinUnit } from './types';

export interface NodeUiCallbacks {
  onActivate: (nodeId: string, addAlongside: boolean) => void;
  onJumpWindow: (unit: TwinUnit) => void;
  onStartRename: (unit: TwinUnit) => void;
  onStartNote: (unit: TwinUnit) => void;
  onMoveToFolder: (nodeIds: string[], folderId: string | null) => void;
  onSaveBranch: (nodeId: string) => void;
  onRequestTrim: (nodeIds: string[], mode: 'this' | 'branch') => void;
  onToggleSelect: (nodeIds: string[]) => void;
  selectedNodeIds: Set<string>;
  folders: readonly PopoutTreeFolder[];
}

export function statusPillStyle(status: PopoutNodeLiveStatus): { text: string; cls: string } {
  switch (status) {
    case 'active':
      return { text: 'Active', cls: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30' };
    case 'minimized':
      return { text: 'Minimized', cls: 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30' };
    case 'mixed':
      return { text: 'Mixed', cls: 'bg-sky-500/15 text-sky-700 dark:text-sky-300 border-sky-500/30' };
    default:
      return { text: 'Closed', cls: 'bg-gray-500/15 text-gray-500 dark:text-gray-400 border-gray-400/30' };
  }
}

export function TwinUnitBadges({ unit }: { unit: TwinUnit }) {
  if (!unit.isTwinPair) {
    return (
      <span className="flex flex-nowrap min-w-0 max-w-full items-center gap-1.5 overflow-hidden">
        <span
          className="h-2.5 w-2.5 flex-shrink-0 rounded-full"
          style={{ backgroundColor: railTileColor(unit.color) }}
          aria-hidden="true"
        />
        <span className="min-w-0 flex-1 truncate font-medium text-gray-800 dark:text-gray-100">
          {unit.displayTitle}
        </span>
      </span>
    );
  }
  return (
    <span
      className="inline-flex min-w-0 flex-wrap items-center gap-1"
      data-twin-pair="true"
      data-testid={`popout-twin-pair-${unit.unitId}`}
      title={`Linked twin pair: ${unit.nodes.map(n => `${nodeDisplayName(n)} (${n.count.toLocaleString()} reads)`).join(' + ')}`}
    >
      <Link size={11} className="flex-shrink-0 text-brand-600 dark:text-brand-400" aria-hidden="true" />
      {unit.nodes.map(n => (
        <span
          key={n.id}
          className="inline-flex max-w-[11rem] items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] font-medium text-white shadow-sm"
          style={{ backgroundColor: railTileColor(n.color) }}
          data-testid={`popout-twin-chip-${n.id}`}
        >
          <span className="truncate">{nodeDisplayName(n)}</span>
          <span className="opacity-80 tabular-nums">{n.count.toLocaleString()}</span>
        </span>
      ))}
    </span>
  );
}

export function NodeStatusChip({ status }: { status: PopoutNodeLiveStatus }) {
  const pill = statusPillStyle(status);
  return (
    <span
      className={`inline-flex flex-shrink-0 items-center rounded border px-1 py-0 text-[9.5px] font-medium leading-[15px] ${pill.cls}`}
      data-node-status={status}
    >
      {pill.text}
    </span>
  );
}

export function NodeActionMenu({
  unit,
  callbacks,
}: {
  unit: TwinUnit;
  callbacks: NodeUiCallbacks;
}) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (!wrapRef.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { e.stopPropagation(); setOpen(false); }
    };
    document.addEventListener('mousedown', onDown, true);
    window.addEventListener('keydown', onKey, true);
    return () => {
      document.removeEventListener('mousedown', onDown, true);
      window.removeEventListener('keydown', onKey, true);
    };
  }, [open]);

  const act = (fn: () => void) => {
    setOpen(false);
    fn();
  };

  const isPopout = unit.kind === 'popout';

  return (
    <div ref={wrapRef} className="relative flex-shrink-0" onClick={e => e.stopPropagation()}>
      <button
        type="button"
        onClick={e => { e.stopPropagation(); setOpen(v => !v); }}
        className="rounded p-0.5 text-gray-500 hover:bg-gray-200/70 hover:text-gray-800 dark:text-gray-400 dark:hover:bg-white/10 dark:hover:text-gray-100"
        title="Node actions"
        aria-label={`Actions for ${unit.displayTitle}`}
        data-testid={`popout-node-menu-${unit.primaryNodeId}`}
      >
        <MoreHorizontal size={13} />
      </button>
      {open && (
        <div
          role="menu"
          data-testid={`popout-node-menu-list-${unit.primaryNodeId}`}
          className="absolute right-0 top-full z-40 mt-0.5 min-w-[172px] rounded-md border border-gray-200 bg-white py-1 text-[11.5px] shadow-lg dark:border-white/10 dark:bg-dark-surface"
        >
          <button
            type="button"
            role="menuitem"
            className="block w-full px-2.5 py-1 text-left text-gray-800 hover:bg-gray-100 dark:text-gray-100 dark:hover:bg-white/10"
            onClick={() => act(() => callbacks.onActivate(unit.primaryNodeId, false))}
            data-testid={`popout-action-focus-${unit.primaryNodeId}`}
          >
            Bring into view
          </button>
          <button
            type="button"
            role="menuitem"
            className="block w-full px-2.5 py-1 text-left text-gray-800 hover:bg-gray-100 dark:text-gray-100 dark:hover:bg-white/10"
            onClick={() => act(() => callbacks.onActivate(unit.primaryNodeId, true))}
            data-testid={`popout-action-alongside-${unit.primaryNodeId}`}
          >
            Open alongside (Shift-click)
          </button>
          {unit.window && !unit.metaLocusName && (
            <button
              type="button"
              role="menuitem"
              className="block w-full px-2.5 py-1 text-left text-gray-800 hover:bg-gray-100 dark:text-gray-100 dark:hover:bg-white/10"
              onClick={() => act(() => callbacks.onJumpWindow(unit))}
              data-testid={`popout-action-jump-${unit.primaryNodeId}`}
            >
              Go to fitted window
            </button>
          )}
          <div className="my-1 border-t border-gray-200/80 dark:border-white/10" />
          <button
            type="button"
            role="menuitem"
            className="flex w-full items-center gap-1.5 px-2.5 py-1 text-left text-gray-800 hover:bg-gray-100 dark:text-gray-100 dark:hover:bg-white/10"
            onClick={() => act(() => callbacks.onStartRename(unit))}
            data-testid={`popout-action-rename-${unit.primaryNodeId}`}
          >
            <Pencil size={11} /> Rename…
          </button>
          <button
            type="button"
            role="menuitem"
            className="block w-full px-2.5 py-1 text-left text-gray-800 hover:bg-gray-100 dark:text-gray-100 dark:hover:bg-white/10"
            onClick={() => act(() => callbacks.onStartNote(unit))}
            data-testid={`popout-action-note-${unit.primaryNodeId}`}
          >
            {unit.note ? 'Edit note…' : 'Add note…'}
          </button>
          {isPopout && callbacks.folders.length > 0 && (
            <div className="border-t border-gray-200/80 py-1 dark:border-white/10">
              <div className="px-2.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-gray-400">
                Move to folder
              </div>
              {callbacks.folders.map(f => (
                <button
                  key={f.id}
                  type="button"
                  role="menuitem"
                  className={`block w-full truncate px-3 py-0.5 text-left hover:bg-gray-100 dark:hover:bg-white/10 ${unit.folderId === f.id ? 'font-semibold text-brand-600 dark:text-brand-300' : 'text-gray-700 dark:text-gray-200'}`}
                  onClick={() => act(() => callbacks.onMoveToFolder(unit.nodeIds, f.id))}
                >
                  {f.name}
                </button>
              ))}
              {unit.folderId && (
                <button
                  type="button"
                  role="menuitem"
                  className="block w-full px-3 py-0.5 text-left text-gray-500 hover:bg-gray-100 dark:text-gray-400 dark:hover:bg-white/10"
                  onClick={() => act(() => callbacks.onMoveToFolder(unit.nodeIds, null))}
                >
                  Unfiled
                </button>
              )}
            </div>
          )}
          <div className="my-1 border-t border-gray-200/80 dark:border-white/10" />
          <button
            type="button"
            role="menuitem"
            className="block w-full px-2.5 py-1 text-left text-gray-800 hover:bg-gray-100 dark:text-gray-100 dark:hover:bg-white/10"
            onClick={() => act(() => callbacks.onSaveBranch(unit.primaryNodeId))}
            data-testid={`popout-action-save-branch-${unit.primaryNodeId}`}
          >
            Save branch…
          </button>
          {isPopout && (
            <>
              <div className="my-1 border-t border-gray-200/80 dark:border-white/10" />
              <button
                type="button"
                role="menuitem"
                className="flex w-full items-center gap-1.5 px-2.5 py-1 text-left text-red-600 hover:bg-red-50 dark:text-red-400 dark:hover:bg-red-500/10"
                onClick={() => act(() => callbacks.onRequestTrim(unit.nodeIds, 'this'))}
                data-testid={`popout-action-trim-this-${unit.primaryNodeId}`}
              >
                <Trash size={11} /> Trim this
              </button>
              <button
                type="button"
                role="menuitem"
                className="flex w-full items-center gap-1.5 px-2.5 py-1 text-left text-red-600 hover:bg-red-50 dark:text-red-400 dark:hover:bg-red-500/10"
                onClick={() => act(() => callbacks.onRequestTrim(unit.nodeIds, 'branch'))}
                data-testid={`popout-action-trim-branch-${unit.primaryNodeId}`}
              >
                <Trash size={11} /> Trim branch
              </button>
            </>
          )}
          {unit.cacheBytes > 0 && (
            <div className="border-t border-gray-200/80 px-2.5 pt-1 text-[10px] text-gray-400 dark:border-white/10">
              Cache: {formatBytes(unit.cacheBytes)}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
