import { describe, expect, it } from 'vitest';
import { DIAGNOSTIC_LAYERS, layerListed } from './diagnosticLayers';
import { getLayerLabel } from './layerColors';

describe('diagnostic layers', () => {
  it('hides diagnostic layers unless the setting is on or the layer is switched on', () => {
    expect(layerListed('tf_native_replay', { showDiagnostic: false, enabled: false })).toBe(false);
    expect(layerListed('tf_native_replay', { showDiagnostic: true, enabled: false })).toBe(true);
    expect(layerListed('tf_bam_original', { showDiagnostic: false, enabled: true })).toBe(true);
    expect(layerListed('tf', { showDiagnostic: false, enabled: false })).toBe(true);
    expect(layerListed('tf_rc', { showDiagnostic: false, enabled: false })).toBe(true);
  });
  it('lists the edited class layer only after an edit', () => {
    expect(layerListed('tf_cr_manual', { showDiagnostic: false, enabled: false, curationRevision: 0 })).toBe(false);
    expect(layerListed('tf_cr_manual', { showDiagnostic: false, enabled: false, curationRevision: 2 })).toBe(true);
    expect(layerListed('tf_cr_manual', { showDiagnostic: false, enabled: true, curationRevision: 0 })).toBe(true);
  });
  it('every diagnostic layer has a plain name, never its raw key', () => {
    for (const key of DIAGNOSTIC_LAYERS) expect(getLayerLabel(key)).not.toBe(key);
  });
});
