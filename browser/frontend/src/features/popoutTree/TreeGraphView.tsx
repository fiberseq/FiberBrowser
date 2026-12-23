import { useState } from 'react';
import { ChevronDown, Pencil } from '../../components/ui/Icons';
import { NodeActionMenu, NodeStatusChip, TwinUnitBadges, type NodeUiCallbacks } from './NodeActionMenu';
import { formatBytes } from './popoutTreeModel';
import type { TreeGroup, TwinUnit } from './types';

interface Props {
  groups: readonly TreeGroup[];
  callbacks: NodeUiCallbacks;
  onStartRenameWindow: (windowKey: string, currentLabel: string) => void;
}

function GraphUnitBranch({
  unit,
  depth,
  isLast,
  callbacks,
}: {
  unit: TwinUnit;
  depth: number;
  isLast: boolean;
  callbacks: NodeUiCallbacks;
}) {
  const isSelected = unit.nodeIds.every(id => callbacks.selectedNodeIds.has(id));
  const isClosed = unit.status === 'closed';
  const isActive = unit.status === 'active';

  const cardBorder = isActive
    ? 'border-brand-500/70 bg-brand-50/40 dark:border-brand-400/60 dark:bg-brand-500/10'
    : isClosed
      ? 'border-dashed border-gray-300 bg-gray-50/70 opacity-65 dark:border-gray-600 dark:bg-white/[0.02]'
      : 'border-gray-200 bg-white dark:border-white/10 dark:bg-white/[0.04]';

  return (
    <div className="relative" data-testid={`popout-tree-branch-${unit.primaryNodeId}`}>
      <div className="relative flex flex-nowrap items-stretch">
        {depth > 0 && (
          <svg
            width={16}
            height={36}
            viewBox="0 0 16 36"
            className="flex-shrink-0 overflow-visible text-gray-300 dark:text-gray-600"
            data-testid="popout-tree-edges"
            aria-hidden="true"
          >
            <path
              d={isLast ? 'M 6 0 L 6 16 L 15 16' : 'M 6 0 L 6 36 M 6 16 L 15 16'}
              fill="none"
              stroke="currentColor"
              strokeWidth={1.5}
              strokeLinecap="round"
            />
          </svg>
        )}
        <div
          role="button"
          tabIndex={0}
          draggable={unit.kind === 'popout'}
          onDragStart={e => {
            if (unit.kind !== 'popout') return;
            e.dataTransfer.setData('application/x-fiberbrowser-popout-nodes', JSON.stringify(unit.nodeIds));
            e.dataTransfer.setData('text/plain', JSON.stringify(unit.nodeIds));
            e.dataTransfer.effectAllowed = 'move';
          }}
          onClick={e => callbacks.onActivate(unit.primaryNodeId, e.shiftKey)}
          onKeyDown={e => {
            if (e.target !== e.currentTarget) return;
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              callbacks.onActivate(unit.primaryNodeId, e.shiftKey);
            }
          }}
          data-testid={`popout-tree-node-${unit.primaryNodeId}`}
          data-node-id={unit.primaryNodeId}
          data-unit-id={unit.unitId}
          data-status={unit.status}
          data-cross-listed={unit.isCrossListed ? 'true' : undefined}
          title={`${unit.breadcrumbText} · ${unit.totalReads.toLocaleString()} reads\nClick to bring into view (minimizes others); Shift-click to add alongside`}
          className={`mb-1 min-w-0 flex-1 cursor-pointer rounded-md border px-2 py-1.5 text-[11.5px] transition-colors hover:border-brand-400 focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-500 ${cardBorder}`}
        >
          <div className="flex flex-nowrap items-center gap-1.5">
            {unit.kind === 'popout' && (
              <input
                type="checkbox"
                checked={isSelected}
                onChange={() => callbacks.onToggleSelect(unit.nodeIds)}
                onClick={e => e.stopPropagation()}
                aria-label={`Select ${unit.displayTitle} for trim`}
                data-testid={`popout-select-${unit.primaryNodeId}`}
                className="h-3 w-3 flex-shrink-0 rounded border-gray-300 accent-brand-600"
              />
            )}
            <div className="min-w-0 flex-1">
              <TwinUnitBadges unit={unit} />
            </div>
            <NodeStatusChip status={unit.status} />
            <NodeActionMenu unit={unit} callbacks={callbacks} />
          </div>

          <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[10.5px] text-gray-500 dark:text-gray-400">
            {unit.kind === 'popout' && (
              <span className="tabular-nums">{unit.totalReads.toLocaleString()} reads</span>
            )}
            {unit.cacheBytes > 0 && (
              <span className="tabular-nums opacity-80">{formatBytes(unit.cacheBytes)}</span>
            )}
            {unit.differentWindowFromParent && unit.windowBadge && !unit.isCrossListed && (
              <button
                type="button"
                onClick={e => { e.stopPropagation(); callbacks.onJumpWindow(unit); }}
                data-testid={`popout-window-badge-${unit.primaryNodeId}`}
                className="rounded bg-indigo-500/15 px-1 py-0 text-[10px] font-medium text-indigo-700 hover:bg-indigo-500/25 dark:text-indigo-300"
                title={`Fitted at another window: ${unit.windowLabel ?? unit.windowBadge}. Click to navigate there.`}
              >
                {unit.windowBadge}
              </button>
            )}
            {unit.isCrossListed && unit.crossListOrigin && (
              <span
                className="rounded bg-purple-500/10 px-1 py-0 text-[10px] text-purple-700 dark:text-purple-300"
                data-testid={`popout-crosslist-badge-${unit.primaryNodeId}`}
              >
                ↪ from {unit.crossListOrigin}
              </span>
            )}
            {unit.missingReads > 0 && (
              <span
                className="rounded bg-amber-500/15 px-1 py-0 text-[10px] font-medium text-amber-800 dark:text-amber-200"
                title={unit.missingWarning ?? `${unit.missingReads} saved read IDs missing`}
                data-testid={`popout-missing-badge-${unit.primaryNodeId}`}
              >
                {unit.missingReads.toLocaleString()} missing
              </span>
            )}
          </div>

          {unit.note && (
            <div
              className="mt-0.5 truncate text-[10.5px] italic text-gray-500 dark:text-gray-400"
              data-testid={`popout-node-note-${unit.primaryNodeId}`}
              title={unit.note}
            >
              {unit.note}
            </div>
          )}
        </div>
      </div>

      {unit.children.length > 0 && (
        <div className="ml-3 border-l border-gray-200/80 pl-1.5 dark:border-white/10">
          {unit.children.map((child, i) => (
            <GraphUnitBranch
              key={`${unit.unitId}>${child.unitId}`}
              unit={child}
              depth={depth + 1}
              isLast={i === unit.children.length - 1}
              callbacks={callbacks}
            />
          ))}
        </div>
      )}
    </div>
  );
}

function GroupBlock({
  group,
  callbacks,
  onStartRenameWindow,
}: {
  group: TreeGroup;
  callbacks: NodeUiCallbacks;
  onStartRenameWindow: (windowKey: string, currentLabel: string) => void;
}) {
  const [collapsed, setCollapsed] = useState(false);
  const count = group.roots.length + group.crossListed.length;

  return (
    <div
      className="rounded-md border border-gray-200/80 bg-gray-50/40 dark:border-white/10 dark:bg-white/[0.02]"
      data-testid={`popout-group-${group.id}`}
      data-group-kind={group.kind}
    >
      {group.kind !== 'all' && (
        <div className="flex flex-nowrap items-center gap-1 px-2 py-1 text-[11px] font-semibold text-gray-700 dark:text-gray-200">
          <button
            type="button"
            onClick={() => setCollapsed(v => !v)}
            className="flex flex-nowrap min-w-0 flex-1 items-center gap-1 text-left"
          >
            <ChevronDown
              size={10}
              className={`flex-shrink-0 text-gray-400 transition-transform ${collapsed ? '-rotate-90' : ''}`}
            />
            <span className="truncate" title={group.label} data-testid={`popout-group-label-${group.id}`}>
              {group.label}
            </span>
            <span className="flex-shrink-0 text-[10px] font-normal text-gray-400">({count})</span>
          </button>
          {group.kind === 'window' && group.windowKey && (
            <button
              type="button"
              onClick={() => onStartRenameWindow(group.windowKey!, group.label)}
              className="rounded p-0.5 text-gray-400 hover:bg-gray-200/70 hover:text-gray-700 dark:hover:bg-white/10 dark:hover:text-gray-200"
              title="Rename window group"
              aria-label={`Rename window ${group.label}`}
              data-testid={`popout-rename-window-${group.windowKey}`}
            >
              <Pencil size={10} />
            </button>
          )}
        </div>
      )}

      {!collapsed && (
        <div className="space-y-1 px-1.5 pb-1.5 pt-0.5">
          {group.roots.map((u, i) => (
            <GraphUnitBranch
              key={u.unitId}
              unit={u}
              depth={0}
              isLast={i === group.roots.length - 1 && group.crossListed.length === 0}
              callbacks={callbacks}
            />
          ))}
          {group.crossListed.length > 0 && (
            <div className="pt-0.5" data-testid={`popout-group-crosslisted-${group.id}`}>
              {group.roots.length > 0 && (
                <div className="mb-1 text-[10px] font-medium text-purple-600/80 dark:text-purple-300/80">
                  Cross-listed from nested branches
                </div>
              )}
              {group.crossListed.map((u, i) => (
                <GraphUnitBranch
                  key={`xl:${group.id}:${u.unitId}`}
                  unit={u}
                  depth={0}
                  isLast={i === group.crossListed.length - 1}
                  callbacks={callbacks}
                />
              ))}
            </div>
          )}
          {group.subgroups?.map(sg => (
            <div key={sg.id} className="ml-2 mt-1">
              <GroupBlock group={sg} callbacks={callbacks} onStartRenameWindow={onStartRenameWindow} />
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export function TreeGraphView({ groups, callbacks, onStartRenameWindow }: Props) {
  return (
    <div className="space-y-2" data-testid="popout-tree-canvas-tree">
      {groups.map(group => (
        <GroupBlock
          key={group.id}
          group={group}
          callbacks={callbacks}
          onStartRenameWindow={onStartRenameWindow}
        />
      ))}
    </div>
  );
}
