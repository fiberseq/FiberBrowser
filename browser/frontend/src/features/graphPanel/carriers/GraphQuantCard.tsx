/**
 * Quantify carriers vs non-carriers: the graph Quantify card's body (3.2 graph-panel interactions), and its hosts.
 *
 * - The body (`CarrierQuantBody`): part, comparison, measures, Options, bars / lines / table with Wilson intervals and
 *   tests (QuantResultView, the window-quant engine's computeQuant, the same as the Python twin's), the profile along
 *   the feature (scaled / true bp), the link back (a bar or row keeps only its reads in every panel of its dataset),
 *   TSV. One body for graph insertions (`/api/graph/quantify`, test ids `graph-quant-*`, unchanged from 3.2.0) and, in
 *   3.2.1, native SVs and lift differences (`/api/variants/quantify`, Variants › Compare, test ids `variant-quant-*`).
 * - Hosts (3.2.1 Variants, V6): docked in Variants › Compare (`GraphQuantDocked`), or the 3.2.0 floating card at the
 *   bottom right over the reads (`GraphQuantCard`, only under `?variants_classic=1`).
 */
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { useBrowserStore } from '../../../stores/browserStore';
import { useWorkspaceSettingsKey } from '../../variants/workspaceSettingsKey';
import { useElementWidth } from '../../../hooks/useElementWidth';
import { computeQuant, cellReads, type QuantResult } from '../../windowQuant/engine';
import { QuantResultView } from '../../windowQuant/QuantResultView';
import type { QuantSpec } from '../../windowQuant/spec';
import type { UnitSums } from '../../windowQuant/windowMaths';
import { fetchGraphQuant, graphCohort, type GraphQuantResponse } from './api';
import { useReadCohortRevision } from '../../variants/genotypeActions';
import { applyOwnedFilter, clearCarrierFilter, featureLabel, restoreFilters, type FilterSnapshot } from './actions';
import { signalFilterUrl } from '../../../utils/signalFilters';
import { readPolicyUrl } from '../../../utils/readPolicyParams';
import { GRAPH_AXES, GRAPH_COMPARISONS, GRAPH_MEASURES, GRAPH_PARTS, requestOptions, type GraphQuantSettings } from './store';

const MEASURE_LABELS: Record<string, string> = { 'graph:opening': 'Opening', 'layer:fire': 'Accessibility', 'layer:nuc': 'Nuc',
  'layer:tf': 'TF', 'layer:m6a': 'm6A', 'size:band': 'Size band' };
export const PART_LABELS: Record<string, string> = { interior: 'interior (non-carriers: junction)', site: 'interior + flanks', junction: 'breakpoints ± N', flanks: 'flanks only' };
export const COMPARISON_LABELS: Record<string, string> = { 'carriers-datasets': 'carriers × dataset', carriers: 'carriers vs non-carriers',
  'haplotype-datasets': 'haplotype × dataset', datasets: 'datasets', 'genotype-datasets': 'genotype group × dataset' };
const sel = 'input-tool min-h-0 py-0.5 text-[11px]';
/** Test ids are written as the graph card's (3.2.0's, kept) and given the body's prefix. */
const GQ = 'graph-quant';

/** The response a body draws: the graph route's, or the variant route's (the same units-source shape). */
export type CarrierQuantResponse = Omit<GraphQuantResponse, 'feature' | 'observations' | 'counts'> & {
  feature: { id: string; contig: string; position: number; bp: number; zygosity?: string };
  observations: unknown[];
  counts: Record<string, number>;
};

export function graphQuantResult(res: Pick<CarrierQuantResponse, 'measures' | 'data' | 'groups' | 'assignments' | 'boundsBp' | 'noComparison'>, spec: QuantSpec): QuantResult {
  const measures = res.measures.map(def => ({ def: { ...def, available: true as const },
    data: { units: new Map(Object.entries(res.data[def.id]?.units ?? {}).map(([k, v]) => [k, v as unknown as UnitSums])) } }));
  // The mean only on graph bounds (groups are measured on bounds of different lengths); no test without a comparison.
  const s = { ...spec, stat: 'mean' as const, ...(res.noComparison ? { test: 'off' as const } : {}) };
  return computeQuant({ spec: s, measures, groups: res.groups, assignments: res.assignments, boundsBp: res.boundsBp, seed: s.bootSeed ?? s.seed });
}

/** The settings a body edits: the graph card's tunables (a variant's add the lens caps). */
export type CarrierQuantSettings = Omit<GraphQuantSettings, 'part' | 'comparison'> & { part: string; comparison: string; max_carriers?: number; max_reference?: number };

function NumberField({ label, k, s, set, step = 1, title, prefix }: { label: string; k: keyof CarrierQuantSettings; s: CarrierQuantSettings;
  set: (p: Partial<CarrierQuantSettings>) => void; step?: number; title?: string; prefix: string }) {
  return (
    <label className="flex items-center gap-1" title={title}>{label}
      <input type="number" step={step} className={`${sel} w-16`} data-testid={`graph-quant-opt-${String(k)}`.replace(GQ, prefix)} value={s[k] as number}
        onChange={e => { const v = Number(e.target.value); if (Number.isFinite(v)) set({ [k]: v } as Partial<CarrierQuantSettings>); }} />
    </label>
  );
}

function ProfileChart({ res, result, measure, width, dark, prefix, what }: { res: CarrierQuantResponse; result: QuantResult; measure: string; width: number;
  dark: boolean; prefix: string; what: string }) {
  const p = res.profile;
  const series = p.series.filter(x => x.measure === measure);
  const H = 120, padL = 34, padB = 22, W = width;
  const n = p.bins.length;
  const vals = series.flatMap(x => x.values.filter((v): v is number => v != null));
  const ymax = Math.max(0.05, ...vals) * 1.1;
  const x = (i: number) => padL + ((i + 0.5) / n) * (W - padL - 6);
  const y = (v: number) => 6 + (1 - v / ymax) * (H - padB - 6);
  const segs = ['left', 'interior', 'right'].map(sg => ({ sg, idx: p.bins.map((b, i) => (b.seg === sg ? i : -1)).filter(i => i >= 0) })).filter(z => z.idx.length);
  const colour = (g: string) => result.groups.find(q => q.id === g)?.color ?? '#888';
  const axisWord = p.axis === 'scaled' ? 'interior scaled 0–1' : `bp from the left breakpoint (allele ${p.allele_bp.toLocaleString('en-US')} bp)`;
  return (
    <svg width={W} height={H} data-testid={`graph-quant-profile`.replace(GQ, prefix)} data-axis={p.axis} data-bins={n} role="img"
      aria-label={`Profile along the ${what}: ${axisWord}`} className="text-gray-500">
      {segs.map(z => <rect key={z.sg} x={x(z.idx[0]) - (W - padL - 6) / n / 2} width={(z.idx.length * (W - padL - 6)) / n} y={6} height={H - padB - 6}
        fill={z.sg === 'interior' ? (dark ? '#422006' : '#fef3c7') : 'transparent'} />)}
      <line x1={padL} x2={W - 6} y1={H - padB} y2={H - padB} stroke="currentColor" strokeWidth={0.5} />
      <text x={2} y={12} fontSize={9} fill="currentColor">{ymax.toFixed(2)}</text>
      <text x={2} y={H - padB} fontSize={9} fill="currentColor">0</text>
      <text x={x(0)} y={H - 8} fontSize={9} fill="currentColor">−{p.flank.toLocaleString('en-US')} bp</text>
      <text x={(W + padL) / 2} y={H - 8} fontSize={9} fill="currentColor" textAnchor="middle">{axisWord}</text>
      <text x={W - 6} y={H - 8} fontSize={9} fill="currentColor" textAnchor="end">+{p.flank.toLocaleString('en-US')} bp</text>
      {series.map(sr => {
        // Each segment its own line (a non-carrier has no interior: its flanks are not joined across it).
        const paths: string[] = [];
        for (const z of segs) {
          let d = '';
          for (const i of z.idx) { const v = sr.values[i]; if (v == null) { if (d) paths.push(d); d = ''; continue; } d += `${d ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`; }
          if (d) paths.push(d);
        }
        return paths.map((d, k) => <path key={`${sr.group}-${k}`} d={d} fill="none" stroke={colour(sr.group)} strokeWidth={1.5} data-group={sr.group} />);
      })}
    </svg>
  );
}

// A docked body keeps its last answer per request across tab switches and remounts (a graph answer can take a minute);
// the floating card asks again on every mount, as in 3.2.0.
const OUTCOMES = new Map<string, CarrierQuantResponse>();
const OUTCOMES_MAX = 8;
export function clearQuantOutcomeCache(): void { OUTCOMES.clear(); }
function remember(key: string, res: CarrierQuantResponse) {
  OUTCOMES.delete(key);
  OUTCOMES.set(key, res);
  while (OUTCOMES.size > OUTCOMES_MAX) OUTCOMES.delete(OUTCOMES.keys().next().value as string);
}

/** What the server's answer depends on besides the body: the datasets, the read rules and quality gates, a refresh. */
export function useQuantEvidenceKey(): string {
  // (Min footprint quality, Spanning and the signal filters subscribed here too: the URL below is read outside the
  // store selector, Codex audit 63 D-19)
  const evidence = useBrowserStore(s => JSON.stringify([s.datasets.map(d => d.id), s.showDuplicateReads, s.showQcFailReads, s.minFootprints,
    (s as { minFpQuality?: unknown }).minFpQuality ?? null, (s as { spanningOnly?: unknown }).spanningOnly ?? null,
    (s as { signalFilters?: unknown }).signalFilters ?? null,
    (s as { refreshGeneration?: number }).refreshGeneration ?? 0]));
  // Confirmed workspace read settings (quality filters, legacy-layer inference, read-end cutoff), incl. changes from
  // another window (3.1.5 readSettingsJoin).
  const workspaceKey = useWorkspaceSettingsKey();
  // The read filters an analysis request carries (signalFilterUrl decorates /api/ URLs only: '/' would carry none).
  return JSON.stringify([evidence, workspaceKey, signalFilterUrl(readPolicyUrl('/api/graph/quantify'))]);
}

export interface CarrierQuantBodyProps {
  /** Test id prefix: 'graph-quant' (graph insertions, as 3.2.0) or 'variant-quant'. */
  prefix: string;
  /** The title (given the current answer, or null before it). */
  title: (res: CarrierQuantResponse | null) => string;
  /** The request's full identity ('' : nothing to ask). */
  requestKey: string;
  load: (signal: AbortSignal) => Promise<CarrierQuantResponse>;
  settings: CarrierQuantSettings;
  set: (patch: Partial<CarrierQuantSettings>) => void;
  spec: QuantSpec;
  updateSpec: (patch: Partial<QuantSpec>) => void;
  parts: readonly string[];
  comparisons: ReadonlyArray<{ value: string; label: string; disabled?: string | null }>;
  /** Graph insertions: the native-read rule's options; variants: the lens caps. */
  optionSet: 'graph' | 'variant';
  spanning: boolean;
  onClose: () => void;
  /** Carrier actions under the chart (graph: select / keep only / split by carrier). */
  actions?: (res: CarrierQuantResponse | null, setMessage: (m: string | null) => void, setError: (m: string | null) => void, clearOwned: () => void) => ReactNode;
  /** Extra lines under the header (a variant's part note). */
  notice?: ReactNode;
  docked: boolean;
  width: number;
  what?: string;
}

export function CarrierQuantBody(p: CarrierQuantBodyProps) {
  const { prefix, settings, spec, set, updateSpec, requestKey: key, spanning } = p;
  const dark = useBrowserStore(s => s.darkMode);
  // The answer (or failure) of one request, tagged with that request's full identity (`key`): only the current
  // request's outcome is shown.
  const [outcome, setOutcome] = useState<{ key: string; res: CarrierQuantResponse | null; error: string | null } | null>(
    () => (p.docked && key && OUTCOMES.has(key) ? { key, res: OUTCOMES.get(key)!, error: null } : null));
  const [actionError, setActionError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [picked, setPicked] = useState<{ measure: string; group: string } | null>(null);
  const [profileMeasure, setProfileMeasure] = useState('layer:fire');
  const [showOptions, setShowOptions] = useState(false);
  const cached = p.docked && key && OUTCOMES.has(key) ? { key, res: OUTCOMES.get(key)!, error: null } : null;
  const current = outcome && outcome.key === key ? outcome : cached;
  const res = current?.res ?? null;
  const error = current?.error ?? actionError;
  const loading = !!key && !current;
  const ctrl = useRef<AbortController | null>(null);
  const fetchRef = useRef(p.load);
  fetchRef.current = p.load;

  useEffect(() => {
    if (!key) return;
    if (p.docked && OUTCOMES.has(key)) return;
    ctrl.current?.abort();
    const c = new AbortController();
    ctrl.current = c;
    const asked = key;
    setActionError(null);
    fetchRef.current(c.signal)
      .then(r => { if (!c.signal.aborted) { if (p.docked) remember(asked, r); setOutcome({ key: asked, res: r, error: null }); } })
      .catch(e => { if (!c.signal.aborted) setOutcome({ key: asked, res: null, error: e?.message ?? String(e) }); });
    return () => c.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  const result = useMemo(() => (res && spec ? graphQuantResult(res, spec) : null), [res, spec]);
  // The link back owns its filter: closing the body or picking again puts back exactly what was there before it
  // (a menu "Keep only carriers" set earlier stays).
  const owned = useRef<{ snap: FilterSnapshot; label: string } | null>(null);
  const releaseOwned = () => { if (owned.current) { restoreFilters(owned.current.snap, owned.current.label); owned.current = null; } };
  useEffect(() => () => releaseOwned(), []);
  const layerMeasures = (res?.measures ?? []).filter(m => m.id.startsWith('layer:') && m.id !== 'layer:m6a');
  const pm = layerMeasures.some(m => m.id === profileMeasure) ? profileMeasure : layerMeasures[0]?.id;
  const counts = res?.counts;
  const width = p.width;

  const pick = (measure: string, group: string) => {
    if (!res || !result) return;
    if (picked?.measure === measure && picked.group === group) { releaseOwned(); setPicked(null); return; }
    const g = res.groups.find(x => x.id === group);
    const m = res.measures.find(x => x.id === measure);
    if (!g || !m) return;
    const data = { units: new Map(Object.entries(res.data[measure]?.units ?? {}).map(([k, v]) => [k, v as unknown as UnitSums])) };
    const byDs = cellReads(data, m.kind, g, res.assignments);
    // Units are keyed by analysis id; panels filter by read name.
    const reads: Record<string, Record<string, string[]>> = {};
    for (const [ds, aids] of Object.entries(byDs)) (reads[ds] ??= {})[''] = [...new Set(aids.map(a => res.read_names?.[ds]?.[a] ?? a))];
    const label = `Quantify: ${m.label} · ${g.title}`;
    owned.current = { snap: applyOwnedFilter(reads, label, owned.current?.snap), label };
    setPicked({ measure, group });
  };
  const what = p.what ?? 'insertion';

  const body = (
    <>
      <div className="flex items-start gap-2">
        <div className="flex-1">
          <div className="text-[12px] font-semibold" data-testid={`graph-quant-title`.replace(GQ, prefix)}>{p.title(res)}</div>
          {counts && <div className="text-gray-600 dark:text-gray-300" data-testid={`graph-quant-counts`.replace(GQ, prefix)}>
            {(counts.carrier ?? 0).toLocaleString('en-US')} carriers · {(counts['non-carrier'] ?? 0).toLocaleString('en-US')} non-carriers · {(counts['not covering'] ?? 0).toLocaleString('en-US')} not covering
            {' '}({spanning ? `reads spanning the bound + ${settings.margin} bp each side` : 'reads overlapping the bound'}: the toolbar’s spanning reads checkbox)</div>}
        </div>
        <button type="button" aria-label={p.docked ? 'Close this comparison' : 'Close graph Quantify'} data-testid={`graph-quant-close`.replace(GQ, prefix)}
          onClick={() => { releaseOwned(); p.onClose(); }}>×</button>
      </div>
      <div className="flex flex-wrap items-center gap-1.5" data-testid={`graph-quant-header`.replace(GQ, prefix)}>
        <label className="flex items-center gap-1">in
          <select className={sel} value={settings.part} data-testid={`graph-quant-part`.replace(GQ, prefix)} aria-label="Bound" onChange={e => set({ part: e.target.value })}>
            {p.parts.map(x => <option key={x} value={x}>{PART_LABELS[x] ?? x}</option>)}
          </select></label>
        <label className="flex items-center gap-1">across
          <select className={sel} value={settings.comparison} data-testid={`graph-quant-comparison`.replace(GQ, prefix)} aria-label="Comparison"
            onChange={e => { set({ comparison: e.target.value }); updateSpec({ reference: null }); }}>
            {p.comparisons.map(c => <option key={c.value} value={c.value} disabled={Boolean(c.disabled)} title={c.disabled ?? undefined}>{c.label}</option>)}
          </select></label>
        <button type="button" className="rounded border border-gray-200 px-1.5 py-0.5 dark:border-gray-700" data-testid={`graph-quant-options-toggle`.replace(GQ, prefix)}
          onClick={() => setShowOptions(v => !v)}>{showOptions ? 'Hide options' : 'Options…'}</button>
      </div>
      {p.notice}
      <div className="flex flex-wrap items-center gap-1" data-testid={`graph-quant-measures`.replace(GQ, prefix)}>
        {GRAPH_MEASURES.map(m => {
          const on = settings.measures.includes(m);
          return <button key={m} type="button" data-testid={`graph-quant-measure-${m}`.replace(GQ, prefix)} aria-pressed={on}
            className={`rounded border px-1.5 py-0.5 ${on ? 'border-cyan-500 bg-cyan-50 text-cyan-900 dark:bg-cyan-950/50 dark:text-cyan-100' : 'border-gray-200 text-gray-600 dark:border-gray-700 dark:text-gray-300'}`}
            title={m === 'graph:opening' ? `Share of reads with an accessibility or FIRE call of at least ${settings.opening_bp} bp overlapping the bound` : undefined}
            onClick={() => { const next = on ? settings.measures.filter(x => x !== m) : [...settings.measures, m]; if (next.length) set({ measures: next }); }}>
            {m === 'graph:opening' ? `Opening ≥ ${settings.opening_bp} bp` : MEASURE_LABELS[m]}</button>;
        })}
      </div>
      {showOptions && <div className="flex flex-wrap gap-2 rounded bg-gray-50 p-1.5 dark:bg-gray-800" data-testid={`graph-quant-options`.replace(GQ, prefix)}>
        <NumberField prefix={prefix} label="Flank bp" k="flank" s={settings} set={set} title="Shared sequence each side (site, flanks, the flank baseline)" />
        <NumberField prefix={prefix} label="Junction ± bp" k="junction" s={settings} set={set} title="Non-carriers (and native reads) are measured at the junction ± this" />
        <NumberField prefix={prefix} label="Span margin bp" k="margin" s={settings} set={set} title="With spanning reads on: reads must reach this far past the bound" />
        <NumberField prefix={prefix} label="Opening ≥ bp" k="opening_bp" s={settings} set={set} />
        {p.optionSet === 'graph' ? <>
          <NumberField prefix={prefix} label="Native allele share" k="min_allele_fraction" s={settings} set={set} step={0.05} title="Native reads: an insertion or clip of at least this share of the allele" />
          <NumberField prefix={prefix} label="Native window bp" k="native_window" s={settings} set={set} title="… within this many bp of the boundary" />
          <NumberField prefix={prefix} label="Native partial ≥ bp" k="native_partial_bp" s={settings} set={set} title="A shorter insertion or clip there: the read is not judged" />
          <label className="flex items-center gap-1" title="Native reads aligned across the boundary with no insertion are non-carriers">
            <input type="checkbox" data-testid={`graph-quant-opt-native_non_carriers`.replace(GQ, prefix)} checked={settings.native_non_carriers} onChange={e => set({ native_non_carriers: e.target.checked })} />Native reads as non-carriers</label>
        </> : <>
          <NumberField prefix={prefix} label="Carriers read ≤" k="max_carriers" s={settings} set={set} title="The insertion lens reads at most this many carriers per dataset (an even sample above it; the notes say so)" />
          <NumberField prefix={prefix} label="Non-carriers read ≤" k="max_reference" s={settings} set={set} title="… and at most this many non-carriers" />
        </>}
        <NumberField prefix={prefix} label="Interior bins" k="interior_bins" s={settings} set={set} />
        <NumberField prefix={prefix} label="Flank bins" k="flank_bins" s={settings} set={set} />
      </div>}
      {loading && <div className="text-gray-500" data-testid={`graph-quant-loading`.replace(GQ, prefix)}>Judging reads at this {what}…</div>}
      {error && <div className="text-amber-800 dark:text-amber-200" data-testid={`graph-quant-error`.replace(GQ, prefix)}>{error}</div>}
      {(res?.notes ?? []).map((n, i) => <div key={i} className="rounded bg-stone-100 p-1 dark:bg-stone-800" data-testid={`graph-quant-note`.replace(GQ, prefix)}>{n}</div>)}
      {res && result && result.groups.length > 0 && (
        <QuantResultView result={result} spec={spec} width={width - 20} dark={dark} filename={`${prefix}-${res.feature.contig}-${res.feature.position}`}
          measuresText={res.header.join(' · ')} onDisplay={patch => updateSpec(patch)} selected={picked} onPick={pick} />
      )}
      {res && result && pm && <div className="flex flex-col gap-1" data-testid={`graph-quant-profile-block`.replace(GQ, prefix)}>
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="font-semibold">Along the {what}</span>
          <select className={sel} value={pm} aria-label="Profile measure" data-testid={`graph-quant-profile-measure`.replace(GQ, prefix)} onChange={e => setProfileMeasure(e.target.value)}>
            {layerMeasures.map(m => <option key={m.id} value={m.id}>{m.label}</option>)}
          </select>
          <span className="ml-1">axis</span>
          {GRAPH_AXES.map(a => <button key={a} type="button" data-testid={`graph-quant-axis-${a}`.replace(GQ, prefix)} aria-pressed={settings.axis === a}
            className={`rounded border px-1.5 py-0.5 ${settings.axis === a ? 'border-cyan-500 bg-cyan-50 dark:bg-cyan-950/50' : 'border-gray-200 dark:border-gray-700'}`}
            title={a === 'scaled' ? 'Each carrier allele scaled to 0–1 (alleles of different lengths line up)' : 'True bp from the left breakpoint (up to the longest allele)'}
            onClick={() => set({ axis: a })}>{a === 'scaled' ? 'Scaled interior' : 'True bp'}</button>)}
        </div>
        <ProfileChart res={res} result={result} measure={pm} width={width - 20} dark={dark} prefix={prefix} what={what} />
      </div>}
      {p.actions?.(res, setMessage, setActionError, () => { owned.current = null; setPicked(null); })}
      {message && <div className="text-gray-600 dark:text-gray-300" data-testid={`graph-quant-message`.replace(GQ, prefix)}>{message}</div>}
      <span hidden data-testid={`graph-quant-cells`.replace(GQ, prefix)} data-cells={result ? JSON.stringify(result.cells.map(c => [c.measure, c.group, c.value, c.lo, c.hi, c.n])) : '[]'} />
    </>
  );
  const state = loading ? 'loading' : error ? 'error' : result ? 'ready' : 'idle';
  if (p.docked) {
    return (
      <section role="region" aria-label={p.title(res)} data-testid={`graph-quant-card`.replace(GQ, prefix)} data-docked="true" data-state={state} data-feature={res?.feature.id ?? ''}
        className="flex flex-col gap-1.5 rounded border border-amber-300 bg-white p-2 text-[11px] text-slate-800 dark:border-amber-800 dark:bg-slate-900 dark:text-slate-100">
        {body}
      </section>
    );
  }
  return createPortal(
    <div data-testid={`graph-quant-card`.replace(GQ, prefix)} data-state={state} data-feature={res?.feature.id ?? ''}
      className="fixed bottom-3 right-3 z-[90] flex max-h-[80vh] flex-col gap-1.5 overflow-auto rounded-md border border-amber-300 bg-white p-2 text-[11px] text-slate-800 shadow-xl dark:border-amber-800 dark:bg-slate-900 dark:text-slate-100"
      style={{ width }}>
      {body}
    </div>,
    document.body,
  );
}

const GRAPH_COMPARISON_OPTIONS = GRAPH_COMPARISONS.map(c => ({ value: c, label: COMPARISON_LABELS[c] }));

/** The graph insertion's body (the graph Quantify card of 3.2.0, same options and test ids), on either host. */
function GraphQuantBody({ docked, width }: { docked: boolean; width: number }) {
  const open = useBrowserStore(s => s.graphQuant?.open ?? null);
  const settings = useBrowserStore(s => s.graphQuant?.settings);
  const spec = useBrowserStore(s => s.graphQuant?.spec);
  const spanning = useBrowserStore(s => s.spanningOnly);
  const set = useBrowserStore(s => s.setGraphQuantSettings);
  const updateSpec = useBrowserStore(s => s.updateGraphQuantSpec);
  const close = useBrowserStore(s => s.openGraphQuant);
  const evidenceKey = useQuantEvidenceKey();
  // (the displayed cohort: a hidden read or a Keep-only subset changes the answer, Codex audit 63 G4 #4)
  useReadCohortRevision();
  const cohort = JSON.stringify(open ? graphCohort(open.ref.contig) : null);
  const key = open && settings ? JSON.stringify([open.ref.registrationId, open.ref.revisions, open.ref.target, open.ref.contig, open.ref.position,
    open.ref.id ?? null, settings, spanning, evidenceKey, cohort]) : '';
  if (!open || !settings || !spec) return null;
  const load = (signal: AbortSignal) => fetchGraphQuant(open.ref, { options: requestOptions(settings, spanning), measures: settings.measures,
    comparison: settings.comparison }, signal).then(r => r as unknown as CarrierQuantResponse);
  const title = (res: CarrierQuantResponse | null) => `Quantify · ${res ? featureLabel({ ...open.ref, bp: res.feature.bp }, res.feature.zygosity) : open.label}`;
  return (
    <CarrierQuantBody prefix="graph-quant" title={title} requestKey={key} load={load} settings={settings as CarrierQuantSettings}
      set={patch => set(patch as Partial<GraphQuantSettings>)} spec={spec} updateSpec={updateSpec} parts={GRAPH_PARTS} comparisons={GRAPH_COMPARISON_OPTIONS}
      optionSet="graph" spanning={spanning} onClose={() => close(null)} docked={docked} width={width}
      actions={(res, setMessage, setError, clearOwned) => (
        <div className="flex flex-wrap gap-2 border-t border-gray-100 pt-1 dark:border-gray-800">
          {(['select', 'select-non', 'filter', 'split'] as const).map(a => (
            <button key={a} type="button" className="underline" data-testid={`graph-quant-action-${a}`}
              onClick={() => { setMessage(null); void import('../../variants/genotypeActions').then(m => m.graphCarrierAction(a, { ...open.ref, ...(res ? { id: res.feature.id, bp: res.feature.bp } : {}) })).then(setMessage, e => setError(e?.message ?? String(e))); }}>
              {a === 'select' ? 'Select carriers' : a === 'select-non' ? 'Select non-carriers' : a === 'filter' ? 'Keep only carriers' : 'Split by carrier'}</button>
          ))}
          <button type="button" className="underline" data-testid="graph-quant-action-clear" onClick={() => { clearOwned(); clearCarrierFilter(); }}>Clear carrier filter</button>
        </div>
      )} />
  );
}

/** The 3.2.0 floating card (bottom right, over the reads): the classic layout's host (`?variants_classic=1`). */
export function GraphQuantCard() {
  return <GraphQuantBody docked={false} width={Math.min(560, window.innerWidth - 24)} />;
}

/** The docked host: Variants › Compare (its width is the panel's). */
export function GraphQuantDocked() {
  const [ref, width] = useElementWidth(320, 560);
  return <div ref={ref} className="min-w-0"><GraphQuantBody docked width={Math.max(320, width)} /></div>;
}
