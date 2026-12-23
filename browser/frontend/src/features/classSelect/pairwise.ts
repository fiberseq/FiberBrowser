/**
 * Pairwise association of the selected classes: the hub's M1 co-occurrence (FiberHMM `fiberhmm.assoc.cooccur`:
 * adjusted score test, molecule-clustered variance, exact per-pair tests and BH q) — no statistics of its own here.
 *
 * One M1 run per unordered pair of feature types among the classes (model.pairRuns), each set of one type, run one
 * after another through the hub's association job (one worker). The runs join the hub's association runs (saved with
 * the session; the Associate tab shows them in full); the Combinations tab reads its matrix back from them by label.
 */
import type { AssocInlineHit, AssocRequest, AssocSetRef } from '../hub/assocApi';
import { useAssocJob } from '../hub/assocJob';
import type { AssocRun, HubSelected } from '../hub/hubState';
import { providerHit } from '../hub/assocRequest';
import { classPairs, pairRuns, selectionSpan, selectionText, type ClassColumn } from './model';
import { explicitReadFilterQuery } from '../../utils/signalFilters';
import { spanningView } from '../../api/features';
import { useBrowserStore } from '../../stores/browserStore';
import { assocHiddenKey, assocHiddenReads } from '../hub/assocHidden';

export const PAIR_LABEL = 'Class pairs';

export function pairRunLabel(columns: ClassColumn[], a: string, b: string): string {
  return `${PAIR_LABEL} · ${selectionText(columns)} · ${a} × ${b}`;
}

/** A hit's state definition as a run read it ('null': none): an edited hit keeping its id is another hit. */
const hitSpecKey = (h: HubSelected | undefined | null): string => JSON.stringify(h?.stateSpec ?? null);

function inlineHit(h: HubSelected): AssocInlineHit {
  return { hitId: h.hitId, chrom: h.chrom, start: h.start, end: h.end, anchor: h.anchor, ...(h.strand ? { strand: h.strand } : {}),
    ...(h.label ? { label: h.label } : {}), hubHit: providerHit(h),
    ...(h.legacyRefs?.length ? { legacyRefs: h.legacyRefs.map(r => ({ ...r } as unknown as Record<string, unknown>)) } : {}) };
}

/** The class span (all classes' extents), padded: the runs' scope and their sets' coverage. */
export function classWindow(columns: ClassColumn[], chrom: string, pad = 500): [string, number, number] {
  const refs = columns.flatMap(c => c.refs).filter(r => r.start != null && r.end != null);
  const lo = Math.max(0, Math.min(...refs.map(r => r.start!)) - pad), hi = Math.max(...refs.map(r => r.end!)) + pad;
  return [chrom, Math.floor(lo), Math.ceil(hi)];
}

export interface PairPlan { requests: AssocRequest[]; missing: string[] }

/**
 * The M1 requests for the selection. `entries[i]`: the hub selection entry of class i (null: no hub set lists it, and
 * it is left out, said in `missing`). `maxDistance` 0: the selection's span.
 */
export function pairRequests(columns: ClassColumn[], entries: Array<HubSelected | null>, chrom: string, datasets: string[],
  maxDistance: number): PairPlan {
  const ok = columns.map((c, i) => (entries[i] && entries[i]!.hasStates !== false ? i : -1)).filter(i => i >= 0);
  const missing = columns.filter((_, i) => !ok.includes(i)).map(c => c.short);
  const usable = ok.map(i => columns[i]);
  if (usable.length < 2) return { requests: [], missing };
  const window = classWindow(usable, chrom);
  const distance = maxDistance > 0 ? maxDistance : Math.max(1, selectionSpan(usable));
  const set = (type: string, idx: number[]): AssocSetRef => ({ kind: 'inline', setId: `browser:class-select:${type}`, typeId: type,
    label: idx.map(i => usable[i].short).join(', '), hits: idx.map(i => inlineHit(entries[ok[i]]!)), coverage: [window] });
  const requests = pairRuns(usable).map(run => ({
    mode: 'M1' as const, a: set(run.a, run.aColumns), b: set(run.b, run.bColumns),
    scope: { kind: 'view' as const, chrom: window[0], start: window[1], end: window[2] },
    ...(datasets.length > 1 ? { group: { kind: 'dataset' as const } } : {}),
    datasets, label: pairRunLabel(columns, run.a, run.b),
    options: { maxDistance: distance },
  }));
  return { requests, missing };
}

const LIVE = new Set(['queued', 'running', 'cancelling']);

/** Wait for the association job to end (resolves with its status). */
function settled(jobId: string): Promise<string> {
  return new Promise(resolve => {
    const check = () => {
      const job = useAssocJob.getState().job;
      if (!job || job.job_id !== jobId) { off(); resolve('replaced'); return true; }
      if (!LIVE.has(job.status)) { off(); resolve(job.status); return true; }
      return false;
    };
    const off = useAssocJob.subscribe(() => { check(); });
    check();
  });
}

/** Run the requests one after another; stops at a failure or a cancel (returns a message, or null). */
export async function runPairRequests(requests: AssocRequest[], progress?: (done: number, total: number) => void): Promise<string | null> {
  // One population for the whole plan (merge audit 63 Codex r1 #11): the read filters as they are now, every one
  // explicit, on every run's URL; a filter changed mid-plan reaches none of its runs.
  const readQuery = explicitReadFilterQuery();
  // ... and, with Spanning reads only, the view the shown reads span (Codex 321 r1 #10), the same for every run.
  const view = spanningView();
  // ... and the reads hidden with Hide read now, for every run (Codex r2 #5)
  const hidden = assocHiddenReads(useBrowserStore.getState());
  for (let i = 0; i < requests.length; i++) {
    progress?.(i, requests.length);
    const { hidden_reads: _h, ...req } = requests[i];
    await useAssocJob.getState().submit({ ...req, readQuery, ...view, ...(hidden ? { hidden_reads: hidden } : {}) });
    const job = useAssocJob.getState().job;
    const error = useAssocJob.getState().error;
    if (!job) return error || 'The association run could not start.';
    const status = await settled(job.job_id);
    if (status === 'cancelled') return 'Pairwise association cancelled.';
    if (status === 'replaced') return 'Another association run replaced this one.';
    if (status === 'error') return useAssocJob.getState().job?.error || 'An association run ended with an error.';
  }
  progress?.(requests.length, requests.length);
  return null;
}

export type PairStatus = 'ok' | 'no-contrast' | 'overlap' | 'not-paired' | 'few' | 'pending';
export interface PairCell {
  i: number; j: number; status: PairStatus;
  or?: number | null; lo?: number | null; hi?: number | null; p?: number | null; q?: number | null; n?: number | null;
  /** p(B present | A present), p(B present | A absent) */
  pb1a1?: number | null; pb1a0?: number | null;
  table?: number[];
  note?: string;
}

const overlaps = (a: ClassColumn, b: ClassColumn) => a.refs.some(r => b.refs.some(s =>
  r.start != null && r.end != null && s.start != null && s.end != null && r.start < s.end && s.start < r.end));

/** The matrix of every pair of classes, from the latest kept runs of this selection (by label). */
/** A run's Spanning view as an identity ('null': none). */
export const pairViewKey = (view: { chrom: string; start: number; end: number } | undefined | null): string =>
  JSON.stringify(view ? [view.chrom, view.start, view.end] : null);

/** ``readQuery``: the read filters shown now (explicitReadFilterQuery), ``viewKey`` the Spanning view now
 *  (pairViewKey(spanningView().view)) and ``hiddenKey`` the reads hidden now (assocHiddenKey(assocHiddenReads(...)));
 *  runs read under others are history, not cells. */
export function pairMatrix(columns: ClassColumn[], entries: Array<HubSelected | null>, runs: AssocRun[], readQuery: string,
  viewKey = 'null', hiddenKey = 'null'): PairCell[] {
  const hitOf = new Map<string, number>();
  entries.forEach((e, i) => { if (e) hitOf.set(e.hitId, i); });
  const wanted = new Set(pairRuns(columns).map(r => pairRunLabel(columns, r.a, r.b)));
  const latest = new Map<string, AssocRun>();
  // (only runs read under the read filters shown now, when given: a run under other filters is history, not a cell)
  // (... and only runs whose hits were read with the definitions the selection's hits have now: an edited state hit,
  // or another Variants evidence policy, is another run; Codex r2 #9, 321 r1 #10)
  const specNow = new Map(entries.filter((e): e is HubSelected => !!e).map(e => [e.hitId, hitSpecKey(providerHit(e))]));
  const sameHits = (run: AssocRun) => [...(run.definition.a.hits ?? []), ...(run.definition.b?.hits ?? [])]
    .every(h => !specNow.has(h.hitId) || specNow.get(h.hitId) === hitSpecKey(h.hubHit));
  for (const run of runs) if (wanted.has(run.label) && run.status === 'complete'
    && run.definition.readQuery === readQuery && pairViewKey(run.definition.view) === viewKey
    && assocHiddenKey(run.definition.hidden_reads) === hiddenKey && sameHits(run)) latest.set(run.label, run);
  const cells = new Map<string, PairCell>();
  const ran = new Set<string>();
  for (const run of latest.values()) {
    const def = run.definition;
    ran.add(`${def.a.typeId}|${def.b?.typeId}`);
    for (const row of run.result?.anchors ?? []) {
      const i = hitOf.get(String(row.a)), j = hitOf.get(String(row.b));
      if (i == null || j == null || i === j) continue;
      const [x, y] = i < j ? [i, j] : [j, i];
      const key = `${x}|${y}`;
      if (cells.has(key) && i > j) continue;     // the (A, B) orientation in selection order wins
      cells.set(key, { i: x, j: y, status: row.noContrast ? 'no-contrast' : 'ok', or: row.estimate, lo: row.lo, hi: row.hi, p: row.p, q: row.q,
        n: row.n, table: row.table, pb1a1: row.p_b1_given_a1 ?? null, pb1a0: row.p_b1_given_a0 ?? null });
    }
  }
  return classPairs(columns.length).map(([i, j]) => {
    const got = cells.get(`${i}|${j}`);
    if (got) return got;
    const a = columns[i], b = columns[j];
    const typesRan = ran.has(`${a.typeId}|${b.typeId}`) || ran.has(`${b.typeId}|${a.typeId}`);
    if (!entries[i] || !entries[j]) return { i, j, status: 'not-paired', note: 'not listed in the hub for this view' };
    if (!typesRan) return { i, j, status: 'pending' };
    if (a.typeId === b.typeId && overlaps(a, b)) return { i, j, status: 'overlap', note: 'overlapping classes of one kind are not tested (FiberHMM\'s overlap rule)' };
    return { i, j, status: 'few', note: 'too few molecules with both states (each pair needs at least 10), or farther apart than the pair distance' };
  });
}
