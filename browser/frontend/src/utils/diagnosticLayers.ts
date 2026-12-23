/**
 * Diagnostic layers: intermediate or debug layers an analysis keeps for checking it, hidden from the layer list
 * until "Show diagnostic layers" is on (a per-viewer setting, off by default). Display only: no data is removed,
 * a diagnostic layer that is switched on stays listed, and figures, sessions and exports that name one keep
 * rendering it. LABELS_PLAIN.md (Layers) gives the reasons per key.
 */
export const DIAGNOSTIC_LAYERS: ReadonlySet<string> = new Set([
  'tf_bam_original',    // the BAM's TF calls, kept while `tf` shows the re-called calls in a Find classes span
  'tf_native_replay',   // the re-called calls; inside the span they equal `tf`
  'nuc_native_replay', 'msp_native_replay',   // call-overlap (legacy) engine scaffold
  'tf_sr_lattice',      // older engine: calls after strand edge matching
  'tf_xcr',             // older engine: the class layer's cross-dataset links, as outlines
  'tf_cr_recalled',     // older engine: classes plus added footprints (= classes when nothing was added)
  'tf_recaller',        // consensus --bam-recaller-layer: the class calls at every tier
  'nucgeo',             // fiberhmm-scan shared patch geometries: no reader here (the Nucleosomes panel computes its own)
]);

export const SHOW_DIAGNOSTIC_LAYERS_KEY = 'fiberbrowser_show_diagnostic_layers';

export function isDiagnosticLayer(key: string): boolean {
  return DIAGNOSTIC_LAYERS.has(key);
}

/**
 * Is this layer listed? Diagnostic layers only with the setting on or while switched on; "Footprint classes
 * (edited)" (tf_cr_manual) only once the classes have been edited (before that it is identical to the class layer)
 * or while switched on.
 */
export function layerListed(key: string, opts: { showDiagnostic: boolean; enabled: boolean; curationRevision?: number | null }): boolean {
  if (opts.enabled || opts.showDiagnostic) return true;
  if (isDiagnosticLayer(key)) return false;
  if (key === 'tf_cr_manual') return (opts.curationRevision ?? 0) > 0;
  return true;
}
