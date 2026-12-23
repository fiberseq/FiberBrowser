import { Search } from '../../components/ui/Icons';
import { NodeActionMenu, NodeStatusChip, TwinUnitBadges, type NodeUiCallbacks } from './NodeActionMenu';
import { formatBytes } from './popoutTreeModel';
import type { PopoutListSortBy, PopoutListStatusFilter, TwinUnit } from './types';

interface Props {
  units: readonly TwinUnit[];
  searchQuery: string;
  onSearchChange: (q: string) => void;
  statusFilter: PopoutListStatusFilter;
  onStatusFilterChange: (f: PopoutListStatusFilter) => void;
  sortBy: PopoutListSortBy;
  onSortByChange: (s: PopoutListSortBy) => void;
  callbacks: NodeUiCallbacks;
}

const STATUS_TABS: Array<{ id: PopoutListStatusFilter; label: string }> = [
  { id: 'all', label: 'All' },
  { id: 'active', label: 'Active' },
  { id: 'minimized', label: 'Minimized' },
  { id: 'closed', label: 'Closed' },
];

export function ListSearchView({
  units,
  searchQuery,
  onSearchChange,
  statusFilter,
  onStatusFilterChange,
  sortBy,
  onSortByChange,
  callbacks,
}: Props) {
  return (
    <div className="space-y-1.5" data-testid="popout-tree-canvas-list">
      <div className="flex flex-nowrap items-center gap-1">
        <div className="relative flex-1">
          <Search size={11} className="pointer-events-none absolute left-2 top-1/2 -translate-y-1/2 text-gray-400" />
          <input
            type="text"
            value={searchQuery}
            onChange={e => onSearchChange(e.target.value)}
            placeholder="Search pop-outs, notes, genes…"
            data-testid="popout-tree-search"
            className="w-full rounded border border-gray-200 bg-white py-0.5 pl-6 pr-2 text-[11px] dark:border-white/10 dark:bg-dark-bg dark:text-gray-200"
          />
        </div>
        <select
          value={sortBy}
          onChange={e => onSortByChange(e.target.value as PopoutListSortBy)}
          aria-label="Sort pop-out list"
          data-testid="popout-list-sort"
          className="rounded border border-gray-200 bg-white px-1 py-0.5 text-[10.5px] text-gray-700 dark:border-white/10 dark:bg-dark-bg dark:text-gray-200"
        >
          <option value="recent">Recent</option>
          <option value="name">Name</option>
          <option value="reads">Reads</option>
          <option value="depth">Depth</option>
        </select>
      </div>

      <div className="flex flex-wrap items-center gap-1">
        {STATUS_TABS.map(tab => (
          <button
            key={tab.id}
            type="button"
            onClick={() => onStatusFilterChange(tab.id)}
            data-testid={`popout-list-filter-${tab.id}`}
            className={`rounded px-1.5 py-0.5 text-[10px] font-medium transition-colors ${
              statusFilter === tab.id
                ? 'bg-brand-600 text-white'
                : 'bg-gray-100 text-gray-600 hover:bg-gray-200 dark:bg-white/10 dark:text-gray-300'
            }`}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {units.length === 0 ? (
        <div className="rounded border border-dashed border-gray-200 p-3 text-center text-[11px] text-gray-400 dark:border-white/10">
          No matching pop-outs.
        </div>
      ) : (
        <div className="space-y-1">
          {units.map(unit => {
            const isSelected = unit.nodeIds.every(id => callbacks.selectedNodeIds.has(id));
            const isClosed = unit.status === 'closed';
            const isActive = unit.status === 'active';
            return (
              <div
                key={unit.unitId}
                role="button"
                tabIndex={0}
                onClick={e => callbacks.onActivate(unit.primaryNodeId, e.shiftKey)}
                onKeyDown={e => {
                  if (e.target !== e.currentTarget) return;
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    callbacks.onActivate(unit.primaryNodeId, e.shiftKey);
                  }
                }}
                data-testid={`popout-list-row-${unit.primaryNodeId}`}
                data-status={unit.status}
                className={`cursor-pointer rounded-md border px-2 py-1.5 text-[11px] transition-colors hover:border-brand-400 ${
                  isActive
                    ? 'border-brand-500/70 bg-brand-50/40 dark:border-brand-400/60 dark:bg-brand-500/10'
                    : isClosed
                      ? 'border-dashed border-gray-300 bg-gray-50/70 opacity-65 dark:border-gray-600 dark:bg-white/[0.02]'
                      : 'border-gray-200 bg-white dark:border-white/10 dark:bg-white/[0.04]'
                }`}
              >
                <div className="flex flex-nowrap items-center gap-1.5">
                  <input
                    type="checkbox"
                    checked={isSelected}
                    onChange={() => callbacks.onToggleSelect(unit.nodeIds)}
                    onClick={e => e.stopPropagation()}
                    aria-label={`Select ${unit.displayTitle}`}
                    className="h-3 w-3 flex-shrink-0 accent-brand-600"
                  />
                  <div className="min-w-0 flex-1">
                    <TwinUnitBadges unit={unit} />
                  </div>
                  <NodeStatusChip status={unit.status} />
                  <NodeActionMenu unit={unit} callbacks={callbacks} />
                </div>
                <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[10px] text-gray-500 dark:text-gray-400">
                  <span className="truncate" title={unit.breadcrumbText}>{unit.breadcrumbText}</span>
                  <span className="tabular-nums">{unit.totalReads.toLocaleString()} reads</span>
                  {unit.cacheBytes > 0 && <span className="tabular-nums">{formatBytes(unit.cacheBytes)}</span>}
                  {unit.windowBadge && (
                    <button
                      type="button"
                      onClick={e => { e.stopPropagation(); callbacks.onJumpWindow(unit); }}
                      className="rounded bg-indigo-500/15 px-1 text-indigo-700 hover:bg-indigo-500/25 dark:text-indigo-300"
                    >
                      {unit.windowBadge}
                    </button>
                  )}
                  {unit.missingReads > 0 && (
                    <span className="rounded bg-amber-500/15 px-1 font-medium text-amber-800 dark:text-amber-200">
                      {unit.missingReads.toLocaleString()} missing
                    </span>
                  )}
                </div>
                {unit.note && (
                  <div className="mt-0.5 truncate text-[10px] italic text-gray-500 dark:text-gray-400">
                    {unit.note}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
