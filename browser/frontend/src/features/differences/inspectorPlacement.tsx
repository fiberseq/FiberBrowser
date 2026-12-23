/**
 * Where an inspector body is drawn (3.2.1 Variants, V4). The Difference inspector (NativeInspector,
 * AssemblyInspection) and the graph inspector are one component each; only their host changes:
 * - 'docked': inside Variants › Inspect (Evidence, Graph), in the page flow, with no Escape handler of its own;
 * - 'floating': the 3.2.0 window over the reads (`?variants_classic=1`, and component mounts outside the app root).
 */
import { createContext, useContext, type CSSProperties, type ReactNode } from 'react';
import { createPortal } from 'react-dom';

export type InspectorPlacement = 'floating' | 'docked';

export const InspectorPlacementContext = createContext<InspectorPlacement>('floating');

export function useInspectorPlacement(): InspectorPlacement {
  return useContext(InspectorPlacementContext);
}

/** The body's frame: a floating dialog portalled to the page (3.2.0), or a docked region in the panel. */
export function InspectorFrame({ docked, testId, label, floatingClassName, floatingStyle, dockedClassName, attrs, children }: {
  docked: boolean; testId: string; label: string; floatingClassName: string; floatingStyle: CSSProperties;
  dockedClassName?: string; attrs?: Record<string, string | undefined>; children: ReactNode;
}) {
  if (docked) {
    return (
      <section role="region" aria-label={label} data-testid={testId} data-docked="true" {...attrs}
        className={dockedClassName ?? 'rounded border border-slate-200 bg-white p-2 text-xs text-slate-800 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100'}>
        {children}
      </section>
    );
  }
  return createPortal(
    <div role="dialog" aria-label={label} data-testid={testId} {...attrs} className={floatingClassName} style={floatingStyle}>{children}</div>,
    document.body,
  );
}
