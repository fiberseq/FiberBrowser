/**
 * Lightweight structured comparison table between two checkpoints (Checkpoints Phase 2).
 */
import { useState } from 'react';
import {
  checkpointThumbnailUrl,
  type CheckpointComparison,
  type CheckpointRecord,
} from '../../api/checkpoints';
import { formatCheckpointTime } from './summary';

interface CheckpointCompareProps {
  checkpoints: CheckpointRecord[];
  projectId?: string | null;
  leftId: string | null;
  rightId: string | null;
  comparison: CheckpointComparison | null;
  comparisonProjectId?: string | null;
  comparing: boolean;
  onChangePair: (leftId: string | null, rightId: string | null) => void;
  onClose: () => void;
}

export function CheckpointCompare({
  checkpoints,
  projectId,
  leftId,
  rightId,
  comparison,
  comparisonProjectId,
  comparing,
  onChangePair,
  onClose,
}: CheckpointCompareProps) {
  const [diffOnly, setDiffOnly] = useState(false);

  // Never render a stale comparison result whose IDs or project do not match the active selection.
  const projectMatches = !comparisonProjectId || !projectId || comparisonProjectId === projectId;
  const matchingComparison =
    comparison && projectMatches && comparison.left.id === leftId && comparison.right.id === rightId
      ? comparison
      : null;
  const visibleRows = (matchingComparison?.rows ?? []).filter(r => !diffOnly || r.changed);

  return (
    <div
      className="flex flex-col gap-2.5 border-b border-line bg-slate-50/70 px-3 py-3 dark:border-white/10 dark:bg-white/[0.03]"
      data-testid="checkpoint-compare-panel"
    >
      <div className="flex items-center justify-between gap-2">
        <span className="text-[12px] font-semibold text-slate-800 dark:text-slate-100">
          Compare checkpoints
        </span>
        <div className="flex items-center gap-2">
          <label className="flex items-center gap-1 text-[11px] text-slate-600 dark:text-slate-300">
            <input
              type="checkbox"
              checked={diffOnly}
              onChange={e => setDiffOnly(e.target.checked)}
              data-testid="checkpoint-compare-diff-only"
            />
            <span>Differences only</span>
          </label>
          <button
            type="button"
            onClick={onClose}
            className="rounded px-1.5 py-0.5 text-[11px] text-slate-500 hover:bg-slate-200/70 dark:text-slate-400 dark:hover:bg-white/10"
            data-testid="checkpoint-compare-close"
          >
            Done
          </button>
        </div>
      </div>

      <div className="grid grid-cols-2 gap-2">
        <label className="flex flex-col gap-0.5 text-[11px] text-slate-500 dark:text-slate-400">
          <span>Baseline (Left)</span>
          <select
            value={leftId ?? ''}
            onChange={e => onChangePair(e.target.value || null, rightId)}
            className="rounded border border-line bg-white px-1.5 py-1 text-[12px] text-slate-800 dark:border-white/15 dark:bg-dark-bg dark:text-slate-100"
            data-testid="checkpoint-compare-left"
          >
            {checkpoints.map(cp => (
              <option key={cp.id} value={cp.id}>
                {cp.name}{cp.kind === 'automatic' ? ' (auto)' : ''}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-0.5 text-[11px] text-slate-500 dark:text-slate-400">
          <span>Target (Right)</span>
          <select
            value={rightId ?? ''}
            onChange={e => onChangePair(leftId, e.target.value || null)}
            className="rounded border border-line bg-white px-1.5 py-1 text-[12px] text-slate-800 dark:border-white/15 dark:bg-dark-bg dark:text-slate-100"
            data-testid="checkpoint-compare-right"
          >
            {checkpoints.map(cp => (
              <option key={cp.id} value={cp.id}>
                {cp.name}{cp.kind === 'automatic' ? ' (auto)' : ''}
              </option>
            ))}
          </select>
        </label>
      </div>

      {comparing && (
        <div className="py-3 text-center text-[12px] text-slate-500 dark:text-slate-400">
          Comparing…
        </div>
      )}

      {!comparing && matchingComparison && (
        <>
          <div className="flex items-center justify-between text-[11px] text-slate-600 dark:text-slate-300">
            <span>
              {matchingComparison.identical
                ? 'No differences between these checkpoints.'
                : `${matchingComparison.changed_count} propert${matchingComparison.changed_count === 1 ? 'y differs' : 'ies differ'}.`}
            </span>
          </div>

          {(matchingComparison.left.thumbnail_ref || matchingComparison.right.thumbnail_ref) && (
            <div className="grid grid-cols-2 gap-2">
              {[matchingComparison.left, matchingComparison.right].map((side, idx) => (
                <div
                  key={`${side.id}-${idx}`}
                  className="overflow-hidden rounded border border-line bg-white dark:border-white/10 dark:bg-dark-bg"
                >
                  {side.thumbnail_ref ? (
                    <img
                      src={checkpointThumbnailUrl(side.id, side.thumbnail_ref, projectId)}
                      alt={side.name}
                      className="h-16 w-full object-cover"
                    />
                  ) : (
                    <div className="flex h-16 items-center justify-center text-[10px] text-slate-400">
                      No preview
                    </div>
                  )}
                  <div className="truncate px-1.5 py-0.5 text-[10px] text-slate-500 dark:text-slate-400">
                    {formatCheckpointTime(side.created_at)}
                  </div>
                </div>
              ))}
            </div>
          )}

          <div className="max-h-64 overflow-y-auto rounded border border-line bg-white dark:border-white/10 dark:bg-dark-bg">
            <table className="w-full border-collapse text-[11px]" data-testid="checkpoint-compare-table">
              <thead>
                <tr className="border-b border-line bg-slate-50 text-left text-slate-500 dark:border-white/10 dark:bg-white/5 dark:text-slate-400">
                  <th className="px-2 py-1 font-medium">Property</th>
                  <th className="px-2 py-1 font-medium truncate max-w-[120px]">{matchingComparison.left.name}</th>
                  <th className="px-2 py-1 font-medium truncate max-w-[120px]">{matchingComparison.right.name}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-white/5">
                {visibleRows.length === 0 ? (
                  <tr>
                    <td colSpan={3} className="px-2 py-3 text-center text-slate-400">
                      No differences to display.
                    </td>
                  </tr>
                ) : (
                  visibleRows.map(row => (
                    <tr
                      key={row.key}
                      data-changed={row.changed ? 'true' : 'false'}
                      className={row.changed ? 'bg-amber-50/70 dark:bg-amber-900/20' : ''}
                    >
                      <td className="px-2 py-1 font-medium text-slate-700 dark:text-slate-200 whitespace-nowrap">
                        {row.label}
                      </td>
                      <td className="px-2 py-1 text-slate-600 dark:text-slate-300 break-words">
                        {row.left}
                      </td>
                      <td
                        className={`px-2 py-1 break-words ${
                          row.changed
                            ? 'font-medium text-amber-900 dark:text-amber-200'
                            : 'text-slate-600 dark:text-slate-300'
                        }`}
                      >
                        {row.right}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </>
      )}
    </div>
  );
}
