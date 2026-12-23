/**
 * Variants › Find (3.2.1 V3, design §2.2, mock 02): what varies here, and how it differs between datasets. One pooled
 * table over every open BAM and live-lift dataset in view (the server's merge, `POST /api/variants/find`): one row per
 * variant with what it was seen as, a column per dataset (carrier share or MAF with n, or why it was not computed),
 * Δ and q against the first dataset when two or more are open (the hub's findDeltaQ.ts).
 *
 * Tick = select (the one selection); click = the focus, at Inspect. The row menu: Go to, Copy, Group / Split, Genotype
 * ›, Compare ›. The footer: the selection, Genotype ›, Compare ›, Show in Hub. Old testids stay on the matching rows
 * (`variants-sv` on SV rows, `variants-row` on SNP rows, `variants-table`, `insertion-lens-list` on Insertions).
 */
import { useWorkspaceSettingsKey } from './workspaceSettingsKey';
import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { useSplitPanelStore } from '../../stores/splitPanelStore';
import { AnalysisButton } from '../../components/controls/shared';
import { getDatasetDisplayLabel } from '../../utils/datasetLabels';
import { useFindDeltaQ } from '../hub/findDeltaQ';
import { useViewReadsReady } from '../../hooks/useViewReadsReady';
import { isPublicServerPage } from '../../utils/publicServerFlag';
import { DeltaQCell, DeltaQHeader } from '../hub/findDeltaQCell';
import { setWorkspace } from '../plots/workspace';
import { openDockedHub } from '../plots/workspace';
import { useHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { openSavedDifferences, savedDifferencesCount } from '../differences/SavedDifferences';
import { svLinkage, type SnpParams, type SnpScan, type SvLinkage } from './api';
import { useReadCohortRevision } from './genotypeActions';
import { hiddenReadsByDataset } from '../../utils/hiddenReads';
import { EvidenceBoxes, svCarriersText, WEAK_SV_CARRIERS } from './SvTab';
import { VARIANT_LAYER_NEEDS_BAM } from './CombosTab';
import { hasVariantLayers } from '../fiberhmmLayers/model';
import { SnpFilterFields, scanSummary } from './SnpTab';
import { cohortReadIds, svScanTarget, svSourcePanel, variantScanIdentity, variantScanTarget } from './scanTarget';
import type { ScanStatus } from './useSnpScan';
import { usePoolSnpScans, useVariantFind } from './useVariantFind';
import { sameChrom } from '../../utils/chromAliases';
import { datasetPanelView } from '../../utils/panelScope';

/** A panel's view is Find's region (whole bases, the same chromosome). */
function sameDisplayedView(v: { chrom: string; start: number; end: number }, r: { chrom: string; start: number; end: number }): boolean {
  return Boolean(v.chrom) && sameChrom(v.chrom, r.chrom) && Math.floor(v.start) === Math.floor(r.start) && Math.ceil(v.end) === Math.ceil(r.end);
}
import {
  cellView, couldMatch, deltaQFeatures, findRunId, GRAPH_RULE_DQ_REASON, graphRuledDatasets, kindChips, noDeltaQReason, NOT_MATCHED_TITLE, poolDatasets, rowLabel, rowPosition, rowRefKind,
  rowsOfKind, SEEN_AS, shareText, svAliasOf, snpAliasOf, FIND_MAX_ROWS, VARIANT_REF_KINDS, type FindRow, type PoolDataset,
} from './findModel';
import {
  compareRow, compareSelection, genotypeOfRow, goToRow, groupOrSplitSv, inspectRow, inspectRowEvidence, inspectRowReads, rowCopyText, rowSelected, toggleRow,
} from './findActions';
import { cellHasCounts } from './variantIdentity';
import { resolveFindRow } from './inspect/inspectModel';
import { signalFilterUrl } from '../../utils/signalFilters';
import {
  showVariantsPlace, updateVariantsState, useEffectiveEvidencePolicy, useVariantsStore, type NormalizedVariantsState, type VariantRef, ticksOn, withTicksOn,
} from './variantsState';

const PINK = '#db2777';
const DQ_REFUSED = 'Δ and q are computed by the Differential engine on the host computer: not on a public server or in the tour tab';
const FALLBACK_COLOURS = ['#3b82f6', '#7c3aed', '#ef4444', '#0d9488', '#f59e0b', '#64748b'];

/** A fold of Find's controls: its summary on the button, the controls under it once opened. */
function Fold({ label, summary, testId, children }: { label: string; summary?: string; testId: string; children: React.ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="flex flex-col gap-1" data-testid={testId} data-open={open || undefined}>
      <button type="button" aria-expanded={open} onClick={() => setOpen(v => !v)} data-testid={`${testId}-toggle`}
        className="self-start rounded-md border border-slate-200 px-2 py-0.5 text-[11px] text-ink-secondary hover:bg-slate-50 dark:border-slate-700 dark:hover:bg-white/5">
        <span className="font-medium text-ink">{label} {open ? '▾' : '▸'}</span>{summary ? <span className="ml-1">{summary}</span> : null}
      </button>
      {open && <div className="rounded border border-slate-200 p-2 dark:border-slate-700">{children}</div>}
    </div>
  );
}

/** The row menu (a small popup beside the ⋯ button; Escape or a click elsewhere closes it). */
function RowMenu({ anchor, onClose, items }: {
  anchor: DOMRect; onClose: () => void;
  items: Array<{ label: string; onClick: () => void; testId?: string; title?: string; disabled?: boolean } | 'sep'>;
}) {
  const ref = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const down = (e: MouseEvent) => { if (ref.current && !ref.current.contains(e.target as Node)) onClose(); };
    const key = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    document.addEventListener('mousedown', down);
    document.addEventListener('keydown', key);
    return () => { document.removeEventListener('mousedown', down); document.removeEventListener('keydown', key); };
  }, [onClose]);
  const top = Math.min(anchor.bottom + 2, window.innerHeight - 24 - items.length * 26);
  const left = Math.max(8, Math.min(anchor.right - 200, window.innerWidth - 208));
  return createPortal(
    <div ref={ref} role="menu" data-testid="variants-find-menu" style={{ top, left }}
      className="fixed z-[200] w-[200px] rounded-md border border-slate-200 bg-white py-1 text-[12px] shadow-lg dark:border-slate-700 dark:bg-slate-900">
      {items.map((it, i) => it === 'sep'
        ? <div key={`sep${i}`} className="my-1 border-t border-slate-200 dark:border-slate-700" />
        : (
          <button key={it.label} type="button" role="menuitem" data-testid={it.testId} title={it.title} disabled={it.disabled}
            className="block w-full px-3 py-1 text-left hover:bg-slate-100 disabled:opacity-40 dark:hover:bg-white/10"
            onClick={() => { onClose(); it.onClick(); }}>{it.label}</button>
        ))}
    </div>,
    document.body,
  );
}

/** One dataset's cell: a share bar, the share and n; or what it says (not scanned, lifted: not scanned…). */
function Cell({ row, dataset, colour, maxCounts, testId }: { row: FindRow; dataset: PoolDataset; colour: string; maxCounts?: number; testId?: string }) {
  const v = cellView(row, dataset, maxCounts);
  if (v.share === undefined && v.n === undefined) {
    return <td className="px-1 text-[11px] text-ink-muted whitespace-nowrap" title={v.title} data-testid="variants-find-cell" data-dataset={dataset.id}
      data-status={v.status}>{v.text}</td>;
  }
  const w = Math.round(Math.max(0, Math.min(1, v.share ?? 0)) * 100);
  return (
    <td className={`px-1 whitespace-nowrap tabular-nums ${v.failing ? 'text-ink-muted' : ''}`} title={v.title} data-testid="variants-find-cell" data-dataset={dataset.id}
      data-share={v.share ?? ''} data-n={v.n} data-source={v.source}>
      <span className="inline-flex items-center gap-1" data-testid={testId}>
        <span className="inline-block h-1.5 w-8 overflow-hidden rounded-sm bg-slate-200 dark:bg-slate-700" aria-hidden="true">
          <span className="block h-full" style={{ width: `${w}%`, background: colour }} />
        </span>
        <span className="font-medium">{shareText(v.share)}</span>
        <span className="text-[10px] text-ink-muted">n={v.n?.toLocaleString()}</span>
      </span>
    </td>
  );
}

/** A SNP row's DAF-safe status (3.2.0's DAF-safe column), from its dataset's scan when that scan read DAF data. */
function DafSafe({ scan, id }: { scan: SnpScan | undefined; id: string }) {
  if (scan?.mode !== 'daf') return null;
  const call = scan.snps.find(s => s.id === id);
  if (!call) return null;
  return (
    <span className="block text-[10px]" title={call.daf_reason} data-testid="variants-daf-safe" data-safe={String(call.daf_safe)}>
      {call.daf_safe === true ? <span className="text-emerald-700 dark:text-emerald-300">DAF-safe</span>
        : call.daf_safe === false ? <span className="text-amber-700 dark:text-amber-300">deamination?</span> : <span className="text-ink-muted">DAF-safe: —</span>}
    </span>
  );
}

function Badges({ row, pooled }: { row: FindRow; pooled: boolean }) {
  // (pooled: another open dataset could have seen it by the same source, so "not matched" says something.)
  return (
    <span className="inline-flex flex-wrap items-center gap-0.5">
      {row.seen_as.map(s => (
        <span key={s} data-testid="variants-find-seen" data-seen={s} title={SEEN_AS[s].title}
          className={`rounded px-1 text-[9px] font-semibold leading-4 tracking-wide ${SEEN_AS[s].className}`}>{SEEN_AS[s].label}</span>
      ))}
      {!row.matched && pooled && (
        <span className="whitespace-nowrap rounded border border-dashed border-slate-300 px-1 text-[9px] leading-4 text-ink-muted dark:border-slate-600"
          title={NOT_MATCHED_TITLE} data-testid="variants-find-not-matched">not matched</span>
      )}
    </span>
  );
}

function LinkageResult({ link, stale }: { link: SvLinkage; stale: boolean }) {
  const pct = (x: number) => `${Math.round(x * 100)}%`;
  return (
    <div className="mt-1 rounded border border-slate-200 p-1.5 dark:border-slate-700" data-testid="variants-sv-linkage-result">
      <div className="text-ink-muted">
        {link.counts.carriers.toLocaleString()} carriers{link.carrier_evidence_counts && <> ({link.carrier_evidence_counts.confirmed} confirmed, {link.carrier_evidence_counts.putative} putative, {link.carrier_evidence_counts.conflicting ?? 0} conflicting (clip aligns elsewhere), {link.carrier_evidence_counts.ambiguous} ambiguous)</>}, {link.counts.reference.toLocaleString()} reference reads:
        {' '}<span className="font-medium text-ink" data-testid="variants-sv-linked">{link.linked.toLocaleString()} of {link.tested.toLocaleString()} SNPs</span>
        {' '}separate them (minor allele in ≥ 90% of one group and ≤ 10% of the other).
      </div>
      {link.snps.length > 0 && (
        <table className="mt-1 w-full text-left tabular-nums text-[11px]">
          <thead className="text-ink-muted"><tr><th className="font-medium">SNP</th><th className="font-medium">Minor allele</th><th className="font-medium">Carriers</th><th className="font-medium">Reference</th></tr></thead>
          <tbody>
            {link.snps.slice(0, 6).map(s => (
              <tr key={s.id} className="border-t border-slate-100 dark:border-slate-800">
                <td>{(s.pos + 1).toLocaleString()}</td>
                <td className="font-mono">{s.alleles[1]}</td>
                <td>{pct(s.carriers.fraction)} <span className="text-ink-muted">of {s.carriers.n.toLocaleString()}</span></td>
                <td>{pct(s.reference.fraction)} <span className="text-ink-muted">of {s.reference.n.toLocaleString()}</span></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {link.linked > 0 && (
        <AnalysisButton className="mt-1" disabled={stale} onClick={() => showVariantsPlace({ tab: 'find', findKind: 'snps' }, {
          selected: link.snps.filter(s => s.linked).slice(0, 4).map(s => s.id),
        })}>Select the linked SNPs (up to 4)</AnalysisButton>
      )}
    </div>
  );
}

export interface FindTabProps {
  state: NormalizedVariantsState;
  /** The selected dataset (its panel's scan; the region Find lists). */
  datasetId: string;
  scan: SnpScan | null;
  status: ScanStatus;
  onScan: () => void;
  onCancel: () => void;
  duplicates: boolean;
  busy: boolean;
  notice: string | null;
  /** Group / Split a SNP row's reads by its allele (the selected dataset's scan). */
  onSnp: (ids: string[], then: 'split' | 'group') => void;
}

export function FindTab({ state, datasetId, scan, status, onScan, onCancel, duplicates, busy, notice: outerNotice, onSnp }: FindTabProps) {
  useSplitPanelStore(s => s.reads);
  const { panels, datasets } = useBrowserStore(useShallow(s => ({ panels: s.panels, datasets: s.datasets })));
  // The selected panel's reference (null: the main genome): a panel on a reference of its own pools with the panels on
  // it, and Find asks on it (panel_genome), as 3.2.0's scoped SNP / SV tabs did.
  const genome = useBrowserStore(s => (datasetId ? svScanTarget(s, datasetId).genome ?? null : null));
  const allPool = useMemo(() => poolDatasets(panels, datasets, d => getDatasetDisplayLabel(d as never), genome), [panels, datasets, genome]);
  const scopeId = datasetId || allPool[0]?.id || '';
  const scopeKey = useBrowserStore(s => {
    if (!scopeId) return '';
    const t = svScanTarget(s, scopeId);
    const own = variantScanTarget(s, scopeId);
    return JSON.stringify({ chrom: t.chrom, start: Math.floor(t.start), end: Math.ceil(t.end), genome: t.genome ?? null,
      split: Boolean(svSourcePanel(s, scopeId)),
      // The selected dataset's own scan reads this region with all its reads: the pool scans need not scan it again.
      primaryCovers: !own.readIds && own.chrom === t.chrom && Math.floor(own.start) === Math.floor(t.start) && Math.ceil(own.end) === Math.ceil(t.end) });
  });
  const scope = scopeKey ? JSON.parse(scopeKey) as { chrom: string; start: number; end: number; genome: string | null; split: boolean; primaryCovers: boolean } : null;
  const region = useMemo(() => (scope && scope.chrom ? { chrom: scope.chrom, start: scope.start, end: scope.end } : null),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [scopeKey]);
  // With Spanning reads only, a pooled dataset is judged on the view its panel shows. Find reads one region, so a
  // dataset shown on another view is left out of the pool (its counts, scans, Δ / q and linkage alike) and said, never
  // counted on Find's region or on a mix of views (merge audit 63 Codex 321 r3 #11, r4 #1 #2 #6).
  const otherViewKey = useBrowserStore(s => {
    if (!region || !s.spanningOnly) return '';
    return allPool.filter(d => d.id !== scopeId && !sameDisplayedView(datasetPanelView(s, d.id), region)).map(d => d.id).join('\u0000');
  });
  const pool = useMemo(() => (otherViewKey ? allPool.filter(d => !otherViewKey.split('\u0000').includes(d.id)) : allPool),
    [allPool, otherViewKey]);
  const otherView = useMemo(() => (otherViewKey ? allPool.filter(d => otherViewKey.split('\u0000').includes(d.id)) : []),
    [allPool, otherViewKey]);
  const svMinLen = useBrowserStore(s => s.svMinLen);
  const qcfail = useBrowserStore(s => Boolean(s.showQcFailReads));
  // Every read filter the scans and Find read under (3.1.3: Min footprints' threshold, footprint quality, spanning
  // too, as the requests carry them): a change counts as unscanned and asks again.
  const identity = useBrowserStore(s => JSON.stringify([pool.map(d => variantScanIdentity(s, d.id)), s.minFootprints === -1, s.svConflictOptions,
    signalFilterUrl('/api/variants/find')]));
  // Find's requests (its counts, pooled SNP scans, and linkage, graph carriers included) follow the workspace read
  // settings as the server confirmed them (quality filters, legacy inference, read-end cutoff), including changes
  // made in another window (3.1.5 readSettingsJoin).
  const workspaceKey = useWorkspaceSettingsKey();
  const findIdentity = `${identity}|ws:${workspaceKey}`;
  const params: SnpParams = state.params;
  // The one effective policy (the shared tiers + the read track's duplicate / QC-fail toggles) and the clip-conflict
  // options: Find's counts, its Δ / q and linkage read the same reads as the scans, the lens and the read panels.
  const policy = useEffectiveEvidencePolicy(state.policy);
  const conflictOptions = useBrowserStore(s => s.svConflictOptions);
  const kind = state.findKind;
  const snpKinds = kind === 'all' || kind === 'snps' || kind === 'indels';

  // The view's reads first: Find and the pool's scans wait for them (background work, fixtures/navperf.ts).
  const readsReady = useViewReadsReady();
  // Each pooled dataset's displayed reads (its panel's subset; [] an empty one): the scans and
  // Find read them, never the whole dataset behind a Keep only (Codex audit 63 G4 #5).
  const readIdsKey = useBrowserStore(s => {
    if (!region) return '{}';
    // (every pooled dataset's, lifted and graph-read ones too: their counts read the same subset; G6 #1)
    return JSON.stringify(cohortReadIds(s, pool.map(d => d.id)));
  });
  const readIds = useMemo(() => JSON.parse(readIdsKey) as Record<string, string[]>, [readIdsKey]);
  // ... and each one's reads hidden with Hide read (G5 #1): never counted, listed or scanned.
  const hiddenRev0 = useReadCohortRevision();
  const hiddenKey = useMemo(() => {
    const all = hiddenReadsByDataset(useBrowserStore.getState());
    return JSON.stringify(Object.fromEntries(pool.filter(d => all[d.id]?.length).map(d => [d.id, [...all[d.id]].sort()])));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hiddenRev0, pool]);
  const hiddenReads = useMemo(() => JSON.parse(hiddenKey) as Record<string, string[]>, [hiddenKey]);
  const poolScans = usePoolSnpScans({ pool, primary: scope?.primaryCovers ? datasetId : '', region, params, duplicates, qcfail, identity: findIdentity,
    auto: state.autoScan, active: snpKinds, ready: readsReady, genome: scope?.genome ?? null, readIds });
  const latest = useVariantsStore(s => JSON.stringify(pool.map(d => s.latest[d.id] ?? '')));
  const find = useVariantFind({ region, datasets: pool.map(d => d.id), policy, minLen: svMinLen, params, duplicates, qcfail,
    failing: !state.passingOnly, identity: findIdentity, conflictOptions, genome: scope?.genome ?? null, readIds, hiddenReads }, `${poolScans.revision}|${latest}`, readsReady);
  const data = find.data;
  // A pooled dataset Find found no scan of (the server let it go) while Auto is on: scanned again, once per answer
  // (Codex audit 63 D-18).
  // Each dataset is scanned again at most once per request identity (the primary too: its own result can outlive the
  // server's copy), so scans that evict each other never loop; one still missing after that is said (G4 #12).
  const rescanned = useRef<Map<string, number>>(new Map());
  const [cacheMiss, setCacheMiss] = useState<string[]>([]);
  // (the whole scan identity: a read subset, hidden reads, or workspace read settings are another scan, G5 #16)
  const attemptKey = JSON.stringify([data?.region ?? null, params, duplicates, qcfail, findIdentity, scope?.genome ?? null, readIdsKey, hiddenKey]);
  useEffect(() => { rescanned.current = new Map(); setCacheMiss([]); }, [attemptKey]);
  useEffect(() => {
    if (!data || find.stale || !state.autoScan || !snpKinds || poolScans.scanning) return;
    const gone = data.datasets.filter(d => d.sources.snp?.status === 'not_scanned' && pool.some(p => p.id === d.dataset_id && p.kind === 'native'))
      .map(d => d.dataset_id);
    const fresh = gone.filter(id => !rescanned.current.has(id));
    const stuck = gone.filter(id => rescanned.current.has(id));
    setCacheMiss(prev => (JSON.stringify(prev) === JSON.stringify(stuck) ? prev : stuck));
    if (!fresh.length) return;
    // (each marked when its scan starts, within this attempt identity: G5 #16)
    const attempts = rescanned.current;
    poolScans.rescan(fresh, id => { attempts.set(id, 1); });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, find.stale, state.autoScan, snpKinds, poolScans.scanning]);
  const columns = pool;
  const colour = (d: PoolDataset, i: number) => d.colour || FALLBACK_COLOURS[i % FALLBACK_COLOURS.length];
  const rowsAll = data?.rows ?? [];
  const chips = kindChips(pool, data);
  const shownKind = chips.some(c => c.key === kind) ? kind : 'all';
  const ofKind = rowsOfKind(rowsAll, shownKind);

  const selected = useBrowserStore(useShallow(s => s.selectedFeatures.filter(f => VARIANT_REF_KINDS.includes(f.kind)) as VariantRef[]));
  const isTicked = (row: FindRow) => rowSelected(row, pool, selected, ticksOn(state, row.chrom), rowsAll, (state as { selectedIn?: Record<string, string[]> }).selectedIn ?? {});
  // The focused row: the one the focus resolves to (its own records first, then its key: Codex r3 HIGH 1).
  const focusRow = useMemo(() => (state.focus ? resolveFindRow(rowsAll, state.focus).row : null), [rowsAll, state.focus]);
  // Weak SV calls (fewer than WEAK_SV_CARRIERS carriers in every dataset) fold away unless shown or ticked (audit VAR-4).
  const [showWeak, setShowWeak] = useState(false);
  const weak = (row: FindRow) => rowRefKind(row) === 'sv' && Object.values(row.cells).every(c => !cellHasCounts(c.sv) || c.sv.carriers < WEAK_SV_CARRIERS);
  const weakRows = ofKind.filter(r => weak(r) && !isTicked(r));
  const rows = showWeak ? ofKind : ofKind.filter(r => !weakRows.includes(r));

  // Δ and q (two or more datasets): the rows' per-read genotypes through the Differential engine (findDeltaQ.ts).
  const features = useMemo(() => deltaQFeatures(rowsAll, pool), [rowsAll, pool]);
  const featureKeys = useMemo(() => new Set(features.map(f => f.key)), [features]);
  // (A public server and the tour tab refuse the Differential engine: the Δ / q cells say so instead of asking.)
  const dqRefused = isPublicServerPage();
  // (each row compares only the datasets its rules read, against the first of them: G5 #18)
  const dq = useFindDeltaQ(findRunId(data), features, { datasets: pool.map(d => d.id), revision: JSON.stringify([policy, conflictOptions]), enabled: pool.length >= 2 && !find.stale && !dqRefused,
    perFeatureDatasets: true });
  const reference = pool[0];
  const others = pool.slice(1);

  const [menu, setMenu] = useState<{ row: FindRow; anchor: DOMRect } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const say = (text: string | null) => { setNotice(text); if (text) window.setTimeout(() => setNotice(n => (n === text ? null : n)), 8000); };
  const [linkage, setLinkage] = useState<Record<string, SvLinkage | 'loading' | { error: string }>>({});
  // Linkage is read from the displayed reads: any change of them (Min footprints, footprint quality, signal filters,
  // Spanning, a panel subset, Hide read, the policy) clears it, and an answer asked under the old reads is dropped.
  const hiddenRev = useReadCohortRevision();
  const linkageIdentity = JSON.stringify([scopeKey, policy, findIdentity, readIdsKey, hiddenRev, conflictOptions, params, duplicates, qcfail]);
  const linkageGen = useRef(linkageIdentity);
  useEffect(() => { linkageGen.current = linkageIdentity; setLinkage({}); }, [linkageIdentity]);

  const savedCount = useBrowserStore(s => savedDifferencesCount(s.differencesSession));
  const hubOn = useHubWorkspaceEnabled();
  const scanning = status.kind === 'scanning' || poolScans.scanning;
  const daf = scan?.mode === 'daf';
  const scans = useVariantsStore(s => s.scans);

  const loadLinkage = (row: FindRow) => {
    const sv = svAliasOf(row, pool);
    if (!sv) return;
    const key = row.variantKey;
    setLinkage(l => ({ ...l, [key]: 'loading' }));
    // The reads the row counted: Find's window and the dataset's displayed reads (never a split panel's source, which
    // the SVs tab reads whole; Codex audit 63 G5 #20). Its hidden reads go with the request (api.ts body).
    const target = region ? { datasetId: sv.datasetId, chrom: region.chrom, start: Math.floor(region.start), end: Math.ceil(region.end),
      ...(scope?.genome ? { genome: scope.genome } : {}), ...(readIds[sv.datasetId] ? { readIds: readIds[sv.datasetId] } : {}) }
      : svScanTarget(useBrowserStore.getState(), sv.datasetId);
    const asked = linkageGen.current;
    svLinkage(target, params, duplicates, sv, undefined, policy)
      .then(r => { if (linkageGen.current === asked) setLinkage(l => ({ ...l, [key]: r })); })
      .catch(err => { if (linkageGen.current === asked) setLinkage(l => ({ ...l, [key]: { error: String((err as Error)?.message ?? err).replace(/^API error \d+: /, '') } })); });
  };

  const menuItems = (row: FindRow) => {
    const refKind = rowRefKind(row);
    const sv = svAliasOf(row, pool);
    const snp = refKind === 'snp' ? snpAliasOf(row, pool) : null;
    const items: Parameters<typeof RowMenu>[0]['items'] = [
      { label: 'Go to', onClick: () => goToRow(row), testId: 'variants-find-goto' },
      { label: 'Copy', onClick: () => { void navigator.clipboard?.writeText(rowCopyText(row)).then(() => say('Copied.'), () => say(rowCopyText(row))); }, testId: 'variants-find-copy' },
      'sep',
    ];
    if (sv && region) {
      items.push({ label: 'Group in this panel', testId: 'variants-find-group', title: "Colour this dataset's reads in view by allele, in its read panel: carriers, reference, not informative",
        onClick: () => { void groupOrSplitSv(row, pool, region, policy, false).then(say); } });
      items.push({ label: 'Split into panels…', testId: 'variants-find-split', title: 'One read panel per allele group (carriers, reference…)',
        onClick: () => { void groupOrSplitSv(row, pool, region, policy, true).then(say); } });
    } else if (snp) {
      const inScan = Boolean(scan?.snps.some(s => s.id === snp.id));
      const why = inScan ? undefined : `Group and Split read this SNP in the selected dataset's scan; it is not called there`;
      items.push({ label: 'Group in this panel', testId: 'variants-find-group', disabled: !inScan || busy, title: why, onClick: () => onSnp([snp.id], 'group') });
      items.push({ label: 'Split into panels…', testId: 'variants-find-split', disabled: !inScan || busy, title: why, onClick: () => onSnp([snp.id], 'split') });
    }
    items.push({ label: 'Genotype ›', testId: 'variants-find-genotype', title: 'Select it and open Genotype: its genotype groups, with the other selected variants',
      onClick: () => genotypeOfRow(row, pool, rowsAll) });
    items.push({ label: 'Compare ›', testId: 'variants-find-compare', title: 'Compare its carriers with its non-carriers', onClick: () => compareRow(row, pool) });
    if (sv) {
      items.push('sep');
      if (sv.t === 'I') items.push({ label: 'Inspect reads', testId: 'variants-sv-lens', title: 'Inspect › Reads: its carrier reads in insertion coordinates (the insertion lens)', onClick: () => inspectRowReads(row, pool) });
      items.push({ label: 'Inspect difference', testId: 'variants-sv-inspect-difference', title: 'Inspect › Evidence: this SV read by read', onClick: () => inspectRowEvidence(row, pool) });
      // A FiberHMM-layer dataset: SV–SNP linkage needs the BAM for now (as 3.2.0's SVs tab: disabled, saying why).
      const layered = hasVariantLayers(datasets.find(d => d.id === sv.datasetId) as Parameters<typeof hasVariantLayers>[0]);
      items.push({ label: 'SNP alleles', testId: 'variants-sv-linkage', disabled: layered,
        title: layered ? VARIANT_LAYER_NEEDS_BAM : "Which SNP alleles the carriers have and the reference reads don't (or the other way round)", onClick: () => loadLinkage(row) });
    }
    return items;
  };

  const summary = (() => {
    if (!data) return null;
    const parts: string[] = [];
    const sv = data.datasets.filter(d => d.sources.sv?.status === 'computed');
    if (sv.length) parts.push(`SVs: all reads in view (${sv.length === 1 ? sv[0].label : `${sv.length} datasets`})`);
    const diff = data.datasets.filter(d => d.sources.diff?.status === 'computed');
    if (diff.length) parts.push(`Differences: ${diff.map(d => d.label).join(', ')}`);
    if (data.graph?.status === 'computed') parts.push('Graph bubbles: registered package covering this view');
    else if (data.graph?.status === 'host_only') parts.push('Graph bubbles: on the host computer only');
    const unscanned = data.datasets.filter(d => d.sources.snp?.status === 'not_scanned');
    if (unscanned.length) parts.push(`SNPs not scanned yet: ${unscanned.map(d => d.label).join(', ')}`);
    return parts.join(' · ');
  })();

  const selectionChips = [
    ...selected.map(f => ({ key: `${f.kind}|${f.source}|${f.id}`, label: f.label ?? f.id, colour: f.colour ?? PINK,
      remove: () => { const st = useBrowserStore.getState(); st.setSelectedFeatures(st.selectedFeatures.filter(x => x !== f)); } })),
    // A channel tick per chromosome it was made on (Codex audit 63 m1 #5): removing one keeps the other's.
    ...state.selected.flatMap(id => (state.selectedOn?.[id]?.length ? state.selectedOn[id] : [null]).map(chrom => ({ id, chrom })))
      .filter(({ id, chrom }) => !selected.some(f => (f.kind as string) === 'var-snp' && f.id.endsWith(`:${id}`)
        && (!chrom || !f.chrom || sameChrom(f.chrom, chrom)))).map(({ id, chrom }) => ({
      key: `snp|${chrom ?? ''}|${id}`, label: `SNP ${chrom ? `${chrom}:` : ''}${(Number(id.split(':')[0]) + 1).toLocaleString()}`, colour: '#e11d48',
      remove: () => updateVariantsState(withTicksOn(state, chrom, ticksOn(state, chrom).filter(x => x !== id))) })),
  ];
  const nSelected = selectionChips.length;

  const kindTestId = shownKind === 'svs' ? 'variants-svs' : shownKind === 'insertions' ? 'insertion-lens-list' : shownKind === 'snps' ? 'variants-snps' : 'variants-find-pool';

  return (
    <div className="flex min-h-full flex-col text-[12px]" data-testid="variants-find" data-find-kind={shownKind} data-stale={find.stale || undefined}>
      <div className="flex flex-col gap-1.5 px-3 pt-2">
        {/* Kind chips: a kind appears when its source exists (3.2.0's Show All / SNPs / Indels: variants-kind-filter). */}
        <div data-testid="variants-kind-filter">
        <div className="flex flex-wrap items-center gap-1" role="group" data-testid="variants-kind" aria-label="Kinds of variant">
          {chips.map(c => {
            const on = c.key === shownKind;
            return (
              <button key={c.key} type="button" aria-pressed={on} data-variants-kind={c.key} data-testid={`variants-kind-${c.key}`} title={c.title}
                onClick={() => showVariantsPlace({ tab: 'find', findKind: c.key })}
                className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${on ? 'border-[#db2777] bg-rose-50 text-[#be185d] dark:bg-rose-900/30 dark:text-rose-200' : 'border-slate-200 bg-white text-ink-secondary hover:bg-slate-50 dark:border-slate-700 dark:bg-transparent dark:hover:bg-white/5'}`}>
                {c.label}{c.count != null && <span className="ml-1 tabular-nums">{c.count}</span>}
              </button>
            );
          })}
        </div>
        </div>
        {/* SNP scan, Filters ▸, Evidence ▸, Saved (n), Refresh. */}
        <div className="flex flex-wrap items-start gap-2">
          <AnalysisButton variant="primary" theme="rose" onClick={() => { onScan(); poolScans.scanAll(); }} disabled={scanning} data-testid="variants-scan"
            title="Find the SNPs in view in every aligned dataset (allele counts per position from the reads)">
            {scanning ? 'Scanning…' : 'Scan SNPs'}
          </AnalysisButton>
          {scanning && <AnalysisButton onClick={() => { onCancel(); poolScans.cancel(); }} data-testid="variants-scan-cancel">Cancel</AnalysisButton>}
          <label className="flex items-center gap-1 self-center cursor-pointer" title="Scan again when the view changes (after a short pause; a scan still running is cancelled)">
            <input type="checkbox" checked={state.autoScan} onChange={e => updateVariantsState({ autoScan: e.target.checked })} data-testid="variants-auto" />
            Auto
          </label>
          <Fold label="Filters" testId="variants-filters-fold"
            summary={`MAF ≥ ${params.min_maf.toFixed(2)} · depth ≥ ${params.min_depth}${params.both_strands ? ' · both strands' : ''} · ${params.mode === 'daf' ? 'DAF-safe' : params.mode === 'basecall' ? 'basecalls' : 'data auto'}`}>
            <div className="flex flex-col gap-1.5">
              <SnpFilterFields params={params} setParams={patch => updateVariantsState({ params: { ...params, ...patch } })} />
              <label className="flex items-center gap-1 cursor-pointer text-ink-muted">
                <input type="checkbox" checked={!state.passingOnly} onChange={e => updateVariantsState({ passingOnly: !e.target.checked })} data-testid="variants-show-failing" />
                Show calls failing a filter
              </label>
            </div>
          </Fold>
          <Fold label="Evidence" testId="variants-evidence"
            summary={[policy.includePutative ? '+ putative' : 'confirmed only', policy.includeConflicting ? '+ conflicting' : '', policy.includeAmbiguous ? '+ ambiguous' : ''].filter(Boolean).join(' ')}>
            <EvidenceBoxes />
          </Fold>
          <AnalysisButton disabled={savedCount === 0} onClick={openSavedDifferences} data-testid="variants-find-saved"
            title={savedCount ? 'The saved difference splits of this session and their relinking' : 'No saved difference splits in this session'}>
            Saved ({savedCount})
          </AnalysisButton>
          <span className="flex-1" />
          <AnalysisButton variant="quiet" onClick={find.refresh} data-testid="variants-find-refresh">Refresh</AnalysisButton>
        </div>
        {/* What was read: the SNP scan, the SVs, differences and graph bubbles. */}
        <div className="flex flex-col gap-0.5 text-[11px] text-ink-muted" data-testid="variants-find-sources">
          {scan && (
            <span data-testid="variants-summary">
              SNP scan ({getDatasetDisplayLabel(datasets.find(d => d.id === scan.dataset_id) as never)}): {scanSummary(scan, state.passingOnly)}
              {scan.reference === 'none' && <span> · no reference loaded: the major allele stands in for “ref”</span>}
              {daf && scan.reference === 'none' && (
                <span className="text-amber-700 dark:text-amber-300" data-testid="variants-daf-noref"> · without the reference the reads’
                  conversion directions are unknown, so no C&gt;T / G&gt;A call can be DAF-safe: load the genome</span>
              )}
              {daf && <span className="text-amber-700 dark:text-amber-300" data-testid="variants-daf-note"> · DAF-seq: C&gt;T / G&gt;A calls must show on both conversion directions to be DAF-safe</span>}
            </span>
          )}
          {summary && <span>{summary}</span>}
          {status.kind === 'too-wide' && <span data-testid="variants-too-wide">{status.message}</span>}
          {status.kind === 'error' && <span className="text-red-600 dark:text-red-400" role="alert">{status.message}</span>}
          {poolScans.error && <span className="text-red-600 dark:text-red-400" role="alert">{poolScans.error}</span>}
          {cacheMiss.length > 0 && <span data-testid="variants-find-cache-miss">
            {cacheMiss.map(id => pool.find(p => p.id === id)?.label ?? id).join(', ')}: the server let {cacheMiss.length > 1 ? 'these scans' : 'this scan'} go again
            (too many scans held at once here); Scan reads {cacheMiss.length > 1 ? 'them' : 'it'} again</span>}
          {find.error && <span className="text-red-600 dark:text-red-400" role="alert" data-testid="variants-find-error">{find.error}</span>}
          {find.stale && <span role="status" data-testid="variants-svs-refreshing">Finding the variants of this view… (the rows below are of the previous view)</span>}
          {scope?.genome && <span>This panel shows another reference: Find lists the variants of the main reference's views.</span>}
          {otherView.length > 0 && <span data-testid="variants-find-other-view">
            {otherView.map(d => d.label).join(', ')}: shown on another view; with Spanning reads only, Find reads the datasets
            shown on this view (link the panels or go to the same view)</span>}
        </div>
        <div className="min-h-[16px] break-words text-[11px] text-ink-muted" data-testid="variants-svs-notice" role="status">{notice ?? outerNotice ?? ''}</div>
      </div>

      <div className="flex-1 px-3" data-testid={kindTestId}>
        {scope?.split && (
          <div className="text-[11px] text-ink-muted" data-testid="variants-svs-split-source">The selected split panel's reads, at the locus they were split from</div>
        )}
        {!pool.length && <div className="text-ink-muted">Open a BAM (or a lifted assembly) to find its variants.</div>}
        {pool.length > 0 && !data && !find.error && <div className="text-ink-muted">Looking for variants in view…</div>}
        {data && rows.length === 0 && (
          <div className="text-ink-muted" data-testid="variants-find-empty">
            {rowsAll.length ? `No ${shownKind === 'all' ? 'variants' : chips.find(c => c.key === shownKind)?.label.toLowerCase()} in view: show All.` : 'No variants in view.'}
          </div>
        )}
        {rows.length > 0 && (
          <div className="overflow-x-auto" data-testid={shownKind === 'svs' ? 'variants-sv-list' : undefined} data-stale={shownKind === 'svs' && find.stale ? 'true' : undefined}>
            <table className="w-full text-left text-[11px]" data-testid="variants-table" data-stale={find.stale || undefined}>
              <thead className="text-ink-muted">
                <tr>
                  <th className="w-5" />
                  <th className="px-1 font-medium">Variant</th>
                  <th className="px-1 font-medium">Seen as</th>
                  {columns.map((d, i) => (
                    <th key={d.id} className="px-1 font-medium" data-testid="variants-find-column" data-dataset={d.id} data-kind={d.kind}
                      title={d.kind === 'lifted' ? `${d.label}: a lifted assembly (its differences and graph bubbles; not SNP-scanned)` : `${d.label}: aligned reads (SNP scan, SV carriers)`}>
                      <span className="flex items-center gap-1">
                        <span className="inline-block h-2 w-2 rounded-sm" style={{ background: colour(d, i) }} aria-hidden="true" />
                        <span className="truncate max-w-[9rem]">{d.label}</span>
                      </span>
                      <span className="block text-[10px] font-normal">{d.kind === 'lifted' ? 'lifted' : 'aligned'}</span>
                    </th>
                  ))}
                  {reference && others.map(d => (
                    <DeltaQHeader key={`dq${d.id}`} datasetLabel={`${d.label} vs ${reference.label}`} referenceLabel={reference.label} />
                  ))}
                  <th className="w-6" />
                </tr>
              </thead>
              <tbody>
                {rows.slice(0, FIND_MAX_ROWS).map(row => {
                  const refKind = rowRefKind(row);
                  const sv = refKind === 'sv' ? svAliasOf(row, pool) : null;
                  const snp = refKind === 'snp' ? snpAliasOf(row, pool) : null;
                  const ticked = isTicked(row);
                  const focused = focusRow === row;
                  const label = rowLabel(row);
                  const testId = sv ? 'variants-sv' : snp ? 'variants-row' : 'variants-find-row';
                  const firstSv = sv ? pool.find(d => cellHasCounts(row.cells[d.id]?.sv)) : undefined;
                  const svCell = firstSv ? row.cells[firstSv.id]?.sv : undefined;
                  const link = linkage[row.variantKey];
                  return [
                    <tr key={row.variantKey} data-testid={testId} data-find-row={row.variantKey} data-kind={row.kind}
                      data-sv={sv ? `${sv.t}:${sv.ref}:${sv.len}` : undefined} data-snp={snp?.id} data-selected={ticked || undefined}
                      data-focused={focused || undefined} data-weak={weak(row) || undefined} aria-selected={ticked} tabIndex={0}
                      title="Click: inspect it (Inspect); tick: select it (the shared selection)"
                      className={`cursor-pointer border-t border-slate-200 dark:border-slate-700 ${focused ? 'bg-emerald-50/70 dark:bg-emerald-900/20' : ticked ? 'bg-rose-50 dark:bg-rose-900/20' : 'hover:bg-slate-50 dark:hover:bg-white/5'}`}
                      onClick={() => inspectRow(row, pool)}
                      onKeyDown={e => {
                        if (e.target !== e.currentTarget) return;
                        if (e.key === 'Enter') { e.preventDefault(); inspectRow(row, pool); }
                        if (e.key === ' ') { e.preventDefault(); toggleRow(row, pool, rowsAll); }
                      }}>
                      <td className="py-1" onClick={e => e.stopPropagation()}>
                        <input type="checkbox" checked={ticked} onChange={() => toggleRow(row, pool, rowsAll)} aria-label={`Select ${label}`}
                          data-testid={sv ? 'variants-sv-select' : 'variants-find-select'} data-find-select={row.variantKey} />
                      </td>
                      <td className="px-1 py-1">
                        <span className="block whitespace-nowrap font-semibold text-ink" data-testid={sv ? 'variants-sv-name' : 'variants-find-name'}>{label}</span>
                        <span className="block tabular-nums text-ink-muted">{rowPosition(row)}</span>
                        {snp && <DafSafe scan={scans[snp.scanKey]} id={snp.id} />}
                      </td>
                      <td className="px-1"><Badges row={row} pooled={couldMatch(row, pool)} /></td>
                      {columns.map((d, i) => (
                        <Cell key={d.id} row={row} dataset={d} colour={colour(d, i)} maxCounts={data?.max_counts}
                          testId={sv && firstSv?.id === d.id ? 'variants-sv-carriers' : undefined} />
                      ))}
                      {reference && others.map(d => (
                        <DeltaQCell key={`dq${d.id}`} dataset={d.id} value={dq.cellsFor(row.variantKey)[d.id]}
                          againstLabel={(a => (a ? pool.find(p => p.id === a)?.label ?? a : undefined))(dq.cellsFor(row.variantKey)[d.id]?.against)}
                          pending={!dqRefused && featureKeys.has(row.variantKey) && dq.loading}
                          missing={dqRefused ? DQ_REFUSED : featureKeys.has(row.variantKey)
                            ? (graphRuledDatasets(row, pool).has(d.id) || graphRuledDatasets(row, pool).has(pool[0]?.id ?? '') ? GRAPH_RULE_DQ_REASON : dq.error ?? 'not testable')
                            : noDeltaQReason(row, pool)} />
                      ))}
                      <td className="px-1 text-right" onClick={e => e.stopPropagation()}>
                        <button type="button" aria-label={`Actions for ${label}`} aria-haspopup="menu" data-testid="variants-find-row-menu"
                          title={svCell && cellHasCounts(svCell) ? svCarriersText(svCell.tiers?.confirmed ?? svCell.carriers, svCell.informative ?? svCell.n) : 'Go to, Copy, Group / Split, Genotype, Compare'}
                          className="rounded px-1.5 text-[14px] leading-4 text-ink-muted hover:bg-slate-100 dark:hover:bg-white/10"
                          onClick={e => setMenu({ row, anchor: (e.currentTarget as HTMLElement).getBoundingClientRect() })}>⋯</button>
                      </td>
                    </tr>,
                    link ? (
                      <tr key={`${row.variantKey}-link`} className="border-0">
                        <td />
                        <td colSpan={3 + columns.length + others.length}>
                          {link === 'loading' && <div className="text-ink-muted">Comparing the carriers' and reference reads' SNP alleles…</div>}
                          {typeof link === 'object' && 'error' in link && <div className="text-red-600 dark:text-red-400">{link.error}</div>}
                          {typeof link === 'object' && 'snps' in link && <LinkageResult link={link} stale={find.stale} />}
                        </td>
                      </tr>
                    ) : null,
                  ];
                })}
              </tbody>
            </table>
            {rows.length > FIND_MAX_ROWS && <div className="mt-1 text-ink-muted">First {FIND_MAX_ROWS} of {rows.length.toLocaleString()} shown; zoom in for the rest.</div>}
          </div>
        )}
        {weakRows.length > 0 && (
          <button type="button" className="mt-1 self-start text-[11px] text-ink-muted underline decoration-dotted" onClick={() => setShowWeak(v => !v)}
            aria-expanded={showWeak} data-testid="variants-sv-weak-toggle">
            {showWeak ? 'Hide' : 'Show'} {weakRows.length} weak call{weakRows.length === 1 ? '' : 's'} (fewer than {WEAK_SV_CARRIERS} carriers)
          </button>
        )}
        {rows.length > 0 && (
          <p className="mt-2 text-[11px] text-ink-muted" data-testid="variants-find-note">
            One row per variant: the same insertion seen on the SV row, as a live-lift difference and as a graph bubble is one row,
            matched by boundary and length. Tick = select (the shared selection); click = Inspect. Columns: carrier share (SVs,
            differences, graph bubbles) or MAF (SNPs) with n. A sample's aligned and lifted datasets are separate columns: SNP scans
            and SV carriers come from aligned reads, differences and graph bubbles from the lifted one; a cell not computed says so.
            {others.length > 0 && ' Δ and q: each dataset against the first, from the reads\' genotype at the variant (the Differential engine); they follow Evidence ▸, as the cells do.'}
          </p>
        )}
      </div>

      {/* The selection: Genotype ›, Compare ›, Show in Hub. */}
      <div className="sticky bottom-0 mt-2 flex flex-wrap items-center gap-1.5 border-t border-rose-200 bg-rose-50/90 px-3 py-1.5 backdrop-blur dark:border-rose-800/50 dark:bg-rose-950/60"
        data-testid="variants-find-footer" data-selected={nSelected}>
        <span className="font-semibold text-ink" data-testid="variants-selected">{nSelected ? `${nSelected} selected` : 'None selected'}</span>
        <span className="flex min-w-0 flex-1 flex-wrap items-center gap-1">
          {selectionChips.map(c => (
            <span key={c.key} className="inline-flex items-center gap-1 rounded border border-slate-200 bg-white px-1.5 text-[11px] dark:border-slate-700 dark:bg-slate-900" data-testid="variants-find-chip">
              <span className="inline-block h-2 w-2 rounded-sm" style={{ background: c.colour }} aria-hidden="true" />
              {c.label}
              <button type="button" aria-label={`Unselect ${c.label}`} className="text-ink-muted hover:text-ink" onClick={c.remove}>×</button>
            </span>
          ))}
          {!nSelected && <span className="truncate text-[11px] text-ink-muted" title="Tick variants to group, split or compare their reads">Tick variants to select them</span>}
        </span>
        <AnalysisButton variant="soft" theme="rose" disabled={!nSelected} data-testid="variants-to-genotype"
          title="Genotype: split the reads into panels or group them in this panel by the selected variants' alleles"
          onClick={() => showVariantsPlace({ tab: 'genotype' }, { combo: { ...state.combo, source: 'selected' } })}>Genotype ›</AnalysisButton>
        <AnalysisButton disabled={!nSelected} data-testid="variants-to-compare" title="Compare carriers with non-carriers"
          onClick={() => compareSelection(rowsAll, pool)}>Compare ›</AnalysisButton>
        <AnalysisButton data-testid="variants-to-hub" disabled={!nSelected}
          title={hubOn ? 'The Feature hub with this selection (H)' : 'The Feature hub panel with this selection'}
          onClick={() => { if (hubOn) setWorkspace('hub'); else openDockedHub(); }}>
          Show in Hub {hubOn && <kbd className="ml-0.5 rounded border border-slate-300 px-1 text-[10px] dark:border-slate-600">H</kbd>}
        </AnalysisButton>
      </div>
      {menu && <RowMenu anchor={menu.anchor} onClose={() => setMenu(null)} items={menuItems(menu.row)} />}
    </div>
  );
}
