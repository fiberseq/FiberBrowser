/**
 * The selected classes' pairwise association as a matrix (mock 05): each pair's M1 odds ratio (FiberHMM's
 * co-occurrence on the same molecules) and BH q, red above 1 and blue below, from the session's kept pair runs
 * (classSelect/pairwise.ts pairMatrix), with Run all pairs and the pair table beside it. Shown under Combinations and
 * beside the Associate builder in the full-window hub.
 */
import { useReadActionsStore } from '../../stores/readActionsStore';
import { assocHiddenKey, assocHiddenReads } from './assocHidden';
import { useMemo, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { spanningView, variantStatesPolicyKey } from '../../api/features';
import { featureHere } from '../../stores/featureStore';
import { sameChrom } from '../../utils/chromAliases';
import { explicitReadFilterQuery } from '../../utils/signalFilters';
import { AnalysisButton } from '../../components/controls/shared/AnalysisControls';
import { classColumns, hubEntryFor, CLASS_SELECT_DEFAULTS } from '../classSelect/model';
import { providerSetsNow } from '../classSelect/actions';
import { pairMatrix, pairRequests, runPairRequests, type PairCell, pairViewKey } from '../classSelect/pairwise';
import { useAssocJob } from './assocJob';
import { fmt, fmtP } from './AssocResults';

/** Diverging fill for an odds ratio (log scale, capped at 4×), red above 1, blue below; null: none. */
export function orFill(or: number | null | undefined, dark = false): string | undefined {
  if (or == null || !Number.isFinite(or) || or <= 0) return undefined;
  const t = Math.min(1, Math.abs(Math.log2(or)) / 2);
  const a = 0.08 + 0.32 * t;
  return or >= 1 ? `rgba(220, 38, 38, ${dark ? a + 0.1 : a})` : `rgba(37, 99, 235, ${dark ? a + 0.1 : a})`;
}

export function PairMatrixCard({ onFullRuns, compact = false }: { onFullRuns?: () => void; compact?: boolean }) {
  const { selected, chrom, datasets, params, runs, dark } = useBrowserStore(useShallow(s => ({ selected: s.selectedFeatures, chrom: s.chrom,
    datasets: s.datasets, params: s.classSelectParams ?? CLASS_SELECT_DEFAULTS, runs: s.featureHub.assocRuns, dark: s.darkMode })));
  const refs = useMemo(() => selected.filter(f => featureHere(f, chrom, sameChrom)), [selected, chrom]);
  const columns = useMemo(() => classColumns(refs), [refs]);
  const refKey = refs.map(r => `${r.kind}|${r.source}|${r.id}|${r.datasetId ?? ''}`).join('\n');
  const entries = useMemo(() => { const sets = providerSetsNow(); return columns.map(c => hubEntryFor(c, sets)); },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [refKey, chrom]);
  // The read filters shown now: pair runs read under others are not shown (merge audit 63 Codex r1 #11, r2 #9).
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
  const job = useAssocJob(s => s.job);
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState('');
  const runsKept = runs.filter(r => r.label.startsWith('Class pairs')).length;
  if (columns.length < 2) {
    return <div className="text-[11px] text-ink-muted" data-testid="hub-pair-matrix-empty">Select two or more classes to see their pairwise association here.</div>;
  }
  const cell = (i: number, j: number): PairCell | undefined => matrix.find(c => (c.i === i && c.j === j) || (c.i === j && c.j === i));
  const run = async () => {
    const plan = pairRequests(columns, entries, chrom, datasets.map(d => d.id), params.pairMaxDistance);
    if (!plan.requests.length) { setNotice(`Pairwise association needs two classes the hub lists${plan.missing.length ? ` (not listed: ${plan.missing.join(', ')})` : ''}.`); return; }
    setNotice(plan.missing.length ? `Left out (not listed in the hub for this view): ${plan.missing.join(', ')}.` : '');
    const err = await runPairRequests(plan.requests, (done, total) => setBusy(done < total ? `run ${done + 1} of ${total}` : null));
    setBusy(null);
    if (err) setNotice(err);
  };
  const live = job != null && ['queued', 'running', 'cancelling'].includes(job.status);
  return (
    <section className="space-y-1.5 text-[11px]" data-testid="hub-pair-matrix-card">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-[13px] font-semibold">Associate</span>
        <span className="text-ink-secondary">FiberHMM association · M1 co-occurrence on the same molecules, density-matched</span>
        <AnalysisButton theme="indigo" variant="primary" className="ml-auto" data-testid="hub-pair-matrix-run" disabled={Boolean(busy) || live}
          onClick={() => { void run(); }}>{busy ? `Running (${busy})…` : 'Run all pairs'}</AnalysisButton>
      </div>
      {notice && <p role="status" className="text-ink-secondary" data-testid="hub-pair-matrix-notice">{notice}</p>}
      <div className={`flex gap-4 ${compact ? 'flex-col' : 'flex-wrap'}`}>
        <table className="border-collapse tabular-nums" data-testid="hub-pair-matrix">
          <thead><tr><th />{columns.map(c => <th key={c.key} className="px-3 py-1 text-left font-medium text-ink-secondary">{c.short}</th>)}</tr></thead>
          <tbody>{columns.map((a, i) => <tr key={a.key}>
            <th className="px-2 py-1 text-left font-semibold">{a.short}</th>
            {columns.map((b, j) => {
              if (i === j) return <td key={b.key} className="h-12 w-24 bg-gray-50 dark:bg-white/5" />;
              const c = cell(i, j);
              const ok = c && (c.status === 'ok' || c.status === 'no-contrast');
              return <td key={b.key} className="h-12 w-24 border border-white text-center dark:border-gray-900" data-testid="hub-pair-matrix-cell"
                data-pair={`${a.short}|${b.short}`} data-status={c?.status ?? 'pending'} style={{ background: ok ? orFill(c!.or, dark) : undefined }}
                title={ok ? `OR ${fmt(c!.or ?? null)} (95% ${fmt(c!.lo ?? null)}–${fmt(c!.hi ?? null)}), q ${fmtP(c!.q ?? null)}, ${c!.n ?? '—'} molecules` : c?.note ?? 'not run yet'}>
                {ok ? <><div className="text-[13px] font-semibold">{fmt(c!.or ?? null)}</div><div className="text-[10px] text-ink-secondary">q {fmtP(c!.q ?? null)}</div></>
                  : <span className="text-[10px] text-ink-muted">{c?.status === 'pending' || !c ? 'not run' : c.status === 'overlap' ? 'overlap' : c.status === 'not-paired' ? 'not listed' : 'few'}</span>}
              </td>;
            })}
          </tr>)}</tbody>
        </table>
        <table className="min-w-[320px] flex-1 border-collapse tabular-nums" data-testid="hub-pair-matrix-table">
          <thead><tr className="border-b border-line text-ink-secondary dark:border-white/10">
            <th className="px-1 text-left font-medium">A × B</th><th className="px-1 text-right font-medium">OR</th><th className="px-1 text-right font-medium">95% CI</th>
            <th className="px-1 text-right font-medium">q</th><th className="px-1 text-right font-medium">molecules</th></tr></thead>
          <tbody>{[...matrix].sort((x, y) => (x.q ?? 2) - (y.q ?? 2)).map(c => <tr key={`${c.i}-${c.j}`} className="border-b border-gray-100 dark:border-gray-800">
            <td className="px-1">{columns[c.i].short} × {columns[c.j].short}</td>
            {c.status === 'ok' || c.status === 'no-contrast'
              ? <><td className="px-1 text-right">{fmt(c.or ?? null)}</td><td className="px-1 text-right">{c.lo != null && c.hi != null ? `${fmt(c.lo)}–${fmt(c.hi)}` : '—'}</td>
                <td className="px-1 text-right">{fmtP(c.q ?? null)}</td><td className="px-1 text-right">{c.n?.toLocaleString() ?? '—'}</td></>
              : <td colSpan={4} className="px-1 text-ink-muted">{c.status === 'pending' ? 'not run yet' : c.note}</td>}
          </tr>)}</tbody>
        </table>
      </div>
      <div className="flex items-center gap-3 text-ink-secondary">
        <span>Runs are saved with the session{runsKept ? ` (${runsKept} pair run${runsKept === 1 ? '' : 's'})` : ''}</span>
        {onFullRuns && <button type="button" className="ml-auto text-indigo-700 hover:underline dark:text-indigo-300" data-testid="hub-pair-matrix-full-runs" onClick={onFullRuns}>Full runs</button>}
      </div>
    </section>
  );
}
