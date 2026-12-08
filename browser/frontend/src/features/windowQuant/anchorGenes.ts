/**
 * The genes a view's gene anchor (TSS / gene end) is resolved from: one source for the relative axis band, the window
 * band, the window fields and the quantification (Codex port-3.2 MEDs: they must agree).
 *
 * The main view (main assembly, main locus) uses the store's genes. A panel at its own locus (Each panel navigates, a
 * split moved elsewhere) or on another assembly (panel.genome) loads genes for its own view, as its gene track does,
 * keyed by assembly, range and GTF generation. Gene anchors are looked up over the view padded by ANCHOR_GENE_PAD
 * views on each side (the main view's gene prefetch); the headless twin (services/figure/tracks/relative_axis.py)
 * pads the same way.
 */
import { useEffect, useState } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { getGenes } from '../../api/reference';
import type { Gene } from '../../types';
import { isMetaChrom } from '../metaLocus/metaChrom';

/** Gene anchors: genes over the view padded by this many view widths on each side (the main view's gene prefetch). */
export const ANCHOR_GENE_PAD = 1.5;

export function anchorGeneRange(view: { start: number; end: number }): { start: number; end: number } {
  const pad = Math.round(Math.max(3, view.end - view.start) * ANCHOR_GENE_PAD);
  return { start: Math.max(0, view.start - pad), end: view.end + pad };
}

// Genes for views other than the main one: key -> genes (null while loading). Small: one entry per distinct view.
const OWN_VIEW_GENES = new Map<string, Gene[] | null>();
const listeners = new Set<() => void>();
const keyOf = (genome: string | null | undefined, chrom: string, r: { start: number; end: number }) => `${genome ?? ''}|${chrom}|${r.start}|${r.end}`;

// The last genes loaded per assembly, chromosome and annotation: used while a panned panel's new range loads, so its
// band (and the row height) holds steady instead of dropping out at every step.
const LAST_LOADED = new Map<string, Gene[]>();

export function ownViewGenes(genome: string | null | undefined, view: { chrom: string; start: number; end: number }, gtfGeneration: number): Gene[] | null {
  const r = anchorGeneRange(view);
  const key = `${keyOf(genome, view.chrom, r)}|${gtfGeneration}`;
  const lastKey = `${genome ?? ''}|${view.chrom}|${gtfGeneration}`;
  const got = OWN_VIEW_GENES.get(key);
  if (got) return got;
  if (OWN_VIEW_GENES.has(key)) return LAST_LOADED.get(lastKey) ?? null;
  OWN_VIEW_GENES.set(key, null);
  if (OWN_VIEW_GENES.size > 64) OWN_VIEW_GENES.delete(OWN_VIEW_GENES.keys().next().value as string);
  getGenes(view.chrom, r.start, r.end, undefined, genome)
    .then(res => { OWN_VIEW_GENES.set(key, res.genes ?? []); LAST_LOADED.set(lastKey, res.genes ?? []); if (LAST_LOADED.size > 16) LAST_LOADED.delete(LAST_LOADED.keys().next().value as string); })
    .catch(() => { OWN_VIEW_GENES.set(key, []); })
    .finally(() => { for (const l of listeners) l(); });
  return LAST_LOADED.get(lastKey) ?? null;
}

/** A view that is not the main one: another locus, or another assembly (a panel's own genome). */
export function isOwnView(view: { chrom: string; start: number; end: number }, genome: string | null | undefined,
  main: { chrom: string; start: number; end: number }): boolean {
  return !!genome || view.chrom !== main.chrom || view.start !== main.start || view.end !== main.end;
}

/** Re-render when genes for some view have loaded. */
export function useAnchorGenesTick(): number {
  const [tick, setTick] = useState(0);
  useEffect(() => {
    const l = () => setTick(t => t + 1);
    listeners.add(l);
    return () => { listeners.delete(l); };
  }, []);
  return tick;
}

/**
 * The genes for anchoring in this view: the store's genes for the main view; otherwise that view's own genes (null
 * while they load). `wanted` false (an anchor that needs no gene): the store's genes, nothing is fetched.
 */
export function useAnchorGenes(view: { chrom: string; start: number; end: number; genome?: string | null } | null, wanted: boolean): readonly Gene[] | null {
  const genes = useBrowserStore(s => s.genes);
  const chrom = useBrowserStore(s => s.chrom);
  const start = useBrowserStore(s => s.start);
  const end = useBrowserStore(s => s.end);
  const gtfGeneration = useBrowserStore(s => s.refreshGeneration);
  useAnchorGenesTick();
  if (!view || !wanted || isMetaChrom(view.chrom) || !isOwnView(view, view.genome, { chrom, start, end })) return genes;
  return ownViewGenes(view.genome, view, gtfGeneration);
}

/** Test hook: forget the genes loaded for views other than the main one. */
export function resetOwnViewGenesForTests(): void { OWN_VIEW_GENES.clear(); LAST_LOADED.clear(); }
