export interface CaptureRegion {
  id: string;
  name: string;
  chrom: string;
  start: number;   // 0-based genomic (without padding)
  end: number;
  padding: number;  // Per-region padding in bp (stamped at add-time)
  addedAt: number;
  source: 'bounding' | 'viewport' | 'custom';
  /** The reference the region's coordinates are on (stamped when added; a recovered or restored cart: its saved
   * reference). Its sequence is asked for under this reference (utils/referenceContract), never the page's. */
  reference?: RegionReference;
}

export interface RegionReference {
  assembly: string | null;
  fasta: string | null;
  /** The server's sequence token for it when the region was added (the FASTA itself). */
  sequence?: string | null;
}
