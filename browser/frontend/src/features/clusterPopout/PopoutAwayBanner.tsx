/**
 * Banner shown on a cluster pop-out panel when viewing outside its fitted region (3.2).
 *
 * Owner rule: outside the fitted region, show only the frozen molecules with an
 * "Outside the fitted region · Go back" note — never parent reads.
 */
import { useBrowserStore } from '../../stores/browserStore';
import type { Dataset, PanelConfig } from '../../types';
import { popoutOutsideFittedRegion } from './membership';

export function PopoutAwayBanner({
  dataset,
  panel,
  readCount,
}: {
  dataset: Dataset;
  panel?: PanelConfig;
  readCount: number;
}) {
  const pool = dataset.read_pool;
  if (!pool) return null;
  const origin = pool.origin;
  // If the saved creation origin itself does not overlap fitted_region, navigate to fitted_region so
  // clicking "Go back" always returns inside the fitted region (L3).
  const backTarget = pool.fitted_region && popoutOutsideFittedRegion(pool, origin)
    ? pool.fitted_region
    : origin;

  const goBack = () => {
    const store = useBrowserStore.getState();
    if (panel?.viewportOverride) {
      store.navigatePanel(panel.id, backTarget.chrom, backTarget.start, backTarget.end);
    } else {
      store.setViewport(backTarget.chrom, backTarget.start, backTarget.end);
    }
  };

  return (
    <div
      className="pointer-events-none absolute inset-x-0 top-0 z-30 flex justify-center p-2"
      data-render-hide="true"
      data-testid="popout-away-banner"
    >
      <div
        role="status"
        className="pointer-events-auto flex flex-wrap items-center gap-2 rounded-fb border border-amber-300 bg-amber-50/95 px-3 py-1.5 text-[12px] text-ink shadow-md backdrop-blur-sm dark:border-amber-700/70 dark:bg-amber-950/95 dark:text-gray-100"
      >
        <span className="font-medium" data-testid="popout-away-text">
          Outside the fitted region
        </span>
        <span className="text-[11.5px] text-ink-muted dark:text-gray-300">
          {readCount > 0
            ? `Showing ${readCount.toLocaleString()} frozen ${readCount === 1 ? 'molecule' : 'molecules'} reaching here (never parent reads)`
            : `No frozen molecules from ${origin.chrom}:${origin.start.toLocaleString()}–${origin.end.toLocaleString()} reach here`}
        </span>
        <span aria-hidden="true" className="opacity-50">·</span>
        <button
          type="button"
          className="fb-btn-primary h-6 px-2 text-[11.5px]"
          onClick={goBack}
          data-testid="popout-away-go-back"
        >
          Go back
        </button>
      </div>
    </div>
  );
}
