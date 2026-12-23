/**
 * Identify's input other than the lens consensus (3.2.1, V4): a graph allele (Inspect › Graph › Identify this allele).
 * Inspect › Sequence then identifies these bases (local first, RepeatMasker naming as set, Dfam behind its confirm
 * step, as for the consensus); "Back to the lens consensus" drops it. This page only.
 */
import { create } from 'zustand';
import type { LensResponse } from '../../insertion/insertionLensModel';
import { identifyLens } from '../../insertion/IdentifyTab';

export interface AlleleInput {
  /** "hap1 · 296 bp graph allele". */
  label: string;
  datasetId: string;
  key: string;
  response: LensResponse;
  /** The Inspect focus it was chosen for (Codex audit 63 D-16: another focus never shows it as its sequence). */
  focusKey?: string | null;
}

/** A focus's identity for the inputs bound to it. */
export function focusIdentity(focus: { kind?: unknown; id: string; datasetId?: string | null; chrom?: string | null } | undefined | null): string | null {
  return focus ? JSON.stringify([String(focus.kind ?? ''), focus.id, focus.datasetId ?? null, focus.chrom ?? null]) : null;
}

export const useAlleleIdentify = create<{ input: AlleleInput | null; set: (input: AlleleInput | null) => void }>(set => ({
  input: null, set: input => set({ input }),
}));

/** A graph allele's bases as Identify's input (a one-sequence lens answer, as the Difference inspector's observed read). */
export function alleleLens(seq: string, chrom: string, position: number, label: string, datasetId: string): LensResponse {
  return {
    success: true, dataset_id: datasetId, chrom, flank: 0,
    site: { pos: position, tolerance: 0, len_min: seq.length, len_max: seq.length },
    cluster: { ref: position, len: seq.length, len_lo: seq.length, len_hi: seq.length, carriers: 0, reference: 0 },
    carriers: [], reference: [], excluded: { other_insert: 0, not_informative: 0 }, truncated: { carriers: 0, reference: 0 },
    consensus: { seq, length: seq.length, n_reads: 0, seconds: 0, method_label: `graph allele (${label})` },
  } as LensResponse;
}

/** Identify a graph allele: Sequence shows it. */
export function identifyAllele(seq: string, chrom: string, position: number, label: string, datasetId: string, registrationKey: string,
  focusKey: string | null = null): void {
  const response = alleleLens(seq, chrom, position, label, datasetId);
  const key = `graph-allele|${registrationKey}|${chrom}|${position}|${label}|${seq.length}`;
  useAlleleIdentify.getState().set({ label, datasetId, key, response, focusKey });
  identifyLens(response, datasetId, { key });
}
