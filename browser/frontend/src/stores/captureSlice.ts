import type { BrowserState } from './browserStore';
import type { CaptureRegion } from '../types/capture';
import { logActivity } from '../utils/activityLog';
import { sequenceFor, stampReference } from '../utils/regionReference';

const _log = (label: string, details: Record<string, unknown>) =>
  logActivity({ timestamp: Date.now(), kind: 'ui', label, details });

// ============================================================
// CAPTURE SLICE — Interface
// ============================================================

export interface CaptureSlice {
  captureRegions: CaptureRegion[];
  capturePadding: number;

  addCaptureRegion: (region: CaptureRegion) => void;
  addCaptureRegions: (regions: CaptureRegion[]) => void;
  removeCaptureRegion: (id: string) => void;
  updateCaptureRegionName: (id: string, name: string) => void;
  updateCaptureRegionPadding: (id: string, padding: number) => void;
  setCaptureRegions: (regions: CaptureRegion[]) => void;
  clearCaptureRegions: () => void;
  setCapturePadding: (padding: number) => void;
}

// ============================================================
// CAPTURE SLICE — Implementation
// ============================================================

/** The reference the page shows (utils/referenceContract pageReference), from the store itself. */
const pageReferenceOf = (s: BrowserState) => {
  const assembly = s.currentGenome ?? null;
  const fasta = assembly ? null : (s.fastaPath ?? null);
  return { assembly, fasta, sequence: sequenceFor(assembly, fasta) };
};

export function createCaptureSlice(
  set: (partial: Partial<BrowserState> | ((state: BrowserState) => Partial<BrowserState>)) => void,
  _get: () => BrowserState,
): CaptureSlice {
  return {
    captureRegions: [],
    capturePadding: 0,

    addCaptureRegion: (region) => {
      _log('add_capture_region', { id: region.id, name: region.name });
      set((s) => ({ captureRegions: [...s.captureRegions, ...stampReference([region], pageReferenceOf(_get()))] }));
    },

    addCaptureRegions: (regions) => {
      _log('add_capture_regions', { count: regions.length });
      // Each region names the reference its coordinates are on (audit 63 e8: a cart recovered on another reference).
      set((s) => ({ captureRegions: [...s.captureRegions, ...stampReference(regions, pageReferenceOf(_get()))] }));
    },

    removeCaptureRegion: (id) => {
      _log('remove_capture_region', { id });
      set((s) => ({ captureRegions: s.captureRegions.filter((r) => r.id !== id) }));
    },

    updateCaptureRegionName: (id, name) => {
      _log('rename_capture_region', { id, name });
      set((s) => ({
        captureRegions: s.captureRegions.map((r) => (r.id === id ? { ...r, name } : r)),
      }));
    },

    updateCaptureRegionPadding: (id, padding) => {
      _log('repad_capture_region', { id, padding });
      set((s) => ({
        captureRegions: s.captureRegions.map((r) => (r.id === id ? { ...r, padding: Math.max(0, padding) } : r)),
      }));
    },

    setCaptureRegions: (regions) => {
      _log('set_capture_regions', { count: regions.length });
      // A cart set from outside (the notebook bridge): regions without a reference take the page's (audit 63 e9).
      set({ captureRegions: stampReference(regions, pageReferenceOf(_get())) });
    },

    clearCaptureRegions: () => {
      _log('clear_capture_regions', {});
      set({ captureRegions: [] });
    },

    setCapturePadding: (padding) => {
      _log('set_capture_padding', { padding });
      set({ capturePadding: Math.max(0, padding) });
    },
  };
}
