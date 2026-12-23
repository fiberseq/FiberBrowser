import type { RegionReference } from '../types/capture';

/**
 * Fetch each capture region's sequence. A region whose sequence can't be
 * fetched (contig missing from the FASTA) or comes back short (past the contig
 * end) is reported, never filled in. A reference refusal (the server has another reference than the page shows)
 * stops the fetch: no region is read.
 */
export async function fetchCaptureSequences(
  regions: Array<{ name: string; chrom: string; start: number; end: number; reference?: RegionReference }>,
  fetchSequence: (chrom: string, start: number, end: number, reference?: RegionReference) => Promise<string>,
  onProgress?: (index: number, total: number) => void,
): Promise<{ entries: Array<{ name: string; seq: string }>; failures: string[] }> {
  const entries: Array<{ name: string; seq: string }> = [];
  const failures: string[] = [];
  for (let i = 0; i < regions.length; i++) {
    const r = regions[i];
    onProgress?.(i, regions.length);
    const want = r.end - r.start;
    try {
      // Under the reference the region was made on: the server refuses it when that is not its active one.
      const seq = await fetchSequence(r.chrom, r.start, r.end, r.reference);
      if (seq.length < want) failures.push(`${r.name} (${r.chrom}:${r.start}-${r.end}) has ${seq.length} of ${want} bases`);
      else entries.push({ name: r.name, seq });
    } catch (e) {
      // The server has another reference than the page shows (utils/referenceContract): nothing more is fetched,
      // and no file is made from the regions' coordinates on the wrong sequence (audit 63 e8).
      if ((e as { referenceMismatch?: boolean })?.referenceMismatch) {
        return { entries: [], failures: [e instanceof Error ? e.message : String(e)] };
      }
      failures.push(`${r.name} (${r.chrom}:${r.start}-${r.end}) is not in the reference`);
    }
  }
  return { entries, failures };
}
