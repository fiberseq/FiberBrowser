import { useEffect, useMemo, type ReactNode } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { activateTreeNode, refreshPopoutTree } from './popoutTreeActions';
import { buildBreadcrumbsForDataset } from './popoutTreeModel';
import { usePopoutTreeStore } from './popoutTreeStore';

interface Props {
  datasetId: string;
  panelId: string;
  isDatasetSelected: boolean;
  showLayoutChrome: boolean;
  titleMin: number;
  readStatusText?: string | null;
  labelTitle: string;
  onToggleTarget: () => void;
  fallback?: ReactNode;
}

/**
 * Clickable lineage breadcrumbs on pop-out dataset headers ("Sample › Cluster 3 › Cluster 1").
 * Clicking any ancestor step brings that ancestor (+ linked twin) into view and minimizes others;
 * Shift-clicking adds it alongside. Clicking the current (last) step keeps standard panel target toggling.
 */
export function PopoutHeaderBreadcrumbs({
  datasetId,
  isDatasetSelected,
  showLayoutChrome,
  titleMin,
  readStatusText,
  labelTitle,
  onToggleTarget,
  fallback = null,
}: Props) {
  const { datasets, panels } = useBrowserStore(useShallow(s => ({ datasets: s.datasets, panels: s.panels })));
  const { nodes, windowNames, hydrated } = usePopoutTreeStore(useShallow(s => ({
    nodes: s.nodes,
    windowNames: s.windowNames,
    hydrated: s.hydrated,
  })));

  useEffect(() => {
    if (!hydrated) void refreshPopoutTree({ quiet: true });
  }, [hydrated]);

  const steps = useMemo(
    () => buildBreadcrumbsForDataset(datasetId, nodes, datasets, panels, windowNames),
    [datasetId, nodes, datasets, panels, windowNames],
  );

  if (steps.length < 2) return <>{fallback}</>;

  const fullTrail = steps.map(s => s.label).join(' › ');

  if (!showLayoutChrome) {
    return (
      <span
        className="flex-1 truncate font-semibold text-[13px] tracking-[-0.005em]"
        style={{ minWidth: titleMin }}
        title={readStatusText ? `${fullTrail} · ${readStatusText}` : fullTrail}
        data-testid="panel-header-name"
      >
        {fullTrail}
      </span>
    );
  }

  return (
    <nav
      aria-label="Pop-out lineage"
      data-testid="panel-header-breadcrumbs"
      className="flex min-w-0 flex-1 items-center gap-0.5 overflow-hidden whitespace-nowrap text-[12.5px] tracking-[-0.005em]"
      style={{ minWidth: titleMin }}
    >
      {steps.map((step, idx) => {
        const isLast = idx === steps.length - 1;
        return (
          <span key={`${step.nodeId}-${idx}`} className="inline-flex min-w-0 items-center gap-0.5">
            {idx > 0 && (
              <span className="flex-shrink-0 select-none opacity-60" aria-hidden="true">›</span>
            )}
            {isLast ? (
              <button
                type="button"
                className="fb-header-name min-w-0 truncate rounded-sm font-semibold focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1"
                aria-pressed={isDatasetSelected}
                data-testid="panel-header-name"
                data-breadcrumb-index={idx}
                data-breadcrumb-node-id={step.nodeId}
                onMouseDown={e => e.stopPropagation()}
                onClick={e => { e.stopPropagation(); onToggleTarget(); }}
                title={`${readStatusText ? `${fullTrail} · ${readStatusText}` : fullTrail}\n${labelTitle}\n${
                  isDatasetSelected
                    ? 'Targeted: Cluster, Sort and Filter apply to the targeted panels. Click to untarget.'
                    : 'Click to target this panel for Cluster, Sort and Filter.'
                }`}
              >
                {step.label}
              </button>
            ) : (
              <button
                type="button"
                className={`min-w-0 max-w-[9rem] truncate rounded-sm px-0.5 font-medium opacity-85 hover:underline hover:opacity-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 ${
                  step.status === 'closed' ? 'italic opacity-70' : ''
                }`}
                data-testid={`panel-breadcrumb-${idx}`}
                data-breadcrumb-index={idx}
                data-breadcrumb-node-id={step.nodeId}
                onMouseDown={e => e.stopPropagation()}
                onClick={e => {
                  e.stopPropagation();
                  void activateTreeNode(step.nodeId, { addAlongside: e.shiftKey });
                }}
                title={`Switch to ${step.label}${step.status === 'closed' ? ' (closed — will reopen)' : ''}\nShift-click to add alongside`}
              >
                {step.label}
              </button>
            )}
          </span>
        );
      })}
    </nav>
  );
}
