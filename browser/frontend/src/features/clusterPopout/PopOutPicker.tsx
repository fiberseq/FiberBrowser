/**
 * Compact picker modal for "Pop out clusters as datasets…" (3.2).
 *
 * Owner defaults:
 * - mode: 'follow' (keep starting reads and take in refilled reads on pan/zoom-out)
 * - membership: 'current' (include refilled reads; fit-only is optional)
 * - minimizeSource: true (source panel minimized into the minimized-panels bar; option to keep open)
 * - linked panels: pops out of EACH linked dataset separately (never pooled)
 */
import { useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { UNASSIGNED_CLUSTER_ID } from '../../components/tracks/read-track/constants';
import { X } from '../../components/ui/Icons';
import type { HiddenReads } from '../../utils/panelDisplayScope';
import { useAnalysisProgress } from '../../utils/progressiveAnalysis';
import { runUiCluster } from '../../utils/clusterRunner';
import {
  ensurePopoutRefillForKey,
  subscribePopoutRefillCache,
} from '../clusterRefill/useClusterRefill';
import {
  buildPopoutDatasetName,
  MAX_POPOUT_DATASETS,
  resolvePanelClusterMembership,
  resolvePopoutSourcePanels,
  type PanelClusterMembership,
  type PopOutCombine,
  type PopOutMembership,
  type PopOutMode,
} from './membership';
import { executeClusterPopout } from './popOutAction';
import { useClusterPopoutStore } from './popOutStore';

export function PopOutPicker() {
  const { open, invokedPanelId, initialClusterIds, closePicker } = useClusterPopoutStore();
  if (!open) return null;
  const modalKey = `${invokedPanelId ?? ''}:${(initialClusterIds ?? []).join(',')}`;
  return (
    <PopOutPickerModal
      key={modalKey}
      invokedPanelId={invokedPanelId}
      initialClusterIds={initialClusterIds}
      closePicker={closePicker}
    />
  );
}

function PopOutPickerModal({
  invokedPanelId,
  initialClusterIds,
  closePicker,
}: {
  invokedPanelId: string | null;
  initialClusterIds: number[] | null;
  closePicker: () => void;
}) {
  const state = useBrowserStore();
  const hidden = useReadActionsStore(s => s.excludedReadIds) as HiddenReads;
  const analysisProgress = useAnalysisProgress(s => s.progress);
  const [refillTick, setRefillTick] = useState(0);
  const [finishingFull, setFinishingFull] = useState(false);

  useEffect(() => subscribePopoutRefillCache(() => setRefillTick(t => t + 1)), []);

  const sources = useMemo<PanelClusterMembership[]>(() => {
    const panels = resolvePopoutSourcePanels(state, invokedPanelId);
    return panels
      .map(p => resolvePanelClusterMembership(state, hidden, p))
      .filter((x): x is PanelClusterMembership => x !== null);
  }, [state, hidden, invokedPanelId, analysisProgress, refillTick]);

  const allClusterIds = useMemo(() => {
    const seen = new Set<number>();
    const ordered: number[] = [];
    for (const src of sources) {
      for (const c of src.clusters) {
        if (!seen.has(c.clusterId)) {
          seen.add(c.clusterId);
          ordered.push(c.clusterId);
        }
      }
    }
    return ordered;
  }, [sources]);

  const initialSelection = (() => {
    if (initialClusterIds?.length) {
      return {
        picked: new Set(initialClusterIds),
        combine: (initialClusterIds.length > 1 ? 'separate' : 'union') as PopOutCombine,
      };
    }
    const selectedFromStore = new Set<number>();
    for (const src of sources) {
      const sel = state.selectedClusters[src.stateKey];
      if (sel) for (const cid of sel) selectedFromStore.add(cid);
    }
    if (selectedFromStore.size > 0) {
      return {
        picked: selectedFromStore,
        combine: (selectedFromStore.size > 1 ? 'separate' : 'union') as PopOutCombine,
      };
    }
    const firstAssigned = allClusterIds.find(c => c !== UNASSIGNED_CLUSTER_ID);
    return {
      picked: firstAssigned != null ? new Set([firstAssigned]) : new Set(allClusterIds.slice(0, 1)),
      combine: 'union' as PopOutCombine,
    };
  })();

  const [picked, setPicked] = useState<Set<number>>(() => initialSelection.picked);
  const [combine, setCombine] = useState<PopOutCombine>(() => initialSelection.combine);
  const [mode, setMode] = useState<PopOutMode>('follow');
  const [includeRefill, setIncludeRefill] = useState<boolean>(true);
  const [minimizeSource, setMinimizeSource] = useState<boolean>(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) {
        e.preventDefault();
        closePicker();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [busy, closePicker]);

  const membership: PopOutMembership = includeRefill ? 'current' : 'fit';
  const pickedList = useMemo(() => allClusterIds.filter(c => picked.has(c)), [allClusterIds, picked]);

  const previewNames = useMemo(() => {
    if (!pickedList.length) return [];
    const existing = new Set(state.datasets.map(d => d.label || d.id));
    const names: string[] = [];
    for (const src of sources) {
      if (src.unsupportedReason) continue;
      const present = pickedList.filter(cid =>
        src.clusters.some(c => c.clusterId === cid && (membership === 'fit' ? c.fitCount : c.totalCount) > 0),
      );
      if (!present.length) continue;
      const groups = combine === 'separate' ? present.map(c => [c]) : [present];
      const groupLabels = state.clusterGroupLabels?.[src.stateKey];
      for (const g of groups) {
        names.push(buildPopoutDatasetName(src.dataset, g, groupLabels, existing));
      }
    }
    return names;
  }, [pickedList, sources, combine, membership, state.datasets, state.clusterGroupLabels]);

  const unsupported = sources.find(s => s.unsupportedReason)?.unsupportedReason ?? null;
  const anyRefill = sources.some(s => s.hasRefill || s.clusters.some(c => c.refillCount > 0));
  const anySampledNoRefill = sources.some(s => s.isSampledWithoutRefill);
  const anyPreview = sources.some(s => s.isPreviewFit);
  const anyRefining = sources.some(s => s.isRefinementRunning) || finishingFull;
  const anyRefillLoading = sources.some(s => s.isRefillLoading);
  const previewDisplayedCount = sources.reduce((n, s) => n + s.previewDisplayedCount, 0);
  const tooMany = previewNames.length > MAX_POPOUT_DATASETS;
  const blockedByStoppedPreview = anyPreview && !anyRefining;
  const canCreate = !busy && !unsupported && !tooMany && !blockedByStoppedPreview && previewNames.length > 0;

  // Proactively compute full working-set refill while the picker is open on a sampled fit
  // so cluster counts update live to the full population before the user clicks Create.
  const proactiveRefillKeys = useMemo(() => {
    if (!includeRefill || anyPreview || anyRefining || unsupported) return '';
    return sources
      .filter(s => s.isSampledWithoutRefill && s.canRunRefill)
      .map(s => s.stateKey)
      .join('\u0000');
  }, [includeRefill, anyPreview, anyRefining, unsupported, sources]);

  useEffect(() => {
    if (!proactiveRefillKeys) return;
    let cancelled = false;
    const keys = proactiveRefillKeys.split('\u0000').filter(Boolean);
    void (async () => {
      for (const key of keys) {
        if (cancelled) break;
        await ensurePopoutRefillForKey(key);
      }
    })();
    return () => { cancelled = true; };
  }, [proactiveRefillKeys]);

  const handleFinishFullClustering = async () => {
    if (finishingFull || busy) return;
    setFinishingFull(true);
    setError(null);
    try {
      const ran = await runUiCluster({ skipPreview: true, fullPopulation: true });
      if (!ran) {
        setError('Unable to start full clustering from this view. Click Cluster in the toolbar first.');
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setFinishingFull(false);
    }
  };

  const toggleCluster = (cid: number) => {
    setPicked(prev => {
      const next = new Set(prev);
      if (next.has(cid)) next.delete(cid);
      else next.add(cid);
      return next;
    });
  };

  const handleConfirm = async () => {
    if (!canCreate) return;
    setBusy(true);
    setError(null);
    try {
      // Pass all eligible panels (including linked siblings that may gain matching reads during
      // pending refinement or refill) and the selected cluster IDs; executeClusterPopout resolves
      // final post-refill membership per panel.
      const validPanelIds = sources
        .filter(src => !src.unsupportedReason)
        .map(src => src.panel.id);
      await executeClusterPopout({
        invokedPanelId,
        sourcePanelIds: validPanelIds,
        clusterIds: pickedList,
        combine,
        mode,
        membership,
        minimizeSource,
        includeUnassigned: pickedList.includes(UNASSIGNED_CLUSTER_ID),
      });
      closePicker();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return createPortal(
    <div
      className="fixed inset-0 z-[1050] flex items-center justify-center bg-black/40 p-4"
      onMouseDown={e => { if (e.target === e.currentTarget && !busy) closePicker(); }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="cluster-popout-title"
        data-testid="cluster-popout-dialog"
        className="w-full max-w-md rounded-lg border border-gray-200 bg-white shadow-xl dark:border-white/10 dark:bg-dark-surface"
      >
        <div className="flex items-center justify-between border-b border-gray-200 px-4 py-2.5 dark:border-white/10">
          <h2 id="cluster-popout-title" className="text-sm font-semibold text-gray-900 dark:text-gray-100">
            Pop out clusters as dataset
          </h2>
          <button
            type="button"
            onClick={closePicker}
            disabled={busy}
            aria-label="Close"
            className="rounded p-1 text-gray-400 hover:bg-gray-100 hover:text-gray-700 dark:hover:bg-white/10 dark:hover:text-gray-200"
          >
            <X size={14} />
          </button>
        </div>

        <div className="max-h-[70vh] space-y-3 overflow-y-auto px-4 py-3 text-xs text-gray-700 dark:text-gray-200">
          {unsupported && (
            <div className="rounded border border-amber-300 bg-amber-50 px-2.5 py-2 text-amber-900 dark:border-amber-700/60 dark:bg-amber-950/40 dark:text-amber-200" data-testid="popout-unsupported-warning">
              {unsupported}
            </div>
          )}

          {anyRefining && (
            <div
              className="rounded border border-sky-300 bg-sky-50 px-2.5 py-2 text-sky-900 dark:border-sky-700/60 dark:bg-sky-950/40 dark:text-sky-200"
              data-testid="popout-refining-banner"
            >
              <div className="font-medium">Finishing full clustering over all reads…</div>
              <div className="mt-0.5 text-[11px] opacity-90">
                Pop-out will wait for full clustering and Fill from all reads to complete so every cluster includes all matching reads.
              </div>
            </div>
          )}

          {blockedByStoppedPreview && (
            <div
              className="space-y-2 rounded border border-amber-300 bg-amber-50 px-2.5 py-2 text-amber-950 dark:border-amber-700/60 dark:bg-amber-950/40 dark:text-amber-200"
              data-testid="popout-preview-warning"
            >
              <div>
                Popping out from the preview ({previewDisplayedCount.toLocaleString()} displayed reads) — finish clustering for all reads?
              </div>
              <button
                type="button"
                onClick={() => void handleFinishFullClustering()}
                disabled={finishingFull || busy}
                data-testid="popout-finish-clustering-button"
                className="fb-btn-primary h-7 px-3 text-xs disabled:opacity-50"
              >
                {finishingFull ? 'Clustering all reads…' : 'Finish clustering for all reads'}
              </button>
            </div>
          )}

          {!anyPreview && !anyRefining && includeRefill && anyRefillLoading && (
            <div
              className="rounded border border-sky-200 bg-sky-50 px-2.5 py-1.5 text-[11px] text-sky-900 dark:border-sky-800/50 dark:bg-sky-950/40 dark:text-sky-200"
              data-testid="popout-refill-loading"
            >
              Computing full cluster membership across all reads…
            </div>
          )}

          {sources.length > 1 && (
            <div className="rounded border border-sky-200 bg-sky-50 px-2.5 py-1.5 text-[11px] text-sky-900 dark:border-sky-800/50 dark:bg-sky-950/40 dark:text-sky-200" data-testid="popout-linked-note">
              Linked datasets ({sources.map(s => s.dataset.label).join(', ')}): each dataset gets its own separate pop-out dataset (never pooled).
            </div>
          )}

          {/* Cluster checklist with per-dataset & fit/refill breakdown */}
          <div className="space-y-1.5" data-testid="popout-cluster-list">
            <div className="font-medium text-gray-800 dark:text-gray-100">Clusters</div>
            {allClusterIds.length === 0 ? (
              <div className="text-gray-500">No clustered reads available in scope.</div>
            ) : (
              <div className="max-h-44 space-y-1 overflow-y-auto rounded border border-gray-200 p-2 dark:border-white/10">
                {allClusterIds.map(cid => {
                  const perSource = sources
                    .map(src => ({ src, info: src.clusters.find(c => c.clusterId === cid) }))
                    .filter((x): x is { src: PanelClusterMembership; info: NonNullable<PanelClusterMembership['clusters'][number]> } => Boolean(x.info));
                  const first = perSource[0]?.info;
                  if (!first) return null;
                  const totalReads = perSource.reduce((n, x) => n + (membership === 'fit' ? x.info.fitCount : x.info.totalCount), 0);
                  const totalFit = perSource.reduce((n, x) => n + x.info.fitCount, 0);
                  const totalRefill = perSource.reduce((n, x) => n + x.info.refillCount, 0);
                  const checked = picked.has(cid);
                  return (
                    <label
                      key={cid}
                      data-testid={`popout-cluster-row-${cid}`}
                      className="flex cursor-pointer items-start gap-2 rounded px-1.5 py-1 hover:bg-gray-50 dark:hover:bg-white/5"
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() => toggleCluster(cid)}
                        data-testid={`popout-cluster-checkbox-${cid}`}
                        className="mt-0.5 rounded border-gray-300"
                      />
                      <span
                        className="mt-1 inline-block h-2.5 w-2.5 flex-shrink-0 rounded-sm"
                        style={{ backgroundColor: first.color }}
                      />
                      <span className="min-w-0 flex-1">
                        <span className="font-medium text-gray-900 dark:text-gray-100">
                          {sources.length === 1 ? `${sources[0].dataset.label} · ${first.label}` : first.label}
                        </span>
                        <span className="ml-1.5 text-gray-500 dark:text-gray-400">
                          — {totalReads.toLocaleString()} {totalReads === 1 ? 'read' : 'reads'}
                          {includeRefill && totalRefill > 0 && (
                            <> ({totalFit.toLocaleString()} fitted + {totalRefill.toLocaleString()} refilled)</>
                          )}
                        </span>
                        {sources.length > 1 && (
                          <div className="text-[11px] text-gray-500 dark:text-gray-400">
                            {perSource.map(x => `${x.src.dataset.label}: ${(membership === 'fit' ? x.info.fitCount : x.info.totalCount).toLocaleString()}`).join(' · ')}
                          </div>
                        )}
                      </span>
                    </label>
                  );
                })}
              </div>
            )}
          </div>

          {/* Combine option when multiple clusters are selected */}
          {pickedList.length > 1 && (
            <div className="space-y-1 border-t border-gray-100 pt-2 dark:border-white/10">
              <div className="font-medium text-gray-800 dark:text-gray-100">Multiple clusters</div>
              <label className="flex cursor-pointer items-center gap-2">
                <input
                  type="radio"
                  name="popout-combine"
                  checked={combine === 'union'}
                  onChange={() => setCombine('union')}
                  data-testid="popout-combine-union"
                />
                <span>Combine into one dataset{sources.length > 1 ? ' per source dataset' : ''}</span>
              </label>
              <label className="flex cursor-pointer items-center gap-2">
                <input
                  type="radio"
                  name="popout-combine"
                  checked={combine === 'separate'}
                  onChange={() => setCombine('separate')}
                  data-testid="popout-combine-separate"
                />
                <span>One dataset per cluster</span>
              </label>
            </div>
          )}

          {/* Membership mode: Follow (default) vs Freeze */}
          <div className="space-y-1 border-t border-gray-100 pt-2 dark:border-white/10">
            <div className="font-medium text-gray-800 dark:text-gray-100">Membership when panning or zooming out</div>
            <label className="flex cursor-pointer items-start gap-2">
              <input
                type="radio"
                name="popout-mode"
                checked={mode === 'follow'}
                onChange={() => setMode('follow')}
                data-testid="popout-mode-follow"
                className="mt-0.5"
              />
              <span>
                <span className="font-medium">Follow source cluster</span>{' '}
                <span className="text-gray-500 dark:text-gray-400">(default — keep starting reads and add refilled reads in new views)</span>
              </span>
            </label>
            <label className="flex cursor-pointer items-start gap-2">
              <input
                type="radio"
                name="popout-mode"
                checked={mode === 'freeze'}
                onChange={() => setMode('freeze')}
                data-testid="popout-mode-freeze"
                className="mt-0.5"
              />
              <span>
                <span className="font-medium">Freeze starting molecules</span>{' '}
                <span className="text-gray-500 dark:text-gray-400">(exact molecule snapshot, e.g. for statistics)</span>
              </span>
            </label>
          </div>

          {/* Refill & Source panel options */}
          <div className="space-y-1.5 border-t border-gray-100 pt-2 dark:border-white/10">
            <label className="flex cursor-pointer items-center gap-2">
              <input
                type="checkbox"
                checked={includeRefill}
                onChange={e => setIncludeRefill(e.target.checked)}
                data-testid="popout-include-refill"
                className="rounded border-gray-300"
              />
              <span>
                Include reads assigned by Fill from all reads
                {!anyRefill && !anySampledNoRefill && <span className="ml-1 text-gray-400">(all reads already fitted)</span>}
              </span>
            </label>
            {anySampledNoRefill && !anyPreview && (
              <div className="pl-5 text-[11px] text-sky-700 dark:text-sky-300">
                {includeRefill
                  ? (anyRefillLoading
                    ? 'Filling cluster membership across all reads in the working set…'
                    : 'Will assign all working-set reads to these clusters before creating the dataset.')
                  : 'Fit-only mode: will include only the sampled fit reads.'}
              </div>
            )}
            <label className="flex cursor-pointer items-center gap-2">
              <input
                type="checkbox"
                checked={minimizeSource}
                onChange={e => setMinimizeSource(e.target.checked)}
                data-testid="popout-minimize-source"
                className="rounded border-gray-300"
              />
              <span>Minimize source panel{sources.length > 1 ? 's' : ''} (restore any time from the minimized bar)</span>
            </label>
          </div>

          {/* Preview */}
          {previewNames.length > 0 && (
            <div className="rounded border border-gray-200 bg-gray-50 px-2.5 py-2 text-[11px] dark:border-white/10 dark:bg-white/5" data-testid="popout-preview">
              <div className="mb-0.5 font-medium text-gray-700 dark:text-gray-200">
                Will create {previewNames.length} {previewNames.length === 1 ? 'dataset' : 'datasets'}:
              </div>
              <div className="flex flex-wrap gap-1">
                {previewNames.map(name => (
                  <span key={name} className="rounded bg-white px-1.5 py-0.5 text-gray-800 shadow-sm ring-1 ring-gray-200 dark:bg-gray-800 dark:text-gray-100 dark:ring-white/10">
                    {name}
                  </span>
                ))}
              </div>
            </div>
          )}

          {tooMany && (
            <div className="rounded border border-red-200 bg-red-50 px-2.5 py-1.5 text-red-700 dark:border-red-900/50 dark:bg-red-950/40 dark:text-red-300">
              That would create {previewNames.length} datasets; at most {MAX_POPOUT_DATASETS} at a time.
            </div>
          )}

          {error && (
            <div className="rounded border border-red-200 bg-red-50 px-2.5 py-1.5 text-red-700 dark:border-red-900/50 dark:bg-red-950/40 dark:text-red-300" data-testid="popout-error">
              {error}
            </div>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-gray-200 px-4 py-2.5 dark:border-white/10">
          <button
            type="button"
            onClick={closePicker}
            disabled={busy}
            className="fb-btn-secondary h-7 px-3 text-xs"
          >
            Cancel
          </button>
          {blockedByStoppedPreview ? (
            <button
              type="button"
              onClick={() => void handleFinishFullClustering()}
              disabled={finishingFull || busy || Boolean(unsupported)}
              data-testid="popout-confirm-button"
              className="fb-btn-primary h-7 px-3 text-xs disabled:opacity-50"
            >
              {finishingFull ? 'Clustering all reads…' : 'Finish clustering for all reads'}
            </button>
          ) : (
            <button
              type="button"
              onClick={() => void handleConfirm()}
              disabled={!canCreate}
              data-testid="popout-confirm-button"
              className="fb-btn-primary h-7 px-3 text-xs disabled:opacity-50"
            >
              {busy
                ? (anyRefining ? 'Waiting for full clustering…' : anyRefillLoading ? 'Filling all reads…' : 'Creating…')
                : anyRefining
                  ? `Wait & create ${previewNames.length} ${previewNames.length === 1 ? 'dataset' : 'datasets'}`
                  : `Create ${previewNames.length} ${previewNames.length === 1 ? 'dataset' : 'datasets'}`}
            </button>
          )}
        </div>
      </div>
    </div>,
    document.body,
  );
}
