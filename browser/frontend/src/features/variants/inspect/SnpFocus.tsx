/**
 * Inspect on a SNP (3.2.1, V4; mock 06): its allele counts per strand (direction), DAF status, the SVs in view whose
 * carriers it separates (linked SVs, on request: one linkage per SV, at most `MAX_LINKED_SV_CHECKS`), and the reads at
 * the site grouped by allele (Group in this panel).
 */
import { useEffect, useRef, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../../stores/browserStore';
import { scanIsCurrent } from '../useSnpScan';
import { getDatasetDisplayLabel } from '../../../utils/datasetLabels';
import { AnalysisButton } from '../../../components/controls/shared';
import { scanSnps, svLinkage, svsInView, type ScanTarget, type Snp, type SnpScan } from '../api';
import { sameChrom } from '../../../utils/chromAliases';
import { parseSnpId, snpIdsCompatible } from '../variantIdentity';
import { svFeatureRef, svShortName } from '../svFeatures';
import { displayedReadIds, variantScanIdentity, variantScanTarget } from '../scanTarget';
import { signalFilterUrl } from '../../../utils/signalFilters';
import type { BrowserState } from '../../../stores/browserStore';
import { hiddenReadsByDataset } from '../../../utils/hiddenReads';
import { scanFor, showVariantsPlace, snpChange, snpPosition, useVariantsPanelState, useVariantsStore, type NormalizedVariantsState, type VariantRef, type VariantsPanelState, type VariantsStore, ticksOn, withTicksOn } from '../variantsState';
import { qualityFiltersCanDropReads, useQualityFiltersCanDropReads, useWorkspaceSettingsKey, workspaceSettingsKeyNow } from '../workspaceSettingsKey';

/** The scan's strand keys as the mock writes them: forward +, reverse −. */
const STRAND_SIGN: Record<string, string> = { fwd: '+', rev: '−', '+': '+', '-': '−' };

/**
 * Everything the reads of a dataset's SNP scan and SV linkage are read under, but the request's own parameters: its
 * displayed reads (subset and Hide read), its source and signal filters, every read filter the requests carry (Min
 * footprints, footprint quality, Spanning: signalFilterUrl), QC-fail reads, the SV clip-conflict options and SV
 * minimum length. A change makes a fetched scan or a linkage answer obsolete (Codex audit 63 G8 #4 / #5).
 */
export function snpReadIdentity(b: BrowserState, datasetId: string): string {
  return JSON.stringify([displayedReadIds(b, datasetId) ?? null, hiddenReadsByDataset(b)[datasetId] ?? [], variantScanIdentity(b, datasetId),
    signalFilterUrl('/api/variants/sv_linkage'), Boolean(b.showQcFailReads), b.svConflictOptions ?? null, b.svMinLen, workspaceSettingsKeyNow()]);
}

/**
 * Where a restored SNP's scan is read again: the region its scan key names (else around the SNP), but with Spanning on
 * the panel's view, the bounds the displayed reads span (a read spanning only an older scan's region is not displayed;
 * G8 #5). Null: Spanning is on and the SNP is outside its panel's view: there its displayed reads are not defined.
 */
export function snpRefetchRegion(b: BrowserState, datasetId: string, region: { chrom: string; start: number; end: number } | null,
  pos: number | null): { chrom: string; start: number; end: number } | null {
  if (!region || (!b.spanningOnly && !qualityFiltersCanDropReads(b))) return region;
  const view = variantScanTarget(b, datasetId);
  const inView = pos != null && sameChrom(view.chrom, region.chrom) && pos >= view.start && pos < view.end;
  return inView ? { chrom: view.chrom, start: view.start, end: view.end } : null;
}

/** The most SVs in view a "Find linked SVs" checks (one linkage request each). */
export const MAX_LINKED_SV_CHECKS = 6;

/** The SNP id a focus names: its own id, or the one inside a hub or Find ref (`snp:<dataset>:<chrom>:<snp id>`). */
export function snpIdOfFocus(focus: VariantRef): string {
  return /^snp:[^:]*:[^:]*:(.+)$/.exec(focus.id)?.[1] ?? focus.id;
}

/** The chromosome a SNP focus is on: its own, else its ref's id, else its hub hit's (null: none says). */
export function snpFocusChrom(focus: VariantRef): string | null {
  return focus.chrom ?? /^snp:[^:]*:([^:]+):/.exec(focus.id)?.[1] ?? (focus.hubHit as { chrom?: string } | undefined)?.chrom ?? null;
}

/**
 * The SNP a focus names, in this scan: the scan of its dataset and chromosome, the call of its id, else the one call
 * its id is compatible with (a 3.2.0 insertion id without bases: the same position, kind, length and alleles). Never
 * another allele at the same position, and nothing when two calls could be it (Codex audit 63 D-17).
 */
export function snpOfFocus(focus: VariantRef, scan: SnpScan | null): Snp | null {
  const dataset = snpFocusDataset(focus);
  const chrom = snpFocusChrom(focus);
  if (!scan || (dataset && scan.dataset_id !== dataset) || (chrom && !sameChrom(scan.region.chrom, chrom))) return null;
  const id = snpIdOfFocus(focus);
  const exact = scan.snps.find(s => s.id === id);
  if (exact) return exact;
  const want = parseSnpId(id);
  if (!want) return null;
  const matches = scan.snps.filter(s => { const got = parseSnpId(s.id); return got != null && snpIdsCompatible(want, got); });
  return matches.length === 1 ? matches[0] : null;
}

/** The dataset a SNP focus is of: its own, else the hub hit's (Find's refs name it there), else its id's or set's. */
export function snpFocusDataset(focus: VariantRef): string | null {
  return focus.datasetId ?? focus.hubHit?.datasets?.[0] ?? /^snp:([^:]+):/.exec(focus.id)?.[1] ?? /^browser:snp:([^:]+)/.exec(focus.source)?.[1] ?? null;
}

/** The scan key a SNP focus names (Find's and the hub's refs: `browser:snp:<dataset>:<scan key>`), if any. */
export function snpFocusScanKey(focus: VariantRef, datasetId: string): string | null {
  const prefix = `browser:snp:${datasetId}:`;
  return focus.source.startsWith(prefix) && focus.source.length > prefix.length ? focus.source.slice(prefix.length) : null;
}

/** A scan key's region (`<dataset>|<chrom>|<start>|<end>|…`, services/variants_endpoint.py scan_key). */
export function scanKeyRegion(key: string | null, datasetId: string): { chrom: string; start: number; end: number } | null {
  if (!key || !key.startsWith(`${datasetId}|`)) return null;
  const [chrom, start, end] = key.slice(datasetId.length + 1).split('|');
  return chrom && Number.isFinite(Number(start)) && Number.isFinite(Number(end)) ? { chrom, start: Number(start), end: Number(end) } : null;
}

/**
 * The scan a SNP focus is read in (Codex r1 MED): the scan its ref names, else the shown scan when it is of the SNP's
 * dataset, else that dataset's latest (or kept) scan. Never another dataset's.
 */
export function scanOfSnpFocus(focus: VariantRef, store: Pick<VariantsStore, 'scans' | 'latest'>, panel: VariantsPanelState | undefined,
  shown: SnpScan | null): SnpScan | null {
  // (each candidate on the focus's chromosome: another chromosome's scan of the dataset is never its scan, D-17)
  const chrom = snpFocusChrom(focus);
  const on = (s: SnpScan | null | undefined) => (s && (!chrom || sameChrom(s.region.chrom, chrom)) ? s : null);
  const ds = snpFocusDataset(focus);
  if (!ds) return on(shown);
  const key = snpFocusScanKey(focus, ds);
  if (key) {
    // The scan its ref names; gone from this page: read again for that region (SnpFocus fetches it), not another.
    const named = store.scans[key];
    return named?.dataset_id === ds ? on(named) : null;
  }
  if (shown && shown.dataset_id === ds && on(shown)) return shown;
  return on(scanFor(ds, store, panel));
}

export function SnpFocus({ focus, scan: shown, state, duplicates, onGroup }: { focus: VariantRef; scan: SnpScan | null; state: NormalizedVariantsState;
  duplicates: boolean; onGroup: (ids: string[], scan: SnpScan) => void }) {
  const store = useVariantsStore(useShallow(s => ({ scans: s.scans, latest: s.latest })));
  const panelState = useVariantsPanelState();
  const candidate = scanOfSnpFocus(focus, store, panelState, shown);
  const ownDataset = snpFocusDataset(focus);
  // A scan on this page counts only when it was read under the population shown now (Max gap, Hide read, subsets,
  // filters, the Spanning view): else the server is asked again, and grouping waits for that answer (Codex 321 r1 #7).
  const candidateCurrent = useBrowserStore(b => (candidate ? scanIsCurrent(candidate, b, candidate.dataset_id) : false));
  const local = candidate && candidateCurrent ? candidate : null;
  const ownKey = ownDataset ? snpFocusScanKey(focus, ownDataset) : null;
  // Not on this page (a reloaded page, a scan made elsewhere): the dataset's scan the server holds, for the region its key
  // names (the server answers it from its cache when the parameters are the same).
  const [fetched, setFetched] = useState<SnpScan | 'loading' | 'away' | null>(null);
  // (no scan key: a scan of its dataset around the focus, on its chromosome)
  const focusChrom = snpFocusChrom(focus);
  const region = ownDataset ? (scanKeyRegion(ownKey, ownDataset) ?? (focusChrom && focus.start != null
    ? { chrom: focusChrom, start: Math.max(0, focus.start - 1000), end: (focus.end ?? focus.start) + 1000 } : null)) : null;
  const paramsKey = JSON.stringify(state.params);
  const workspaceKey = useWorkspaceSettingsKey();
  const qDrops = useQualityFiltersCanDropReads();
  void qDrops;
  // (the dataset's displayed reads: its panel subset, and its hidden reads (the request adds them); a change refetches,
  // and the result keeps its target for the grouping actions: G7 #2)
  // (every read filter too, and with Spanning or read-dropping quality filters the panel's view: a change refetches)
  const cohortKey = useBrowserStore(b => (ownDataset ? JSON.stringify([snpReadIdentity(b, ownDataset),
    (b.spanningOnly || qualityFiltersCanDropReads(b)) ? snpRefetchRegion(b, ownDataset, region, focus.start ?? null) ?? 'away' : null]) : '')) + `|${workspaceKey}`;
  useEffect(() => {
    setFetched(null);
    if (local || !ownDataset || !region) return;
    const b = useBrowserStore.getState();
    const where = snpRefetchRegion(b, ownDataset, region, focus.start ?? null);
    if (!where) { setFetched('away'); return; }
    const readIds = displayedReadIds(b, ownDataset);
    const controller = new AbortController();
    setFetched('loading');
    const target: ScanTarget = { datasetId: ownDataset, ...where, ...(readIds ? { readIds } : {}) };
    scanSnps(target, state.params, duplicates, controller.signal)
      .then(r => { if (!controller.signal.aborted) setFetched(r.dataset_id === ownDataset ? { ...r, target } as SnpScan : null); })
      .catch(() => { if (!controller.signal.aborted) setFetched(null); });
    return () => controller.abort();
  }, [Boolean(local), ownDataset, ownKey, paramsKey, duplicates, cohortKey]); // eslint-disable-line react-hooks/exhaustive-deps
  const scan = local ?? (fetched && typeof fetched === 'object' ? fetched : null);
  const snp = snpOfFocus(focus, scan);
  const dataset = useBrowserStore(s => s.datasets.find(d => d.id === (ownDataset ?? scan?.dataset_id)));
  const [linked, setLinked] = useState<Array<{ name: string; ref: ReturnType<typeof svFeatureRef>; carriers: number; n: number; fraction: number }> | 'loading' | { error: string } | null>(null);
  // The linkage's whole identity (G8 #4): the dataset's reads and read filters, and this panel's duplicates, SNP
  // parameters and evidence policy. A change cancels a pending check and clears a completed one.
  const linkDataset = scan?.dataset_id ?? '';
  // (with Spanning on, the panel's view too: the bounds its displayed reads span; G9 #1)
  const linkKey = useBrowserStore(b => (linkDataset ? snpReadIdentity(b, linkDataset)
    + (b.spanningOnly ? JSON.stringify((({ chrom, start, end }) => [chrom, start, end])(variantScanTarget(b, linkDataset))) : '') : ''))
    + JSON.stringify([duplicates, state.params, state.policy, snp?.id ?? null, workspaceKey]);
  const linkKeyRef = useRef(linkKey);
  linkKeyRef.current = linkKey;
  const linkRun = useRef<AbortController | null>(null);
  useEffect(() => () => { linkRun.current?.abort(); linkRun.current = null; setLinked(null); }, [linkKey]);
  if (!snp || !scan) {
    return <div className="text-[11px] text-ink-muted" data-testid="variants-snp-focus" data-missing="true">
      {fetched === 'loading' ? 'Loading its dataset\'s SNP scan…' : fetched === 'away'
        ? 'Spanning is on and this SNP is outside its panel\'s view (the displayed reads span the view): go to it, or scan it from Find.'
        : 'This SNP is not in the current scan of its dataset: Find › SNPs scans the view.'}</div>;
  }
  const [a0, a1] = snp.alleles;
  const findLinked = async () => {
    linkRun.current?.abort();
    const run = new AbortController();
    linkRun.current = run;
    const asked = linkKeyRef.current;
    // (obsolete: another check started, or any of the linkage's settings changed since this one was asked)
    const live = () => linkRun.current === run && !run.signal.aborted && linkKeyRef.current === asked;
    setLinked('loading');
    try {
      // (the dataset's displayed reads now: its panel's view and subset, never a split panel's whole source nor the
      // subset an older scan was made under; the requests add the hidden reads. G6 #13, G7 #1)
      // (at the SNP's own scan locus, never wherever the panel shows now: G8 #2)
      const cohortNow = () => {
        const b = useBrowserStore.getState();
        return { readIds: displayedReadIds(b, scan.dataset_id), hidden: hiddenReadsByDataset(b)[scan.dataset_id] ?? [] };
      };
      const own = (scan as { target?: ScanTarget }).target;
      const now = cohortNow();
      const { readIds: _was, panelKey: _pk, ...locus } = (own ?? { datasetId: scan.dataset_id, chrom: scan.region.chrom,
        start: scan.region.start, end: scan.region.end }) as ScanTarget;
      // (with Spanning on, at the panel's view, where the displayed reads span: never an older scan's region; a SNP
      // outside the view is said, not checked: G9 #1)
      const b0 = useBrowserStore.getState();
      const where = snpRefetchRegion(b0, scan.dataset_id, { chrom: locus.chrom, start: locus.start, end: locus.end }, snp.pos);
      if (!where) {
        setLinked({ error: 'Spanning is on and this SNP is outside its panel\'s view (the displayed reads span the view): go to it first' });
        return;
      }
      const target: ScanTarget = { ...locus, ...where, ...(now.readIds ? { readIds: now.readIds } : {}) };
      const cohortAsked = JSON.stringify(now);
      const same = () => live() && JSON.stringify(cohortNow()) === cohortAsked;
      const { clusters } = await svsInView(target, useBrowserStore.getState().svMinLen, duplicates, run.signal);
      const out: Array<{ name: string; ref: ReturnType<typeof svFeatureRef>; carriers: number; n: number; fraction: number }> = [];
      let tested = false;
      for (const c of clusters.slice(0, MAX_LINKED_SV_CHECKS)) {
        if (!same()) return;   // (checked before every dependent request: G8 #4)
        const link = await svLinkage(target, state.params, duplicates, c, run.signal, state.policy);
        const row = link.snps.find(s => s.id === snp.id);
        if (row) tested = true;
        if (row?.linked) out.push({ name: svShortName(c), ref: svFeatureRef(c, scan.dataset_id, scan.region.chrom), carriers: row.carriers.minor, n: row.carriers.n, fraction: row.carriers.fraction });
      }
      // (asked under other displayed reads than now: dropped, never shown as the current cohort's answer)
      if (!same()) return;
      // (an SNP no linkage tested is not a negative result: said; Codex audit 63 G9 #11)
      if (clusters.length && !tested) {
        setLinked({ error: `this SNP was not tested against the SVs in view (the linkage tests passing SNVs read in at least 10 carriers and 10 reference reads, its first 200 per SV)` });
        return;
      }
      setLinked(out);
    } catch (e) {
      if (live()) setLinked({ error: String((e as Error)?.message ?? e).replace(/^API error \d+: /, '') });
    }
  };
  const strands = Object.entries(snp.strands ?? {});
  return (
    <div className="flex flex-col gap-2" data-testid="variants-snp-focus" data-snp={snp.id}>
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="rounded bg-rose-100 px-1 text-[10px] font-bold text-rose-800 dark:bg-rose-900/40 dark:text-rose-200">SNP</span>
        <span className="text-[13px] font-semibold text-ink">{snp.kind === 'snv' ? `SNP ${snpChange(snp)}` : snpChange(snp)}</span>
        {/* (an insertion between its anchor and the next base, as Find and the channel show it: G5 #23) */}
        <span className="font-mono text-ink-secondary" data-testid="variants-snp-focus-pos">{scan.region.chrom}:{snpPosition(snp)}</span>
        <span className="rounded bg-slate-100 px-1.5 font-medium dark:bg-slate-800" data-testid="variants-snp-daf" title={snp.daf_reason}>
          {snp.daf_safe === true ? 'DAF-safe' : snp.daf_safe === false ? `not DAF-safe${snp.daf_reason ? ` (${snp.daf_reason})` : ''}` : 'DAF status: not applicable'}
        </span>
        {snp.low_depth && <span className="text-ink-muted">low depth</span>}
      </div>
      <table className="text-left text-[11px] tabular-nums" data-testid="variants-snp-counts">
        <thead className="text-ink-muted"><tr><th className="pr-3 font-medium">Dataset</th><th className="pr-3 font-medium">{a0}</th><th className="pr-3 font-medium">{a1}</th><th className="pr-3 font-medium">MAF</th><th className="font-medium">Strands / directions (minor · major)</th></tr></thead>
        <tbody>
          <tr className="border-t border-slate-100 dark:border-slate-800">
            <td className="pr-3">{dataset ? getDatasetDisplayLabel(dataset) : scan.dataset_id}</td>
            <td className="pr-3">{(snp.counts[a0] ?? 0).toLocaleString()}</td>
            <td className="pr-3">{(snp.counts[a1] ?? 0).toLocaleString()}</td>
            <td className="pr-3">{snp.maf.toFixed(2)}</td>
            <td>{strands.map(([k, v]) => `${STRAND_SIGN[k] ?? k} ${v.minor}·${v.major}`).join('  ·  ') || '—'}{snp.strand_balance != null ? ` (balance ${snp.strand_balance.toFixed(2)})` : ''}</td>
          </tr>
        </tbody>
      </table>
      <section className="flex flex-col gap-1 rounded border border-slate-200 p-2 dark:border-slate-700" data-testid="variants-snp-linked">
        <div className="font-semibold text-ink">Linked variants</div>
        {linked === null && <div className="text-[11px] text-ink-muted">The SVs in view whose carriers carry one allele of this SNP (up to {MAX_LINKED_SV_CHECKS} SVs checked).</div>}
        {linked === 'loading' && <div className="text-[11px] text-ink-muted" role="status">Checking the SVs in view…</div>}
        {linked && typeof linked === 'object' && 'error' in linked && <div className="text-[11px] text-ink-muted" role="status">Not checked: {linked.error}</div>}
        {Array.isArray(linked) && (linked.length ? linked.map(l => (
          <div key={l.ref.id} className="text-[11px]" data-testid="variants-snp-linked-sv">{l.name}: its carriers carry the minor allele in {l.carriers} of {l.n} reads ({Math.round(l.fraction * 100)}%)</div>
        )) : <div className="text-[11px] text-ink-muted">No SV in view is linked to this SNP.</div>)}
        <div className="flex flex-wrap gap-1.5">
          <AnalysisButton onClick={() => void findLinked()} disabled={linked === 'loading'} data-testid="variants-snp-find-linked">Find linked SVs</AnalysisButton>
          {Array.isArray(linked) && linked.length > 0 && (
            <AnalysisButton data-testid="variants-snp-select-both" onClick={() => {
              const s = useBrowserStore.getState();
              const add = linked.map(l => l.ref).filter(r => !s.selectedFeatures.some(f => f.kind === r.kind && f.id === r.id && f.datasetId === r.datasetId));
              s.setSelectedFeatures([...s.selectedFeatures, ...add]);
              // (ticked on the focus's own scan's chromosome, Codex audit 63 m1 #5)
              showVariantsPlace({ tab: 'genotype' }, withTicksOn(state, scan.region.chrom, [...new Set([...ticksOn(state, scan.region.chrom), snp.id])]));
            }}>Select both → Genotype</AnalysisButton>
          )}
          <AnalysisButton data-testid="variants-snp-group" onClick={() => onGroup([snp.id], scan)}
            title="Colour this dataset's reads at the site by allele (its read panel's clusters)">Reads at the site by allele</AnalysisButton>
        </div>
      </section>
    </div>
  );
}
