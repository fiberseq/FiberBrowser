/**
 * Δ and q on the NFR family cards (HUB_32 P5, mock 02/03): per variant and per dataset, the change in open share
 * against the first open dataset and its q, from the hub's Differential over every variant of the run (one BH family
 * per run, not per card). Only in the hub (with the hub workspace off the cards are as in 3.1) and only with two or
 * more datasets open; computed once per run (cached by its job id).
 */
import { useMemo } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../../stores/browserStore';
import { useFindDeltaQ, type DeltaQ, type FindFeature } from '../../../features/hub/findDeltaQ';
import { DeltaQCell, DeltaQHeader } from '../../../features/hub/findDeltaQCell';
import { useHubWorkspaceFlagStore } from '../../../features/plots/hubWorkspaceFlag';
import type { AccessibilityResult } from '../api';
import { variantRef } from '../NfrFeatureTrack';

export interface NfrDeltaQ {
  reference: string;
  datasets: string[];
  label: (id: string) => string;
  cellsFor: (variantId: string) => Record<string, DeltaQ>;
  error: string | null;
  loading: boolean;
}

export function useNfrDeltaQ(jobId: string | null | undefined, result: AccessibilityResult | null | undefined): NfrDeltaQ | null {
  const hubOn = useHubWorkspaceFlagStore(s => s.enabled);
  const open = useBrowserStore(useShallow(s => s.datasets.map(d => d.id)));
  const labels = useBrowserStore(useShallow(s => Object.fromEntries(s.datasets.map(d => [d.id, d.label || d.id]))));
  const features = useMemo<FindFeature[]>(() => (!result || !jobId ? [] : result.nfrs.flatMap(n => n.variants.map(v => ({
    key: v.id, label: `${n.id} ${v.name}`, kind: 'nfr.variant', chrom: result.region.chrom, start: v.L, end: v.R, refs: [variantRef({ jobId, result }, v)] })))), [jobId, result]);
  // The open datasets the run covers (in panel order): a run over one of two open datasets has no columns.
  const runDatasets = useMemo(() => { const ids = new Set((result?.datasets ?? []).map(d => d.dataset_id)); return open.filter(id => ids.has(id)); }, [open, result]);
  const dq = useFindDeltaQ(jobId, features, { enabled: hubOn, datasets: runDatasets });
  if (!hubOn || !dq.available || !features.length) return null;
  return {
    reference: dq.result?.reference ?? runDatasets[0], datasets: dq.result?.datasets ?? runDatasets.slice(1),
    label: id => labels[id] ?? id, cellsFor: dq.cellsFor, error: dq.error, loading: dq.loading,
  };
}

/** The card's header strip over its variant rows. */
export function NfrDeltaQHead({ dq }: { dq: NfrDeltaQ }) {
  return (
    <div className="mt-1 flex items-end gap-x-2 border-b border-gray-100 pb-0.5 text-[11px] dark:border-white/5" data-testid="nfr-delta-q-head">
      <span className="flex-1 text-[10px] text-ink-muted">Δ and q against {dq.label(dq.reference)}</span>
      {dq.datasets.map(ds => <DeltaQHeader key={ds} as="span" datasetLabel={dq.label(ds)} referenceLabel={dq.label(dq.reference)} />)}
    </div>
  );
}

/** One variant's Δ and q cells (one per non-reference dataset). */
export function NfrDeltaQCells({ dq, variantId }: { dq: NfrDeltaQ; variantId: string }) {
  const cells = dq.cellsFor(variantId);
  const missing = dq.error ? `Not computed this time: ${dq.error}` : 'Not in the Differential’s answer';
  return <>{dq.datasets.map(ds => <DeltaQCell key={ds} as="span" dataset={ds} value={cells[ds]} pending={dq.loading} missing={missing} />)}</>;
}
