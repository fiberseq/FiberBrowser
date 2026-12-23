/**
 * The insertion lens's consensus as the page knows it (3.2.1, V4): Variants › Inspect's card copies it (Copy sequence)
 * without loading the lens again. Per lens host; cleared when the lens has none.
 */
import { create } from 'zustand';

/** The consensus with what it is of: the lens's dataset, reference (`genome`, the panel view's) and insertion (the SV
 * cluster `ref`/`len` the lens classified; null when the lens had none). Copy sequence uses it only for that variant. */
export interface LensConsensus { datasetId: string; chrom: string; genome: string | null; pos: number; ref: number | null; len: number | null; seq: string }

export const useLensConsensus = create<{ byHost: Record<string, LensConsensus | null>; put: (host: string, c: LensConsensus | null) => void }>(set => ({
  byHost: {},
  put: (host, c) => set(s => (s.byHost[host] === c ? s : { byHost: { ...s.byHost, [host]: c } })),
}));
