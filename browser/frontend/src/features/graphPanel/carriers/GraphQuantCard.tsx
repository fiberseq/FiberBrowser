/**
 * Quantify a graph insertion (3.2 graph-panel interactions): the floating card at the bottom right, opened from the
 * insertion's menu or the inspector. The server resolves the insertion on every path and gives per-read units and
 * carrier groups (carriers × dataset by default); the table is the window-quant engine's (computeQuant, the same as
 * the Python twin's), drawn by QuantResultView. A bar or row keeps only its reads in every panel of its dataset (the
 * link back); the profile along the feature uses the scaled (0–1) or true-bp axis.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useBrowserStore } from '../../../stores/browserStore';
import { useConfirmedReadSettings } from '../../../hooks/useReadSettingsSync';
import { computeQuant, cellReads, type QuantResult } from '../../windowQuant/engine';
import { QuantResultView } from '../../windowQuant/QuantResultView';
import type { UnitSums } from '../../windowQuant/windowMaths';
import { fetchGraphQuant, graphCohort, type GraphQuantResponse } from './api';
import { applyOwnedFilter, clearCarrierFilter, featureLabel, restoreFilters, runCarrierAction, type FilterSnapshot } from './actions';
import { useReadActionsStore } from '../../../stores/readActionsStore';
import { signalFilterUrl } from '../../../utils/signalFilters';
import { readPolicyUrl } from '../../../utils/readPolicyParams';
import { GRAPH_AXES, GRAPH_COMPARISONS, GRAPH_MEASURES, GRAPH_PARTS, requestOptions, type GraphQuantSettings } from './store';

const MEASURE_LABELS: Record<string, string> = { 'graph:opening': 'Opening', 'layer:fire': 'Accessibility', 'layer:nuc': 'Nuc',
  'layer:tf': 'TF', 'layer:m6a': 'm6A', 'size:band': 'Size band' };
const PART_LABELS: Record<string, string> = { interior: 'interior (non-carriers: junction)', site: 'interior + flanks', junction: 'breakpoints ± N', flanks: 'flanks only' };
const COMPARISON_LABELS: Record<string, string> = { 'carriers-datasets': 'carriers × dataset', carriers: 'carriers vs non-carriers',
  'haplotype-datasets': 'haplotype × dataset', datasets: 'datasets' };
const sel = 'input-tool min-h-0 py-0.5 text-[11px]';

export function graphQuantResult(res: GraphQuantResponse, spec: ReturnType<typeof useBrowserStore.getState>['graphQuant']['spec']): QuantResult {
  const measures = res.measures.map(def => ({ def: { ...def, available: true as const },
    data: { units: new Map(Object.entries(res.data[def.id]?.units ?? {}).map(([k, v]) => [k, v as unknown as UnitSums])) } }));
  // The mean only on graph bounds (groups are measured on bounds of different lengths); no test without a comparison.
  const s = { ...spec, stat: 'mean' as const, ...(res.noComparison ? { test: 'off' as const } : {}) };
  return computeQuant({ spec: s, measures, groups: res.groups, assignments: res.assignments, boundsBp: res.boundsBp, seed: s.bootSeed ?? s.seed });
}

function NumberField({ label, k, s, set, step = 1, title }: { label: string; k: keyof GraphQuantSettings; s: GraphQuantSettings;
  set: (p: Partial<GraphQuantSettings>) => void; step?: number; title?: string }) {
  return (
    <label className="flex items-center gap-1" title={title}>{label}
      <input type="number" step={step} className={`${sel} w-16`} data-testid={`graph-quant-opt-${String(k)}`} value={s[k] as number}
        onChange={e => { const v = Number(e.target.value); if (Number.isFinite(v)) set({ [k]: v } as Partial<GraphQuantSettings>); }} />
    </label>
  );
}

function ProfileChart({ res, result, measure, width, dark }: { res: GraphQuantResponse; result: QuantResult; measure: string; width: number; dark: boolean }) {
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
    <svg width={W} height={H} data-testid="graph-quant-profile" data-axis={p.axis} data-bins={n} role="img"
      aria-label={`Profile along the insertion: ${axisWord}`} className="text-gray-500">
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

export function GraphQuantCard() {
  const open = useBrowserStore(s => s.graphQuant?.open ?? null);
  const settings = useBrowserStore(s => s.graphQuant?.settings);
  const spec = useBrowserStore(s => s.graphQuant?.spec);
  const spanning = useBrowserStore(s => s.spanningOnly);
  const dark = useBrowserStore(s => s.darkMode);
  const set = useBrowserStore(s => s.setGraphQuantSettings);
  const updateSpec = useBrowserStore(s => s.updateGraphQuantSpec);
  const close = useBrowserStore(s => s.openGraphQuant);
  // The answer (or failure) of one request, tagged with that request's full identity (`key`: the insertion ref with its
  // graph revisions and node digest, the settings, the read rules): only the current request's outcome is shown.
  const [outcome, setOutcome] = useState<{ key: string; res: GraphQuantResponse | null; error: string | null } | null>(null);
  // An action's failure (Select carriers, …), apart from the table's request.
  const [actionError, setActionError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [picked, setPicked] = useState<{ measure: string; group: string } | null>(null);
  const [profileMeasure, setProfileMeasure] = useState('layer:fire');
  const [showOptions, setShowOptions] = useState(false);
  // What the server's answer depends on besides the card: the datasets, the read rules and quality gates, a refresh.
  const evidence = useBrowserStore(s => JSON.stringify([s.datasets.map(d => d.id), s.showDuplicateReads, s.showQcFailReads, s.minFootprints,
    (s as { activeQualityFilters?: unknown }).activeQualityFilters ?? null, (s as { refreshGeneration?: number }).refreshGeneration ?? 0]));
  // The read settings (legacy layers, read ends) once the server has confirmed them, as the graph's rows wait for.
  const readSettingsKey = useConfirmedReadSettings(s => JSON.stringify([s.legacy, s.readEnd, s.revision]));
  // (the reads hidden with Hide read: part of the request, so of the key; merge audit 63 Codex r2 #6)
  useReadActionsStore(st => st.excludedReadIds);
  const cohort = JSON.stringify(open ? graphCohort(open.ref.contig) : null);
  const key = open && settings ? JSON.stringify([open.ref.registrationId, open.ref.revisions, open.ref.target, open.ref.contig, open.ref.position,
    open.ref.id ?? null, settings, spanning, evidence, readSettingsKey, signalFilterUrl(readPolicyUrl('/api/graph/quantify')), cohort]) : '';
  const current = outcome && outcome.key === key ? outcome : null;
  const res = current?.res ?? null;
  const error = current?.error ?? actionError;
  const loading = !!key && !current;
  const ctrl = useRef<AbortController | null>(null);

  useEffect(() => {
    if (!open || !settings) return;
    ctrl.current?.abort();
    const c = new AbortController();
    ctrl.current = c;
    const asked = key;
    setActionError(null);
    fetchGraphQuant(open.ref, { options: requestOptions(settings, spanning), measures: settings.measures, comparison: settings.comparison }, c.signal)
      .then(r => { if (!c.signal.aborted) setOutcome({ key: asked, res: r, error: null }); })
      .catch(e => { if (!c.signal.aborted) setOutcome({ key: asked, res: null, error: e?.message ?? String(e) }); });
    return () => c.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  const result = useMemo(() => (res && spec ? graphQuantResult(res, spec) : null), [res, spec]);
  // The link back owns its filter: closing the card or picking again puts back exactly what was there before it
  // (a menu "Keep only carriers" set earlier stays).
  const owned = useRef<{ snap: FilterSnapshot; label: string } | null>(null);
  const releaseOwned = () => { if (owned.current) { restoreFilters(owned.current.snap, owned.current.label); owned.current = null; } };
  useEffect(() => () => releaseOwned(), []);
  if (!open || !settings || !spec) return null;
  const layerMeasures = (res?.measures ?? []).filter(m => m.id.startsWith('layer:') && m.id !== 'layer:m6a');
  const pm = layerMeasures.some(m => m.id === profileMeasure) ? profileMeasure : layerMeasures[0]?.id;
  const counts = res?.counts;
  const label = res ? featureLabel({ ...open.ref, bp: res.feature.bp }, res.feature.zygosity) : open.label;
  const width = Math.min(560, window.innerWidth - 24);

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

  return createPortal(
    <div data-testid="graph-quant-card" data-state={loading ? 'loading' : error ? 'error' : result ? 'ready' : 'idle'} data-feature={res?.feature.id ?? ''}
      className="fixed bottom-3 right-3 z-[90] flex max-h-[80vh] flex-col gap-1.5 overflow-auto rounded-md border border-amber-300 bg-white p-2 text-[11px] text-slate-800 shadow-xl dark:border-amber-800 dark:bg-slate-900 dark:text-slate-100"
      style={{ width }}>
      <div className="flex items-start gap-2">
        <div className="flex-1">
          <div className="text-[12px] font-semibold" data-testid="graph-quant-title">Quantify · {label}</div>
          {counts && <div className="text-gray-600 dark:text-gray-300" data-testid="graph-quant-counts">
            {counts.carrier.toLocaleString('en-US')} carriers · {counts['non-carrier'].toLocaleString('en-US')} non-carriers · {counts['not covering'].toLocaleString('en-US')} not covering
            {' '}({spanning ? `reads spanning the bound + ${settings.margin} bp each side` : 'reads overlapping the bound'}: the toolbar’s spanning reads checkbox)</div>}
        </div>
        <button type="button" aria-label="Close graph Quantify" data-testid="graph-quant-close" onClick={() => { releaseOwned(); close(null); }}>×</button>
      </div>
      <div className="flex flex-wrap items-center gap-1.5" data-testid="graph-quant-header">
        <label className="flex items-center gap-1">in
          <select className={sel} value={settings.part} data-testid="graph-quant-part" aria-label="Bound" onChange={e => set({ part: e.target.value as GraphQuantSettings['part'] })}>
            {GRAPH_PARTS.map(p => <option key={p} value={p}>{PART_LABELS[p]}</option>)}
          </select></label>
        <label className="flex items-center gap-1">across
          <select className={sel} value={settings.comparison} data-testid="graph-quant-comparison" aria-label="Comparison"
            onChange={e => { set({ comparison: e.target.value as GraphQuantSettings['comparison'] }); updateSpec({ reference: null }); }}>
            {GRAPH_COMPARISONS.map(c => <option key={c} value={c}>{COMPARISON_LABELS[c]}</option>)}
          </select></label>
        <button type="button" className="rounded border border-gray-200 px-1.5 py-0.5 dark:border-gray-700" data-testid="graph-quant-options-toggle"
          onClick={() => setShowOptions(v => !v)}>{showOptions ? 'Hide options' : 'Options…'}</button>
      </div>
      <div className="flex flex-wrap items-center gap-1" data-testid="graph-quant-measures">
        {GRAPH_MEASURES.map(m => {
          const on = settings.measures.includes(m);
          return <button key={m} type="button" data-testid={`graph-quant-measure-${m}`} aria-pressed={on}
            className={`rounded border px-1.5 py-0.5 ${on ? 'border-cyan-500 bg-cyan-50 text-cyan-900 dark:bg-cyan-950/50 dark:text-cyan-100' : 'border-gray-200 text-gray-600 dark:border-gray-700 dark:text-gray-300'}`}
            title={m === 'graph:opening' ? `Share of reads with an accessibility or FIRE call of at least ${settings.opening_bp} bp overlapping the bound` : undefined}
            onClick={() => { const next = on ? settings.measures.filter(x => x !== m) : [...settings.measures, m]; if (next.length) set({ measures: next }); }}>
            {m === 'graph:opening' ? `Opening ≥ ${settings.opening_bp} bp` : MEASURE_LABELS[m]}</button>;
        })}
      </div>
      {showOptions && <div className="flex flex-wrap gap-2 rounded bg-gray-50 p-1.5 dark:bg-gray-800" data-testid="graph-quant-options">
        <NumberField label="Flank bp" k="flank" s={settings} set={set} title="Shared sequence each side (site, flanks, the flank baseline)" />
        <NumberField label="Junction ± bp" k="junction" s={settings} set={set} title="Non-carriers (and native reads) are measured at the junction ± this" />
        <NumberField label="Span margin bp" k="margin" s={settings} set={set} title="With spanning reads on: reads must reach this far past the bound" />
        <NumberField label="Opening ≥ bp" k="opening_bp" s={settings} set={set} />
        <NumberField label="Native allele share" k="min_allele_fraction" s={settings} set={set} step={0.05} title="Native reads: an insertion or clip of at least this share of the allele" />
        <NumberField label="Native window bp" k="native_window" s={settings} set={set} title="… within this many bp of the boundary" />
        <NumberField label="Native partial ≥ bp" k="native_partial_bp" s={settings} set={set} title="A shorter insertion or clip there: the read is not judged" />
        <label className="flex items-center gap-1" title="Native reads aligned across the boundary with no insertion are non-carriers">
          <input type="checkbox" data-testid="graph-quant-opt-native_non_carriers" checked={settings.native_non_carriers} onChange={e => set({ native_non_carriers: e.target.checked })} />Native reads as non-carriers</label>
        <NumberField label="Interior bins" k="interior_bins" s={settings} set={set} />
        <NumberField label="Flank bins" k="flank_bins" s={settings} set={set} />
      </div>}
      {loading && <div className="text-gray-500" data-testid="graph-quant-loading">Judging reads at this insertion…</div>}
      {error && <div className="text-amber-800 dark:text-amber-200" data-testid="graph-quant-error">{error}</div>}
      {(res?.notes ?? []).map((n, i) => <div key={i} className="rounded bg-stone-100 p-1 dark:bg-stone-800" data-testid="graph-quant-note">{n}</div>)}
      {res && result && result.groups.length > 0 && (
        <QuantResultView result={result} spec={spec} width={width - 20} dark={dark} filename={`graph-quant-${res.feature.contig}-${res.feature.position}`}
          measuresText={res.header.join(' · ')} onDisplay={patch => updateSpec(patch)} selected={picked} onPick={pick} />
      )}
      {res && result && pm && <div className="flex flex-col gap-1" data-testid="graph-quant-profile-block">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="font-semibold">Along the insertion</span>
          <select className={sel} value={pm} aria-label="Profile measure" data-testid="graph-quant-profile-measure" onChange={e => setProfileMeasure(e.target.value)}>
            {layerMeasures.map(m => <option key={m.id} value={m.id}>{m.label}</option>)}
          </select>
          <span className="ml-1">axis</span>
          {GRAPH_AXES.map(a => <button key={a} type="button" data-testid={`graph-quant-axis-${a}`} aria-pressed={settings.axis === a}
            className={`rounded border px-1.5 py-0.5 ${settings.axis === a ? 'border-cyan-500 bg-cyan-50 dark:bg-cyan-950/50' : 'border-gray-200 dark:border-gray-700'}`}
            title={a === 'scaled' ? 'Each carrier allele scaled to 0–1 (alleles of different lengths line up)' : 'True bp from the left breakpoint (up to the longest allele)'}
            onClick={() => set({ axis: a })}>{a === 'scaled' ? 'Scaled interior' : 'True bp'}</button>)}
        </div>
        <ProfileChart res={res} result={result} measure={pm} width={width - 20} dark={dark} />
      </div>}
      <div className="flex flex-wrap gap-2 border-t border-gray-100 pt-1 dark:border-gray-800">
        {(['select', 'select-non', 'filter', 'split'] as const).map(a => (
          <button key={a} type="button" className="underline" data-testid={`graph-quant-action-${a}`}
            onClick={() => { setMessage(null); void runCarrierAction(a, { ...open.ref, ...(res ? { id: res.feature.id, bp: res.feature.bp } : {}) }).then(setMessage, e => setActionError(e?.message ?? String(e))); }}>
            {a === 'select' ? 'Select carriers' : a === 'select-non' ? 'Select non-carriers' : a === 'filter' ? 'Keep only carriers' : 'Split by carrier'}</button>
        ))}
        <button type="button" className="underline" data-testid="graph-quant-action-clear" onClick={() => { owned.current = null; clearCarrierFilter(); setPicked(null); }}>Clear carrier filter</button>
      </div>
      {message && <div className="text-gray-600 dark:text-gray-300" data-testid="graph-quant-message">{message}</div>}
      <span hidden data-testid="graph-quant-cells" data-cells={result ? JSON.stringify(result.cells.map(c => [c.measure, c.group, c.value, c.lo, c.hi, c.n])) : '[]'} />
    </div>,
    document.body,
  );
}
