/**
 * The feature hub's Combinations tab: the class selection quantified, datasets side by side.
 *
 * - each combination of the selected classes (present/absent), per dataset: reads and share of the reads callable
 *   for every class there; with a regularity geometry among the classes (or always, per the options), the shares
 *   also m6A/kb density matched (FiberHMM's rule for geometry shares);
 * - each class's prevalence per dataset (members of the reads with a call for it);
 * - pairwise association of the classes: the hub's M1 runs (FiberHMM's co-occurrence statistics), matrix here, the
 *   full runs in the Associate tab;
 * - a class that doesn't apply in a dataset is shown as not available there, never dropped, with its real reason named
 *   for what it is (`unavailable.ts`: a footprint class of another dataset's run; a SNP not called or not scanned
 *   there; ...); reads not callable for a class are "not covered", never counted as absent.
 *
 * The counts are the ones Cluster into combinations gives the read panels (the same states, the same patterns).
 */
import { assocHiddenKey, assocHiddenReads } from '../hub/assocHidden';
import { useEffect, useMemo, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { getFeatureStates, stateRefBody, spanningView, variantStatesPolicyKey } from '../../api/features';
import { useConsensusViewStore } from '../../stores/consensusViewStore';
import { selectionMembershipKey, selectionSettingsKey } from '../windowQuant/selectionSource';
import { fetchClusterMolecules } from '../../api/clustering';
import { AnalysisButton } from '../../components/controls/shared/AnalysisControls';
import { downloadTextFile, formatTsv } from '../../utils/analysisExport';
import { sameChrom } from '../../utils/chromAliases';
import { featureHere, featureKey } from '../../stores/featureStore';
import { useAssocJob } from '../hub/assocJob';
import { fmt, fmtP } from '../hub/AssocResults';
import {
  classColumns, comboStats, foldStates, hubEntryFor, kCapMessage, selectionText, wantsDensityMatch, CLASS_SELECT_DEFAULTS,
  type ComboStats,
} from './model';
import { clusterClasses, filterExactCombination, providerSetsNow, removeClasses } from './actions';
import { unavailableReason } from './unavailable';
import { pairMatrix, pairRequests, runPairRequests, classWindow, pairViewKey } from './pairwise';
import { explicitReadFilterQuery } from '../../utils/signalFilters';
import { allReadPanels, withoutHiddenReads } from '../windowQuant/selectionSource';
import { useReadActionsStore } from '../../stores/readActionsStore';

const pct = (v: number | null | undefined, d = 1) => (v == null || !Number.isFinite(v) ? '—' : `${(100 * v).toFixed(d)}%`);

/** `pairs` false: the pairwise table is left out (the full-window hub draws the pair matrix card below instead). */
export function CombosTab({ onAssociate, pairs = true }: { onAssociate?: () => void; pairs?: boolean }) {
  const { selected, chrom, datasets, params, runs } = useBrowserStore(useShallow(s => ({ selected: s.selectedFeatures, chrom: s.chrom,
    datasets: s.datasets, params: s.classSelectParams ?? CLASS_SELECT_DEFAULTS, runs: s.featureHub.assocRuns })));
  const refs = useMemo(() => selected.filter(f => featureHere(f, chrom, sameChrom)), [selected, chrom]);
  const elsewhere = useMemo(() => {
    const here = new Set(refs.map(featureKey));
    return classColumns(selected.filter(r => !here.has(featureKey(r))));
  }, [selected, refs]);
  const columns = useMemo(() => classColumns(refs), [refs]);
  const [stats, setStats] = useState<ComboStats | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [pairBusy, setPairBusy] = useState<string | null>(null);
  const job = useAssocJob(s => s.job);
  const names = useMemo(() => Object.fromEntries(datasets.map(d => [d.id, d.label || d.id])), [datasets]);
  const refKey = refs.map(featureKey).join('\n');
  const densityOn = wantsDensityMatch(columns, params.densityMatch, datasets.length);
  // The read filters and read settings the states are answered under (3.1.3): a change asks again.
  const settingsKey = useBrowserStore(s => selectionSettingsKey(s));
  // Hide read / show again: the counts are read again (merge audit 63 Codex r1 #5).
  const excluded = useReadActionsStore(st => st.excludedReadIds);
  // The refs as the providers get them (an edited state hit keeping its id) and the class runs' membership revision
  // (Codex r2 #8), as the selection's states identity.
  const stateRefKey = useMemo(() => JSON.stringify(refs.map(f => stateRefBody(f))), [refs]);
  const membershipKey = useConsensusViewStore(cv => selectionMembershipKey(cv));

  useEffect(() => {
    if (!refs.length) { setStats(null); setError(''); return; }
    let alive = true;
    // Counts read under other inputs (read filters, classes) are never shown or exported while the new ones load.
    setStats(null); setLoading(true); setError('');
    const timer = setTimeout(() => {
      void (async () => {
        try {
          // Without the reads hidden with Hide read (audit 63 C-15; merge audit 63 Codex r1 #5).
          const raw = withoutHiddenReads(await getFeatureStates(refs), allReadPanels());
          const folded = foldStates(raw, refs, columns);
          const order = datasets.map(d => d.id).filter(id => folded.by_dataset[id]);
          const ds = [...order, ...Object.keys(folded.by_dataset).filter(id => !order.includes(id))];
          let density: Record<string, Record<string, number | null>> | null = null;
          if (densityOn && ds.length > 1) {
            // m6A per kb of each read inside the classes' span (the cluster map's molecule summaries).
            const [, lo, hi] = classWindow(columns, chrom);
            const assignments = Object.fromEntries(ds.map(id => [id, Object.fromEntries(Object.keys(folded.by_dataset[id] ?? {}).map(r => [r, 0]))]));
            try {
              const res = await fetchClusterMolecules(chrom, lo, hi, ds, false, { clusterAssignments: assignments });
              density = Object.fromEntries(ds.map(id => [id, Object.fromEntries(Object.entries(res.molecules[id] ?? {}).map(([r, m]) => [r, m.m6a_per_kb]))]));
            } catch { density = {}; }
          }
          if (!alive) return;
          setStats(comboStats(folded, columns.map(c => c.short), ds, density, { bins: params.densityBins, minPerBin: params.densityMinPerBin }));
        } catch (e) {
          if (alive) setError(String((e as Error).message ?? e).replace(/^API error \d+: /, ''));
        } finally {
          if (alive) setLoading(false);
        }
      })();
    }, 200);
    return () => { alive = false; clearTimeout(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refKey, chrom, densityOn, params.densityBins, params.densityMinPerBin, datasets.length, settingsKey, excluded, stateRefKey, membershipKey]);

  const entries = useMemo(() => { const sets = providerSetsNow(); return columns.map(c => hubEntryFor(c, sets)); },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [refKey, chrom]);
  // The read filters shown now: pairwise cells read under others are not shown (merge audit 63 Codex r1 #11).
  const readQuery = useBrowserStore(() => explicitReadFilterQuery());
  const viewKey = useBrowserStore(s => pairViewKey(spanningView(s).view));
  // (the effective variant evidence policy: pairMatrix compares hit definitions under it; Codex 321 r2 #16)
  const policyKey = useBrowserStore(() => variantStatesPolicyKey());
  // (... and the reads hidden with Hide read now: Codex r2 #5)
  const excludedNow = useReadActionsStore(st => st.excludedReadIds);
  const hiddenKey = useBrowserStore(s => assocHiddenKey(assocHiddenReads(s)));
  const matrix = useMemo(() => pairMatrix(columns, entries, runs, readQuery, viewKey, hiddenKey),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [columns, entries, runs, readQuery, viewKey, policyKey, hiddenKey, excludedNow]);
  const cap = kCapMessage(columns.length, params.maxK);

  if (!refs.length) {
    return <section data-testid="hub-combos" className="space-y-1 text-[11px]">
      <p className="text-ink-secondary" data-testid="hub-combos-empty">No classes selected. Right-click a class in the tracks above the reads (footprint classes, NFR variants,
        regularity geometries) or shift-click it; the selection is quantified here, dataset by dataset.</p>
      {elsewhere.length > 0 && <p className="text-ink-muted">Selected but not available in this view (another chromosome, or not found again in this analysis): {elsewhere.map(c => c.short).join(', ')}.</p>}
    </section>;
  }
  const ds = stats?.datasets ?? [];
  // Why a class has no state in a dataset, named for what it is (never an error: real variation, or a step not run).
  const reasonOf = (c: (typeof columns)[number], d: string) => unavailableReason(c, d, id => datasets.find(x => x.id === id)?.data_type === 'bam_livelift');
  const runPairs = async () => {
    const plan = pairRequests(columns, entries, chrom, ds.length ? ds : datasets.map(d => d.id), params.pairMaxDistance);
    if (!plan.requests.length) { setNotice(`Pairwise association needs two classes the hub lists${plan.missing.length ? ` (not listed: ${plan.missing.join(', ')})` : ''}.`); return; }
    setNotice(plan.missing.length ? `Left out (not listed in the hub for this view): ${plan.missing.join(', ')}.` : '');
    const err = await runPairRequests(plan.requests, (done, total) => setPairBusy(done < total ? `run ${done + 1} of ${total}` : null));
    setPairBusy(null);
    if (err) setNotice(err);
  };
  const exportTsv = () => {
    if (!stats) return;
    const header = ['combination', ...ds.flatMap(d => [`${names[d] ?? d} reads`, `${names[d] ?? d} share`, ...(stats.matched ? [`${names[d] ?? d} share density matched`] : [])])];
    const rows = stats.rows.map(r => [r.label, ...ds.flatMap(d => [r.perDataset[d]?.count ?? 0, r.perDataset[d]?.fraction ?? '', ...(stats.matched ? [r.perDataset[d]?.matched ?? ''] : [])])]);
    downloadTextFile(`# classes: ${selectionText(columns)}\n${formatTsv([header, ...rows])}`, 'class-combinations.tsv');
  };

  return <section data-testid="hub-combos" className="space-y-2 text-[11px]">
    <div className="flex flex-wrap items-center gap-1">
      <span className="font-medium">Classes</span>
      {columns.map(c => <span key={c.key} className="inline-flex items-center gap-1 rounded-full bg-gray-100 px-1.5 dark:bg-white/10" data-testid="hub-combos-class" data-class={c.short}>
        <span className="inline-block h-2 w-2 rounded-sm" style={{ background: c.colour ?? '#64748b' }} />{c.short}
        <button type="button" aria-label={`Remove ${c.short}`} className="text-ink-muted hover:text-ink-primary" onClick={() => removeClasses(c.refs)}>×</button></span>)}
      {elsewhere.length > 0 && <span className="text-ink-muted" title="Selected but not available in this view (another chromosome, or not found again in this analysis)">+{elsewhere.length} not available here</span>}
      <span className="ml-auto flex gap-1">
        <AnalysisButton theme="indigo" variant="soft" data-testid="hub-combos-cluster" disabled={Boolean(cap)} title={cap ?? 'One read group per combination in the read panels (the counts below)'}
          onClick={() => { void clusterClasses().then(o => setNotice(o.error ?? `Clustered into ${o.groups?.length ?? 0} groups.`)); }}>Cluster reads</AnalysisButton>
        <AnalysisButton data-testid="hub-combos-export" disabled={!stats} onClick={exportTsv}>TSV</AnalysisButton>
      </span>
    </div>
    {cap && <p className="text-amber-700 dark:text-amber-300" data-testid="hub-combos-cap">{cap}</p>}
    {(notice || error) && <p role="status" className="text-ink-secondary" data-testid="hub-combos-notice">{notice || error}</p>}
    {loading && !stats && <p className="text-ink-muted">Reading each read's state at the classes…</p>}
    {stats && <>
      <div className="overflow-x-auto">
        <table className="w-full border-collapse tabular-nums" data-testid="hub-combos-table">
          <thead><tr className="border-b border-line text-ink-secondary dark:border-white/10">
            <th className="px-1 text-left font-medium">Combination</th>
            {ds.map(d => <th key={d} className="px-1 text-right font-medium" colSpan={stats.matched ? 3 : 2}>{names[d] ?? d}</th>)}
            <th />
          </tr>
          <tr className="text-[10px] text-ink-muted"><th />
            {ds.map(d => [<th key={`${d}-n`} className="px-1 text-right font-normal">reads</th>, <th key={`${d}-f`} className="px-1 text-right font-normal">share</th>,
              ...(stats.matched ? [<th key={`${d}-m`} className="px-1 text-right font-normal" title="m6A/kb density matched">matched</th>] : [])])}
            <th /></tr></thead>
          <tbody>
            {stats.rows.map(r => <tr key={r.key} className="border-b border-gray-100 dark:border-gray-800" data-testid="hub-combo-row" data-combo={r.label} data-key={r.key}>
              <td className="px-1 font-medium">{r.label}</td>
              {ds.map(d => [
                <td key={`${d}-n`} className="px-1 text-right" data-testid="hub-combo-count" data-dataset={d}>{(r.perDataset[d]?.count ?? 0).toLocaleString()}</td>,
                <td key={`${d}-f`} className="px-1 text-right">{pct(r.perDataset[d]?.fraction)}</td>,
                ...(stats.matched ? [<td key={`${d}-m`} className="px-1 text-right text-ink-secondary">{pct(r.perDataset[d]?.matched)}</td>] : []),
              ])}
              <td className="px-1 text-right"><button type="button" className="text-indigo-700 hover:underline dark:text-indigo-300" data-testid="hub-combo-filter"
                title={`Keep only the reads in ${r.label} (reads not callable for every class are not kept)`}
                onClick={() => { void filterExactCombination(r.key, r.label).then(e => setNotice(e ?? `Filtered to ${r.label}.`)); }}>Filter</button></td>
            </tr>)}
          </tbody>
          <tfoot className="text-ink-muted">
            <tr><td className="px-1">callable for every class</td>{ds.map(d => <td key={d} colSpan={stats.matched ? 3 : 2} className="px-1 text-right" data-testid="hub-combos-callable" data-dataset={d}>{stats.byDataset[d].callable.toLocaleString()}</td>)}<td /></tr>
            <tr><td className="px-1" title="Reads not callable for some class (never counted as absent): Cluster into combinations puts them in its Not covered group">not covered by some class</td>{ds.map(d => <td key={d} colSpan={stats.matched ? 3 : 2} className="px-1 text-right" data-testid="hub-combos-notcovered" data-dataset={d}
              title={`${(stats.byDataset[d].notCovered - stats.byDataset[d].uncalled).toLocaleString()} with a state for some class, ${stats.byDataset[d].uncalled.toLocaleString()} with none`}>{stats.byDataset[d].notCovered.toLocaleString()}</td>)}<td /></tr>
            {stats.matched && <tr><td className="px-1">median m6A/kb (callable)</td>{ds.map(d => <td key={d} colSpan={3} className="px-1 text-right">{fmt(stats.byDataset[d].medianDensity ?? null)}</td>)}<td /></tr>}
          </tfoot>
        </table>
      </div>
      {ds.some(d => stats.byDataset[d].available.some(a => !a)) && <p className="text-ink-muted" data-testid="hub-combos-unavailable">
        Not available: {ds.flatMap(d => columns.filter((_, i) => !stats.byDataset[d].available[i])
          .map(c => `${c.short} in ${names[d] ?? d}: ${reasonOf(c, d).text}`)).join('; ')}. The combinations there leave it out.</p>}
      {stats.matched ? <p className="text-ink-muted" data-testid="hub-combos-matched">{stats.matchNote}</p>
        : densityOn && ds.length > 1 ? <p className="text-ink-muted">Density matching: no m6A densities for these reads.</p> : null}

      <div>
        <div className="font-medium text-ink-secondary">Prevalence per class (members among reads with a call for it)</div>
        <table className="w-full border-collapse tabular-nums" data-testid="hub-combos-prevalence">
          <thead><tr className="text-ink-muted"><th className="px-1 text-left font-normal">Class</th>{ds.map(d => <th key={d} className="px-1 text-right font-normal">{names[d] ?? d}</th>)}</tr></thead>
          <tbody>{columns.map((c, i) => <tr key={c.key} className="border-b border-gray-100 dark:border-gray-800">
            <td className="px-1">{c.short} <span className="text-ink-muted">{c.label !== c.short ? c.label : ''}</span></td>
            {ds.map(d => { const p = stats.byDataset[d].prevalence[i]; const avail = stats.byDataset[d].available[i];
              return <td key={d} className="px-1 text-right" data-testid="hub-combos-prev" data-dataset={d} data-class={c.short}>
                {!avail ? <span className="text-ink-muted" data-reason={reasonOf(c, d).code} title={`Not available: ${reasonOf(c, d).text}`}>{reasonOf(c, d).short}</span>
                  : <>{pct(p.fraction)} <span className="text-ink-muted">({p.members}/{p.evaluated}){p.matched != null ? ` · matched ${pct(p.matched)}` : ''}</span></>}</td>; })}
          </tr>)}</tbody>
        </table>
      </div>
    </>}

    {pairs && columns.length >= 2 && <div className="space-y-1">
      <div className="flex items-center gap-2">
        <span className="font-medium text-ink-secondary">Pairwise association</span>
        <span className="text-ink-muted">M1 co-occurrence (FiberHMM): odds ratio of B present given A present vs absent, same molecules</span>
        <AnalysisButton theme="indigo" variant="soft" className="ml-auto" data-testid="hub-combos-pairs" disabled={Boolean(pairBusy) || (job != null && ['queued', 'running', 'cancelling'].includes(job.status))}
          onClick={() => { void runPairs(); }}>{pairBusy ? `Running (${pairBusy})…` : 'Run pairwise'}</AnalysisButton>
        {onAssociate && <button type="button" className="text-indigo-700 hover:underline dark:text-indigo-300" onClick={onAssociate}>Full runs</button>}
      </div>
      <table className="w-full border-collapse tabular-nums" data-testid="hub-combos-pairs-table">
        <thead><tr className="text-ink-muted"><th className="px-1 text-left font-normal">A × B</th><th className="px-1 text-right font-normal">OR</th>
          <th className="px-1 text-right font-normal">95% CI</th><th className="px-1 text-right font-normal">p</th><th className="px-1 text-right font-normal">q</th>
          <th className="px-1 text-right font-normal">molecules</th><th className="px-1 text-right font-normal" title="share with B among molecules with A present / absent">B | A+ / A−</th></tr></thead>
        <tbody>{matrix.map(c => <tr key={`${c.i}-${c.j}`} className="border-b border-gray-100 dark:border-gray-800" data-testid="hub-combos-pair" data-pair={`${columns[c.i].short}|${columns[c.j].short}`} data-status={c.status}>
          <td className="px-1">{columns[c.i].short} × {columns[c.j].short}</td>
          {c.status === 'ok' || c.status === 'no-contrast' ? <>
            <td className="px-1 text-right">{fmt(c.or ?? null)}</td><td className="px-1 text-right">{c.lo != null && c.hi != null ? `${fmt(c.lo)}–${fmt(c.hi)}` : '—'}</td>
            <td className="px-1 text-right">{fmtP(c.p ?? null)}</td><td className="px-1 text-right">{fmtP(c.q ?? null)}</td>
            <td className="px-1 text-right">{c.n ?? '—'}</td><td className="px-1 text-right">{pct(c.pb1a1, 0)} / {pct(c.pb1a0, 0)}</td>
          </> : <td colSpan={6} className="px-1 text-ink-muted">{c.status === 'pending' ? 'not run yet' : c.note}</td>}
        </tr>)}</tbody>
      </table>
    </div>}
  </section>;
}
