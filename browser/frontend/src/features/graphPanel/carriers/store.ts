/**
 * The graph Quantify card's state (a browser-store extension, saved with the session as `frontend.graphQuant`):
 * every tunable with the design's default (the server's DEFAULTS in services/graph_panel/carriers.py; a drift test
 * holds the two together), the card's display spec, and the insertion it is open on. Reads' eligibility follows the
 * toolbar's "spanning reads" checkbox (spanningOnly), so it is not stored here.
 */
import { registerStoreExtension } from '../../../stores/storeExtensions';
import type { BrowserState } from '../../../stores/browserStore';
import { DEFAULT_QUANT_SPEC, normalizeQuantSpec, type QuantSpec } from '../../windowQuant/spec';
import type { GraphFeatureRef } from './api';

export const GRAPH_QUANT_VERSION = 1;
export const GRAPH_PARTS = ['interior', 'site', 'junction', 'flanks'] as const;
export const GRAPH_COMPARISONS = ['carriers-datasets', 'carriers', 'haplotype-datasets', 'datasets'] as const;
export const GRAPH_AXES = ['scaled', 'bp'] as const;
export const GRAPH_MEASURES = ['graph:opening', 'layer:fire', 'layer:nuc', 'layer:tf', 'layer:m6a', 'size:band'] as const;

export type GraphPart = typeof GRAPH_PARTS[number];
export type GraphComparison = typeof GRAPH_COMPARISONS[number];

export interface GraphQuantSettings {
  part: GraphPart;
  comparison: GraphComparison;
  measures: string[];
  /** Profile along the feature: the interior scaled 0-1, or bp from the left breakpoint. */
  axis: typeof GRAPH_AXES[number];
  flank: number;
  junction: number;
  margin: number;
  opening_bp: number;
  min_allele_fraction: number;
  native_window: number;
  native_non_carriers: boolean;
  native_partial_bp: number;
  interior_bins: number;
  flank_bins: number;
  size_from: number;
  size_to: number;
}

// DEFAULTS (services/graph_panel/carriers.py): kept equal by tests/test_graph_carriers_parity.py.
export const DEFAULT_GRAPH_QUANT_SETTINGS: GraphQuantSettings = Object.freeze({
  part: 'interior', comparison: 'carriers-datasets', measures: ['graph:opening', 'layer:fire', 'layer:nuc'], axis: 'scaled',
  flank: 500, junction: 150, margin: 50, opening_bp: 150, min_allele_fraction: 0.5, native_window: 50, native_non_carriers: true, native_partial_bp: 10,
  interior_bins: 20, flank_bins: 10, size_from: 0, size_to: 90,
}) as GraphQuantSettings;

const LIMITS: Record<string, [number, number]> = { flank: [1, 20000], native_partial_bp: [1, 10000], junction: [1, 5000], margin: [0, 5000], opening_bp: [1, 100000],
  native_window: [0, 5000], interior_bins: [2, 200], flank_bins: [1, 100], size_from: [0, 100000], size_to: [1, 100000] };

export function normalizeGraphQuantSettings(raw: unknown): GraphQuantSettings {
  const r = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  const d = DEFAULT_GRAPH_QUANT_SETTINGS;
  const pick = <T extends string>(v: unknown, opts: readonly T[], def: T): T => (typeof v === 'string' && (opts as readonly string[]).includes(v) ? v as T : def);
  const int = (k: string) => {
    const v = r[k];
    const [lo, hi] = LIMITS[k];
    return typeof v === 'number' && Number.isFinite(v) ? Math.round(Math.min(hi, Math.max(lo, v))) : (d as unknown as Record<string, number>)[k];
  };
  const measures = Array.isArray(r.measures) ? [...new Set(r.measures.filter((m): m is string => typeof m === 'string' && (GRAPH_MEASURES as readonly string[]).includes(m)))] : d.measures;
  const out: GraphQuantSettings = {
    part: pick(r.part, GRAPH_PARTS, d.part), comparison: pick(r.comparison, GRAPH_COMPARISONS, d.comparison),
    measures: measures.length ? measures : [...d.measures], axis: pick(r.axis, GRAPH_AXES, d.axis),
    flank: int('flank'), junction: int('junction'), margin: int('margin'), opening_bp: int('opening_bp'),
    min_allele_fraction: typeof r.min_allele_fraction === 'number' && r.min_allele_fraction > 0 && r.min_allele_fraction <= 1 ? r.min_allele_fraction : d.min_allele_fraction,
    native_window: int('native_window'), native_partial_bp: int('native_partial_bp'), native_non_carriers: typeof r.native_non_carriers === 'boolean' ? r.native_non_carriers : d.native_non_carriers,
    interior_bins: int('interior_bins'), flank_bins: int('flank_bins'), size_from: int('size_from'), size_to: int('size_to'),
  };
  if (out.size_from >= out.size_to) { out.size_from = d.size_from; out.size_to = d.size_to; }
  return out;
}

/** The server's options for a request: the settings' tunables plus the spanning checkbox. */
export function requestOptions(s: GraphQuantSettings, spanning: boolean): Record<string, unknown> {
  const { comparison: _c, measures: _m, ...rest } = s;
  return { ...rest, spanning };
}

export interface GraphQuantOpen { panelId: string; ref: GraphFeatureRef; label: string }

export interface GraphQuantState {
  version: number;
  settings: GraphQuantSettings;
  /** Display and statistics of the card's table (the window-quant spec; bounds and comparison are the graph's). */
  spec: QuantSpec;
  open: GraphQuantOpen | null;
}

export const emptyGraphQuant = (): GraphQuantState => ({ version: GRAPH_QUANT_VERSION, settings: { ...DEFAULT_GRAPH_QUANT_SETTINGS, measures: [...DEFAULT_GRAPH_QUANT_SETTINGS.measures] },
  spec: { ...DEFAULT_QUANT_SPEC, measures: [] }, open: null });

function normalizeOpen(raw: unknown): GraphQuantOpen | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, any>;
  const ref = r.ref;
  if (typeof r.panelId !== 'string' || !ref || typeof ref.registrationId !== 'string' || typeof ref.target !== 'string'
    || typeof ref.position !== 'number' || !ref.revisions) return null;
  return { panelId: r.panelId, label: typeof r.label === 'string' ? r.label : 'Insertion', ref: { ...ref } };
}

export function normalizeGraphQuant(raw: unknown): GraphQuantState {
  if (!raw || typeof raw !== 'object') return emptyGraphQuant();
  const r = raw as Record<string, unknown>;
  return { version: GRAPH_QUANT_VERSION, settings: normalizeGraphQuantSettings(r.settings), spec: normalizeQuantSpec(r.spec), open: normalizeOpen(r.open) };
}

declare module '../../../stores/browserStore' {
  interface BrowserState {
    graphQuant: GraphQuantState;
    setGraphQuantSettings: (patch: Partial<GraphQuantSettings>) => void;
    updateGraphQuantSpec: (patch: Partial<QuantSpec>) => void;
    openGraphQuant: (open: GraphQuantOpen | null) => void;
  }
}

let registered = false;

export function registerGraphQuantState(): void {
  if (registered) return;
  registered = true;
  registerStoreExtension({
    id: 'graphQuant',
    keys: ['graphQuant'],
    refreshFree: true,
    create: set => ({
      graphQuant: emptyGraphQuant(),
      setGraphQuantSettings: (patch: Partial<GraphQuantSettings>) => set(s => ({ graphQuant: { ...s.graphQuant,
        settings: normalizeGraphQuantSettings({ ...s.graphQuant.settings, ...patch }) } })),
      updateGraphQuantSpec: (patch: Partial<QuantSpec>) => set(s => ({ graphQuant: { ...s.graphQuant, spec: normalizeQuantSpec({ ...s.graphQuant.spec, ...patch }) } })),
      openGraphQuant: (open: GraphQuantOpen | null) => set(s => ({ graphQuant: { ...s.graphQuant, open } })),
    }),
    serialize: (s: BrowserState) => ({ graphQuant: s.graphQuant }),
    restoreSnapshot: () => ({}),
    importSession: frontend => ({ graphQuant: normalizeGraphQuant(frontend?.graphQuant) }),
  });
}
