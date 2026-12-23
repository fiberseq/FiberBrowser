/** Saved panel scans and live SNP scans share the same dataset-scoped hub identity. */
import type { BrowserState } from '../../stores/browserStore';
import { registerHubProvider, type HubView } from '../hub/hubState';
import { datasetGroups, dsKey, overlapsView } from '../hub/providers';
import type { FeatureHit, FeatureSet, FeatureTypeDecl } from '../hub/types';
import { useVariantsStore } from './variantsState';
import { registerUnavailableReason, UNAVAILABLE } from '../classSelect/unavailable';
import { sameChrom } from '../../utils/chromAliases';
import { useBrowserStore } from '../../stores/browserStore';
import type { SnpScan } from './api';
import { scanIsCurrent } from './useSnpScan';
import { useReadActionsStore } from '../../stores/readActionsStore';

const TYPE: FeatureTypeDecl = { typeId: 'var.snp', module: 'browser:snp', label: 'SNP', plural: 'SNPs', provides: ['hit', 'state'],
  anchor: 'start', zeroWidth: true, scores: [{ name: 'maf', label: 'Minor allele fraction', kind: 'fraction', better: 'none', perGroup: true }],
  roles: { prevalence: 'maf' } };
export function snpSets(s: BrowserState, view: HubView): FeatureSet[] {
  const scans = new Map(Object.values(useVariantsStore.getState().scans).map(scan => [scan.scan_key, scan]));
  for (const p of s.panels) if (p.variants?.scan) scans.set(p.variants.scan.scan_key, p.variants.scan);
  return [...scans.values()].flatMap(scan => {
    if (scan.target?.genome || !s.datasets.some(d => d.id === scan.dataset_id) || !overlapsView(scan.region.chrom, scan.region.start, scan.region.end, view)) return [];
    // (only scans read under the population shown now: an obsolete scan is history, not a current set; Codex 321 r2 #14)
    if (!scanIsCurrent(scan, s, scan.dataset_id)) return [];
    const ds = scan.dataset_id, chrom = scan.region.chrom, setId = `browser:snp:${ds}:${scan.scan_key}`;
    const hits: FeatureHit[] = scan.snps.filter(n => overlapsView(chrom, n.pos, n.pos + (n.kind === 'del' ? n.length : n.kind === 'ins' ? 0 : 1), view)).map(n => ({
      setId, hitId: `snp:${ds}:${chrom}:${n.id}`, typeId: TYPE.typeId, frame: { kind: 'linear', chrom }, chrom, start: n.pos,
      end: n.pos + (n.kind === 'del' ? n.length : n.kind === 'ins' ? 0 : 1), anchor: n.pos, label: `${n.alleles.join('/')} @ ${n.pos + 1}`,
      scores: { maf: n.maf }, values: { [dsKey(ds)]: { prevalence: { v: n.maf, n: n.depth } } },
      // (an insertion's known bases: each read's insertion is compared by them, Codex r3)
      stateSpec: { kind: 'snp', alleles: n.alleles, alt: n.alt, variantKind: n.kind, length: n.length, ...(n.inserted ? { inserted: n.inserted } : {}) },
      detail: { kind: n.kind, length: n.length, alleleId: n.kind === 'snv' && n.ref ? `snv:${n.ref}>${n.alt}` : undefined,  passes: n.passes, scan: scan.scan_key }, link: { panel: 'variants', payload: { snp: n.id, dataset: ds, chrom, scan: scan.scan_key } },
    }));
    return [{ setId, typeId: TYPE.typeId, type: TYPE, frame: { kind: 'linear' as const, chrom }, datasets: [ds], groups: datasetGroups(s, [ds]),
      coverage: { territory: 'regions' as const, ref: `${chrom}:${scan.region.start}-${scan.region.end}` }, count: hits.length, status: 'complete' as const,
      source: { kind: 'inline' as const, hits }, provenance: { producer: 'browser' as const, module: 'snp', inputs: [ds], units: 'regions' as const } }];
  });
}
export function registerSnpHubProvider(): void {
  registerHubProvider({ id: 'snp', sets: snpSets, subscribe: fn => {
    // (Hide read changes which scans are current, as the browser's read filters do)
    const a = useVariantsStore.subscribe(fn), b = useReadActionsStore.subscribe(fn);
    return () => { a(); b(); };
  } });
}

/** `datasetId`'s scans of its own reads (no split subset, not on another genome) over `chrom:pos`. */
export function snpScansAt(datasetId: string, chrom: string | undefined, pos: number | undefined): SnpScan[] {
  if (!chrom || pos == null) return [];
  const scans: SnpScan[] = [...Object.values(useVariantsStore.getState().scans)];
  for (const p of useBrowserStore.getState().panels) if (p.variants?.scan) scans.push(p.variants.scan as SnpScan);
  return scans.filter(scan => scan.dataset_id === datasetId && !scan.target?.genome && !scan.target?.readIds
    && sameChrom(scan.region.chrom, chrom) && scan.region.start <= pos && pos < Math.max(scan.region.end, scan.region.start + 1));
}

/** The hub's Combinations: a SNP of one dataset's scan, in another dataset, by its real reason (never an error: a SNP
 * missing there is real variation, or a scan not run): scanned there and not called; scanned and called as that
 * dataset's own SNP (its own hit); or not scanned there. */
export function registerSnpUnavailableReason(): void {
  registerUnavailableReason('var-snp', (ref, datasetId) => {
    const scans = snpScansAt(datasetId, ref.chrom, ref.start);
    if (!scans.length) return UNAVAILABLE.not_scanned;
    if (scans.some(scan => scan.snps.some(n => n.pos === ref.start))) return UNAVAILABLE.own_hit;
    return { ...UNAVAILABLE.not_called, text: 'not called in this dataset (scanned here; no SNP at this site)' };
  });
}
