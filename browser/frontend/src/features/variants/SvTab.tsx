import { signalFilterUrl } from '../../utils/signalFilters';
import { selectNativeDifference } from '../differences/selection';
import { svScanTarget, svSourcePanel, variantScanIdentity } from './scanTarget';
import { useWorkspaceSettingsKey } from './workspaceSettingsKey';
/**
 * The Variants panel's SVs tab: the deletion and insertion clusters in view (as the SV band clusters them), with the
 * actions the reads' SV menu has (split the reads by the SV's allele, in this panel or into panels; open an insertion
 * in the lens), and which SNP alleles travel with each SV (its carriers vs its reference reads at every SNP).
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { svLinkage, svsInView, type SnpParams, type SvClusterInView, type SvLinkage } from './api';
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { readPolicyKeyOf } from '../../utils/readPolicyKey';
import { useSplitPanelStore } from '../../stores/splitPanelStore';
import { svAlleleAction } from './genotypeActions';
import { SV_GROUP_SPLIT_NOTE, svFeatureIs, svFeatureRef, toggleSvFeature } from './svFeatures';
import { svAlleleLabel } from '../../components/tracks/read-track/svDrawing';
import { targetForCluster } from '../insertion/insertionLensModel';
import { hasVariantLayers } from '../fiberhmmLayers/model';
import { VARIANT_LAYER_NEEDS_BAM } from './CombosTab';
import { openInsertionLens } from '../insertion/insertionLensTarget';
import { AnalysisButton, CheckboxRow } from '../../components/controls/shared';
import { panelForDataset } from './useSnpScan';
import { policyOf, showVariantsPlace, updateVariantsPolicy, useVariantsPanelState } from './variantsState';
import { SvComboBar } from './SvComboBar';
import { useEvidenceSubject } from './inspectEvidence';
import { formatShare } from '../../utils/denominators';
import { formatPctInterval } from '../../utils/proportionInterval';

function pct(x: number) { return `${Math.round(x * 100)}%`; }

/**
 * "3,267 confirmed of 3,600 informative reads · 91% (95% CI 90–92%)": confirmed carriers (the Differences/SV tiers:
 * confirmed, putative, conflicting) of the informative reads (round 2, N17: "3,267 of 3,600 carriers" called the
 * informative reads carriers).
 */
export function svCarriersText(carriers: number, informative: number): string {
  return `${carriers.toLocaleString()} confirmed of ${informative.toLocaleString()} informative read${informative === 1 ? '' : 's'} · ${formatPctInterval(carriers, informative)}`;
}

/** SV calls with fewer carriers than this are weak: folded under "Show weak calls" (audit VAR-4). */
export const WEAK_SV_CARRIERS = 3;

/** The calls listed, and the weak ones folded away (unless shown, or selected). */
export function splitWeakSvs<T extends { support: number; putative?: number; ambiguous?: number; conflicting?: number }>(clusters: T[], showWeak: boolean, isSelected: (c: T) => boolean = () => false, includePutative = true, includeAmbiguous = false, includeConflicting = false): { shown: T[]; weak: number } {
  const weak = clusters.filter(c => c.support + (includePutative ? c.putative ?? 0 : 0) + (includeAmbiguous ? c.ambiguous ?? 0 : 0) + (includeConflicting ? c.conflicting ?? 0 : 0) < WEAK_SV_CARRIERS && !isSelected(c));
  return { shown: showWeak ? clusters : clusters.filter(c => !weak.includes(c)), weak: weak.length };
}


/** The evidence boxes (the one policy): the classic SVs tab's three lines, and Find's Evidence ▸ fold. */
export function EvidenceBoxes({ className }: { className?: string }) {
  const policy = policyOf(useVariantsPanelState() ?? {});
  return (
    <div className={className ?? 'flex flex-col gap-0.5'} data-testid="variants-evidence-boxes">
      <label><input type="checkbox" checked={policy.includePutative} onChange={e => updateVariantsPolicy({ includePutative: e.target.checked })} /> Include putative carriers (uncheck for confirmed only)</label>
      <label title="A substantial part of the supporting clip aligns elsewhere"><input type="checkbox" checked={policy.includeConflicting} onChange={e => updateVariantsPolicy({ includeConflicting: e.target.checked })} /> Include conflicting carriers (clip aligns elsewhere)</label>
      <label><input type="checkbox" checked={policy.includeAmbiguous} onChange={e => updateVariantsPolicy({ includeAmbiguous: e.target.checked })} /> Include ambiguous carriers</label>
    </div>
  );
}

/**
 * The SVs list. `layout` 'find' (3.2.1, Find › SVs): the evidence boxes are Find's Evidence ▸ fold and the combined
 * split's bar is on Genotype; an insertion's lens opens Inspect › Reads, "Inspect difference" Inspect › Evidence.
 * 'classic' (3.2.0, `?variants_classic=1`): all of it on the tab, as before.
 */
export function SvTab({ datasetId: chosen, params, duplicates, layout = 'classic' }: { datasetId: string; params: SnpParams; duplicates: boolean; layout?: 'classic' | 'find' }) {
  const classic = layout === 'classic';
  useSplitPanelStore(s => s.reads);
  // After "Split into panels" the SVs of all the reads the split was made from (scanTarget.ts svSourcePanel): the
  // selected Reference panel has no carriers, and insert-expanded Carriers are a dataset without the insertion.
  const targetKey = useBrowserStore(s => JSON.stringify(svScanTarget(s, chosen)));
  const target = JSON.parse(targetKey) as ReturnType<typeof svScanTarget>;
  const { chrom, start, end, datasetId } = target;
  const sourcePanelId = useBrowserStore(s => svSourcePanel(s, chosen)?.panelId ?? null);
  useReadActionsStore(s => s.excludedReadIds);   // (Hide read is part of the identity: G6 #3)
  const identity = useBrowserStore(s => variantScanIdentity(s, datasetId));
  const svMinLen = useBrowserStore(s => s.svMinLen);
  const qcfail = useBrowserStore(s => Boolean(s.showQcFailReads));
  const uncalled = useBrowserStore(s => s.minFootprints === -1);
  // The whole read policy (audit 63 B-M7: a threshold 0→5 or footprint-quality change left the listing current).
  const policyKey = useBrowserStore(readPolicyKeyOf);
  // FiberHMM var / sv layers: SV–SNP linkage needs the BAM for now (the button is disabled, and says why).
  const layered = useBrowserStore(s => hasVariantLayers(s.datasets.find(d => d.id === datasetId)));
  const [clusters, setClusters] = useState<SvClusterInView[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const policy = policyOf(useVariantsPanelState() ?? {});
  const { includePutative, includeConflicting, includeAmbiguous } = policy;
  const conflictOptions = useBrowserStore(s => s.svConflictOptions);
  const [linkage, setLinkage] = useState<Record<string, SvLinkage | 'loading' | { error: string }>>({});
  const [refresh, setRefresh] = useState(0);
  const evidencePolicy = JSON.stringify([includePutative, includeAmbiguous, includeConflicting, conflictOptions]);
  const currentEvidencePolicy = useRef(evidencePolicy);
  currentEvidencePolicy.current = evidencePolicy;
  useEffect(() => { setLinkage({}); }, [evidencePolicy]);
  // What the listed SVs were found for: while a refresh for another view (or dataset, or setting) is on its way, the
  // rows are of the old view and their actions would act on it under the new one: shown, but greyed and not
  // actionable (round 2, N16).
  // Every read filter the scan request carries (3.1.3: Min footprints' threshold, footprint quality, spanning too),
  // and the whole read policy (layer-quality rules and Max gap too; audit 63 B-M7).
  const filtersKey = useBrowserStore(() => signalFilterUrl('/api/sv/scan'));
  const workspaceKey = useWorkspaceSettingsKey();
  const viewKey = JSON.stringify([targetKey, identity, svMinLen, duplicates, qcfail, uncalled, conflictOptions, filtersKey, policyKey, workspaceKey]);
  const currentView = useRef(viewKey);
  currentView.current = viewKey;
  const [loadedFor, setLoadedFor] = useState<string | null>(null);
  const stale = clusters !== null && loadedFor !== viewKey;
  // SVs selected as features (here or shift-click in the SV row): the combined split.
  const selectedSvs = useBrowserStore(useShallow(s => s.selectedFeatures.filter(f => f.kind === 'sv' && f.datasetId === datasetId)));
  const isSelected = (c: SvClusterInView) => selectedSvs.some(f => svFeatureIs(f, c, datasetId, chrom));
  const [showWeak, setShowWeak] = useState(false);

  useEffect(() => {
    if (!datasetId || !chrom) return;
    const ctrl = new AbortController();
    setError(null);
    const timer = window.setTimeout(() => {
      svsInView(target, svMinLen, duplicates, ctrl.signal)
        .then(r => { if (!ctrl.signal.aborted) { setClusters(r.clusters); setLinkage({}); setLoadedFor(viewKey); } })
        .catch(err => { if (!ctrl.signal.aborted) setError(String((err as Error)?.message ?? err).replace(/^API error \d+: /, '')); });
    }, 400);
    return () => { window.clearTimeout(timer); ctrl.abort(); };
    // (viewKey is these.)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [viewKey, refresh]);

  // Weak calls (fewer than WEAK_SV_CARRIERS carriers; aligner jitter around a real SV, mostly) fold away unless shown or ticked.
  const listed = clusters ? splitWeakSvs(clusters, showWeak, isSelected, includePutative, includeAmbiguous, includeConflicting) : { shown: [] as SvClusterInView[], weak: 0 };
  const panel = () => {
    const { panels } = useBrowserStore.getState();
    return (sourcePanelId ? panels.find(p => p.id === sourcePanelId) : undefined) ?? panelForDataset(panels, datasetId);
  };
  const splitHere = useCallback(async (c: SvClusterInView, thenPanels: boolean) => {
    const p = panel();
    if (!p) { setNotice('Open a read panel of this dataset first.'); return; }
    if (!thenPanels && p.collapsedBySplitGroup) { setNotice(SV_GROUP_SPLIT_NOTE); return; }
    const stateKey = p.stateKey ?? p.datasetId ?? p.id;
    // The one genotype action (Variants V5): its one-variant case is this SV split.
    const out = await svAlleleAction(thenPanels ? 'split' : 'group', 'sv-combo',
      {
        stateKey, datasetId, chrom, viewStart: start, viewEnd: end,
        ...(target.readIds !== undefined ? { readIds: target.readIds } : {}),
        ...(target.exactReadIds ? { exactReadIds: true } : {}),
        ...(target.filterGroups?.length ? { filterGroups: target.filterGroups } : {}),
        ...(target.excludeReadIds?.length ? { excludeReadIds: target.excludeReadIds } : {}),
        includePutative, includeAmbiguous, includeConflicting,
      }, c, thenPanels ? p.id : undefined);
    if (!out.ok) setNotice(`Could not split the reads: ${out.error ?? out.message ?? ''}`);
    else if (!thenPanels && out.message) setNotice(out.message);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [datasetId, sourcePanelId, chrom, start, end, targetKey, includePutative, includeAmbiguous, includeConflicting]);

  const loadLinkage = (c: SvClusterInView) => {
    const policy = evidencePolicy;
    setLinkage(l => ({ ...l, [c.id]: 'loading' }));
    svLinkage(target, params, duplicates, c, undefined, { includePutative, includeAmbiguous, includeConflicting })
      .then(r => { if (currentView.current === viewKey && currentEvidencePolicy.current === policy) setLinkage(l => ({ ...l, [c.id]: r })); })
      .catch(err => { if (currentView.current === viewKey && currentEvidencePolicy.current === policy) setLinkage(l => ({ ...l, [c.id]: { error: String((err as Error)?.message ?? err).replace(/^API error \d+: /, '') } })); });
  };

  return (
    <div className="px-3 py-2 flex flex-col gap-2 text-[12px]" data-testid="variants-svs">
      {classic && <EvidenceBoxes />}
      <div className="flex items-center gap-2">
        <span className="text-ink-muted flex-1">SVs of {svMinLen.toLocaleString()} bp or more in {chrom}:{Math.round(start).toLocaleString()}–{Math.round(end).toLocaleString()}
          {sourcePanelId && <span data-testid="variants-svs-split-source"> · all reads of the split panels</span>}</span>
        <AnalysisButton onClick={() => setRefresh(n => n + 1)}>Refresh</AnalysisButton>
      </div>
      {error && <div className="text-red-600 dark:text-red-400" role="alert">{error}</div>}
      {!clusters && !error && <div className="text-ink-muted">Looking for SVs in view…</div>}
      {stale && !error && (
        <div className="text-ink-muted" role="status" data-testid="variants-svs-refreshing">
          Finding the SVs of this view… (the list below is of the previous view)
        </div>
      )}
      {clusters && clusters.length === 0 && <div className="text-ink-muted">No SVs in view.</div>}
      {classic
        ? <SvComboBar datasetId={datasetId} policy={policy} notice={notice} onNotice={setNotice} where="svs-tab" />
        // (Find: the row actions' status line; the combined split's bar is on Genotype.)
        : <div className="min-h-[16px] break-words text-[11px] text-ink-muted" data-testid="variants-svs-notice" role="status">{notice ?? ''}</div>}
      {clusters && clusters.length > 0 && (
        <ul className="flex flex-col divide-y divide-slate-200 dark:divide-slate-700" data-testid="variants-sv-list"
          data-stale={stale ? 'true' : undefined} aria-busy={stale || undefined}
          aria-label={stale ? 'SVs of the previous view (refreshing)' : "SVs in view: tick to select for a combined split; each row's buttons act on that SV"}>
          {listed.shown.map(c => {
            const link = linkage[c.id];
            const label = svAlleleLabel(c.t, c.ref, c.len, chrom);
            return (
              <li key={c.id} className="py-1.5" data-testid="variants-sv" data-sv={`${c.t}:${c.ref}:${c.len}`} data-weak={c.support + (includePutative ? c.putative ?? 0 : 0) + (includeAmbiguous ? c.ambiguous ?? 0 : 0) + (includeConflicting ? c.conflicting ?? 0 : 0) < WEAK_SV_CARRIERS || undefined}>
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                  {/* The whole label (box, name, counts) ticks it, not only the box (audit Top 6 / VAR-2); the buttons stay out of it. */}
                  <CheckboxRow checked={isSelected(c)} onChange={() => toggleSvFeature(c, datasetId, chrom)} testId="variants-sv-select" className="min-w-0" disabled={stale}
                    title={classic ? 'Select for a combined split (2–4 SVs): the bar above, or the feature chip in the toolbar, groups or splits the reads by their genotype at the selected SVs; Combinations adds SNPs'
                      : 'Select (the shared selection): Genotype groups or splits the reads by their genotype at the selected SVs (2–4), with SNPs too; so does the feature chip in the toolbar'}
                    label={<>
                      <span className="font-medium" data-testid="variants-sv-name">{label}</span>{' '}
                      <span className="text-ink-secondary tabular-nums" data-testid="variants-sv-carriers"
                        title={`${formatShare(c.support, c.informative, 'informative reads carry it')} (all reads in view: carriers plus reads spanning it without it). The SV row above the reads counts the loaded reads only.`}>
                        {svCarriersText(c.support, c.informative)} · {c.putative ?? 0} putative · <span title="Supporting clip aligns elsewhere; excluded by default">{c.conflicting ?? 0} conflicting</span> · {c.ambiguous ?? 0} ambiguous
                      </span>
                    </>} />
                  <span className="flex-1" />
                  <AnalysisButton disabled={stale} onClick={() => void splitHere(c, false)} title="Colour this dataset's reads in view by allele, in its read panel: carriers, reference, not informative">Group in this panel</AnalysisButton>
                  <AnalysisButton disabled={stale} onClick={() => void splitHere(c, true)} title="One read panel per allele group (carriers, reference…)">Split into panels…</AnalysisButton>
                  <AnalysisButton disabled={stale} data-testid="variants-sv-inspect-difference"
                    title={classic ? 'The Difference inspector: this SV read by read' : 'Inspect › Evidence: this SV read by read'}
                    onClick={() => {
                      if (classic) { selectNativeDifference(c, datasetId, chrom, panel()?.id); return; }
                      useEvidenceSubject.getState().set({ cluster: c, datasetId, chrom, panelId: panel()?.id });
                      showVariantsPlace({ tab: 'inspect', view: 'evidence' }, { focus: svFeatureRef(c, datasetId, chrom) });
                    }}>Inspect difference</AnalysisButton>
                  {c.t === 'I' && (
                    <AnalysisButton variant="soft" theme="violet" data-testid="variants-sv-lens" disabled={stale}
                      title={classic ? 'The Insertion lens: its carrier reads in insertion coordinates' : 'Inspect › Reads: its carrier reads in insertion coordinates (the insertion lens)'}
                      onClick={() => openInsertionLens(targetForCluster(c, datasetId, chrom))}>
                      {classic ? 'Open in lens' : 'Inspect reads'}
                    </AnalysisButton>
                  )}
                  <AnalysisButton variant="soft" theme="rose" onClick={() => loadLinkage(c)} disabled={stale || link === 'loading' || layered} data-testid="variants-sv-linkage"
                    title={layered ? VARIANT_LAYER_NEEDS_BAM : "Which SNP alleles the carriers have and the reference reads don't (or the other way round)"}>
                    SNP alleles
                  </AnalysisButton>
                </div>
                {link === 'loading' && <div className="text-ink-muted mt-1">Comparing the carriers' and reference reads' SNP alleles…</div>}
                {link && typeof link === 'object' && 'error' in link && <div className="text-red-600 dark:text-red-400 mt-1">{link.error}</div>}
                {link && typeof link === 'object' && 'snps' in link && (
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
                )}
              </li>
            );
          })}
        </ul>
      )}
      {clusters && listed.weak > 0 && (
        <button type="button" className="self-start text-[11px] text-ink-muted underline decoration-dotted" onClick={() => setShowWeak(v => !v)}
          aria-expanded={showWeak} data-testid="variants-sv-weak-toggle">
          {showWeak ? 'Hide' : 'Show'} {listed.weak} weak call{listed.weak === 1 ? '' : 's'} (fewer than {WEAK_SV_CARRIERS} carriers)
        </button>
      )}
    </div>
  );
}
