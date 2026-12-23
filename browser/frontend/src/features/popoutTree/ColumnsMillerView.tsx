import { ChevronRight } from '../../components/ui/Icons';
import { NodeStatusChip, TwinUnitBadges, type NodeUiCallbacks } from './NodeActionMenu';
import { buildMillerColumns, formatBytes, nodeDisplayName } from './popoutTreeModel';
import type { TreeGroup } from './types';

interface Props {
  groups: readonly TreeGroup[];
  columnsPath: readonly string[];
  onSetColumnsPath: (path: string[]) => void;
  callbacks: NodeUiCallbacks;
}

export function ColumnsMillerView({ groups, columnsPath, onSetColumnsPath, callbacks }: Props) {
  const { columns, selectedUnit } = buildMillerColumns(groups, columnsPath);

  const selectAtColumn = (colIdx: number, key: string, unitPrimaryId?: string, shiftKey = false) => {
    // Build prefix from the RESOLVED selected entries of preceding columns (including implicit defaults; H7).
    const prefix: string[] = [];
    for (let i = 0; i < colIdx; i += 1) {
      const col = columns[i];
      const selectedItem = col?.items.find(it => it.selected) ?? col?.items[0];
      if (selectedItem) prefix.push(selectedItem.key);
    }
    const nextPath = [...prefix, key];
    onSetColumnsPath(nextPath);
    if (unitPrimaryId) {
      callbacks.onActivate(unitPrimaryId, shiftKey);
    }
  };

  return (
    <div
      className="flex flex-nowrap min-h-[210px] max-h-[340px] overflow-x-auto rounded-md border border-gray-200 bg-white divide-x divide-gray-200 dark:border-white/10 dark:bg-dark-bg/40 dark:divide-white/10"
      data-testid="popout-tree-canvas-columns"
    >
      {columns.map((col, colIdx) => (
        <div
          key={`${colIdx}:${col.title}`}
          className="flex w-[132px] flex-shrink-0 flex-col overflow-y-auto"
          data-testid={`popout-miller-col-${colIdx}`}
        >
          <div className="sticky top-0 z-10 border-b border-gray-200/70 bg-gray-50 px-2 py-1 text-[10px] font-semibold uppercase tracking-wide text-gray-500 dark:border-white/10 dark:bg-dark-surface dark:text-gray-400">
            {col.title}
          </div>
          <div className="p-1 space-y-0.5">
            {col.items.map(item => {
              const unit = item.unit;
              const isClosed = unit?.status === 'closed';
              return (
                <button
                  key={item.key}
                  type="button"
                  onClick={e => selectAtColumn(colIdx, item.key, unit?.primaryNodeId, e.shiftKey)}
                  data-testid={unit ? `popout-col-node-${unit.primaryNodeId}` : `popout-col-group-${item.key}`}
                  data-selected={item.selected ? 'true' : undefined}
                  data-status={unit?.status}
                  className={`flex flex-nowrap w-full items-center gap-1 rounded px-1.5 py-1 text-left text-[11px] transition-colors ${
                    item.selected
                      ? 'bg-brand-600/15 font-medium text-brand-800 dark:bg-brand-400/20 dark:text-brand-200'
                      : 'text-gray-700 hover:bg-gray-100 dark:text-gray-200 dark:hover:bg-white/10'
                  } ${isClosed ? 'opacity-60' : ''}`}
                >
                  <div className="min-w-0 flex-1">
                    {unit ? (
                      <div className="truncate">
                        {unit.isTwinPair ? (
                          <span data-twin-pair="true" className="font-medium">
                            {unit.displayTitle}
                          </span>
                        ) : (
                          <span>{unit.shortStepLabel}</span>
                        )}
                      </div>
                    ) : (
                      <div className="truncate">{item.label}</div>
                    )}
                    {item.subtitle && (
                      <div className="truncate text-[9.5px] opacity-75">{item.subtitle}</div>
                    )}
                    {unit?.differentWindowFromParent && unit.windowBadge && (
                      <div className="truncate text-[9.5px] text-indigo-600 dark:text-indigo-300">
                        {unit.windowBadge}
                      </div>
                    )}
                  </div>
                  {item.hasChildren && <ChevronRight size={11} className="flex-shrink-0 opacity-60" />}
                </button>
              );
            })}
          </div>
        </div>
      ))}

      {selectedUnit && (
        <div
          className="flex w-[190px] flex-shrink-0 flex-col gap-1.5 overflow-y-auto p-2 text-[11px]"
          data-testid="popout-columns-inspector"
        >
          <div className="flex items-start justify-between gap-1">
            <TwinUnitBadges unit={selectedUnit} />
            <NodeStatusChip status={selectedUnit.status} />
          </div>
          <div className="text-[10px] text-gray-500 dark:text-gray-400" title={selectedUnit.breadcrumbText}>
            {selectedUnit.breadcrumbText}
          </div>
          <div className="space-y-0.5 text-[10.5px] text-gray-600 dark:text-gray-300">
            <div>Reads: <span className="font-medium tabular-nums">{selectedUnit.totalReads.toLocaleString()}</span></div>
            {selectedUnit.windowLabel && (
              <div className="truncate" title={selectedUnit.windowLabel}>
                Window: <button
                  type="button"
                  onClick={() => callbacks.onJumpWindow(selectedUnit)}
                  className="text-brand-600 underline hover:text-brand-700 dark:text-brand-400"
                >
                  {selectedUnit.windowBadge || selectedUnit.windowLabel}
                </button>
              </div>
            )}
            {selectedUnit.nodes[0]?.mode && (
              <div>Mode: <span className="capitalize">{selectedUnit.nodes[0].mode}</span> ({selectedUnit.nodes[0].membership ?? 'current'})</div>
            )}
            {selectedUnit.cacheBytes > 0 && (
              <div>Cache: {formatBytes(selectedUnit.cacheBytes)}</div>
            )}
          </div>
          {selectedUnit.isTwinPair && (
            <div className="rounded bg-gray-50 p-1 text-[10px] dark:bg-white/5">
              <div className="font-semibold text-gray-500 dark:text-gray-400">Linked twins</div>
              {selectedUnit.nodes.map(n => (
                <div key={n.id} className="flex justify-between gap-1 truncate">
                  <span className="truncate">{nodeDisplayName(n)}</span>
                  <span className="tabular-nums">{n.count.toLocaleString()}</span>
                </div>
              ))}
            </div>
          )}
          {selectedUnit.note && (
            <div className="rounded bg-amber-50/70 p-1 text-[10px] italic text-gray-700 dark:bg-amber-500/10 dark:text-gray-200">
              {selectedUnit.note}
            </div>
          )}
          <div className="mt-auto flex flex-wrap gap-1 pt-1 border-t border-gray-200/70 dark:border-white/10">
            <button
              type="button"
              onClick={() => callbacks.onActivate(selectedUnit.primaryNodeId, false)}
              className="rounded bg-brand-600 px-1.5 py-0.5 text-[10px] font-medium text-white hover:bg-brand-700"
            >
              View
            </button>
            <button
              type="button"
              onClick={() => callbacks.onActivate(selectedUnit.primaryNodeId, true)}
              className="rounded border border-gray-300 px-1.5 py-0.5 text-[10px] hover:bg-gray-100 dark:border-gray-600 dark:hover:bg-white/10"
            >
              + Alongside
            </button>
            <button
              type="button"
              onClick={() => callbacks.onStartRename(selectedUnit)}
              className="rounded border border-gray-300 px-1.5 py-0.5 text-[10px] hover:bg-gray-100 dark:border-gray-600 dark:hover:bg-white/10"
            >
              Rename
            </button>
            <button
              type="button"
              onClick={() => callbacks.onStartNote(selectedUnit)}
              className="rounded border border-gray-300 px-1.5 py-0.5 text-[10px] hover:bg-gray-100 dark:border-gray-600 dark:hover:bg-white/10"
            >
              Note
            </button>
            <button
              type="button"
              onClick={() => callbacks.onSaveBranch(selectedUnit.primaryNodeId)}
              className="rounded border border-gray-300 px-1.5 py-0.5 text-[10px] hover:bg-gray-100 dark:border-gray-600 dark:hover:bg-white/10"
            >
              Save branch
            </button>
            {selectedUnit.kind === 'popout' && (
              <>
                <button
                  type="button"
                  onClick={() => callbacks.onRequestTrim(selectedUnit.nodeIds, 'this')}
                  className="rounded border border-red-300 px-1.5 py-0.5 text-[10px] text-red-600 hover:bg-red-50 dark:border-red-500/40 dark:text-red-400"
                >
                  Trim this
                </button>
                <button
                  type="button"
                  onClick={() => callbacks.onRequestTrim(selectedUnit.nodeIds, 'branch')}
                  className="rounded border border-red-300 px-1.5 py-0.5 text-[10px] text-red-600 hover:bg-red-50 dark:border-red-500/40 dark:text-red-400"
                >
                  Trim branch
                </button>
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
