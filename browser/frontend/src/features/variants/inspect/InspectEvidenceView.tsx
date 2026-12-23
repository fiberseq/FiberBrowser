/**
 * Inspect › Evidence (3.2.1, V4; mock 06): the Difference inspector's body docked (NativeInspector: observed bases,
 * Identify observed; AssemblyInspection; MoleculeCalls: load calls, highlight carriers, recomputed split, "Open detailed
 * workspace"; the evidence policy) and, for an SV, its SNP linkage ("Select the linked SNPs").
 *
 * The inspected difference is the page's one difference selection. A focus that has none yet (a Find row, a hub hit,
 * a restored session) selects it here: an SV through its native difference, a lift difference by its id among the
 * differences of its locus.
 */
import { useEffect, useRef, useState } from 'react';
import { useBrowserStore } from '../../../stores/browserStore';
import { AnalysisButton } from '../../../components/controls/shared';
import { DockedDifferenceInspector } from '../../differences/DifferenceInspector';
import { useDifferenceSelection } from '../../differences/selectionStore';
import { selectNativeDifference } from '../../differences/selection';
import { getDifferences } from '../../liveLift/api';
import { findLoadedDifference, rememberDifferences } from '../../liveLift/differenceCache';
import { liveLiftViewKey } from '../../liveLift/persistence';
import { svLinkage, type SvLinkage } from '../api';
import { useEvidenceSubject } from '../inspectEvidence';
import type { FindRow } from '../variantIdentity';
import { svClusterOfFeature, svMatches, svOfFeature } from '../svFeatures';
import { displayedReadIds, splitCohortSelected, svScanTarget } from '../scanTarget';
import { focusIsSelection } from '../variantsOpeners';
import { showVariantsPlace, type NormalizedVariantsState, type VariantRef } from '../variantsState';
import { hasVariantLayers } from '../../fiberhmmLayers/model';
import { VARIANT_LAYER_NEEDS_BAM } from '../CombosTab';
import { explicitReadFilterQuery } from '../../../utils/signalFilters';
import { spanningView } from '../../../api/features';
import { useReadCohortRevision } from '../genotypeActions';
import { useWorkspaceSettingsKey } from '../workspaceSettingsKey';

const pct = (v: number) => `${Math.round(v * 100)}%`;

/**
 * Select the focus's difference when none is inspected for it (once per focus). Returns the line to show while it has
 * none, and whether the page's inspected difference is this focus's (only then is the Difference inspector shown: a
 * difference inspected for another variant is never shown as this one's evidence).
 */
function useResolveFocusSelection(focusIn: VariantRef | undefined, row: FindRow | null): { problem: string | null; matches: boolean } {
  // A Find row's ref of a lift difference names the variant, not its dataset: its diff alias does (V3's Find).
  const alias = focusIn && (focusIn.kind as string) === 'var-diff' && !focusIn.datasetId
    ? row?.aliases.find(a => a.source === 'diff' && (a.dataset ?? a.datasetId) && a.id) : undefined;
  const focus = alias && focusIn ? { ...focusIn, id: String(alias.id), datasetId: String(alias.dataset ?? alias.datasetId), chrom: focusIn.chrom ?? row?.chrom } as VariantRef : focusIn;
  const selection = useDifferenceSelection(s => s.selection);
  const subject = useEvidenceSubject(s => s.subject);
  const tried = useRef<string>('');
  const [problem, setProblem] = useState<string | null>(null);
  const has = Boolean(focus && selection && selection.inspect !== false && focusIsSelection(focus, selection));
  useEffect(() => {
    if (!focus) return;
    if (!focus.datasetId || !focus.chrom) {
      setProblem((focus.kind as string) === 'var-diff' ? 'Finding which lifted dataset holds this difference…' : 'No dataset is named for this variant\'s evidence: inspect it from its dataset\'s reads, or from Find\'s SV row.');
      return;
    }
    const key = `${focus.kind}|${focus.id}|${focus.datasetId}`;
    // Once per focus: a difference inspected for it already (or cleared with its × since) is never selected again here.
    if (has) { tried.current = key; return; }
    if (tried.current === key) return;
    tried.current = key;
    setProblem(null);
    const sv = svClusterOfFeature(focus);
    if (sv) {
      const panelId = subject && subject.datasetId === focus.datasetId ? subject.panelId : undefined;
      const own = subject && subject.datasetId === focus.datasetId && svMatches(subject.cluster, sv) ? subject : null;
      if (!useBrowserStore.getState().panels.some(p => p.datasetId === focus.datasetId)) { setProblem('Open a read panel of its dataset to see its evidence.'); return; }
      // The focus's own cluster with its shape (a replacement stays one, also from a restored session: Codex r1 HIGH 2);
      // a ref of an older session without it takes the shape of this page's subject of the same SV, when there is one.
      const cluster = sv.ref_len == null && own?.cluster.ref_len != null && own.cluster.alt_len != null
        ? { ...sv, end: own.cluster.end, ref_len: own.cluster.ref_len, alt_len: own.cluster.alt_len } : sv;
      selectNativeDifference(cluster, focus.datasetId, focus.chrom, panelId);
      return;
    }
    if ((focus.kind as string) !== 'var-diff') return;
    const s = useBrowserStore.getState();
    const dataset = s.datasets.find(d => d.id === focus.datasetId);
    const panel = s.panels.find(p => p.contentType === 'dataset' && p.datasetId === focus.datasetId);
    const liftKey = dataset?.live_lift?.key ?? '';
    if (!dataset || !panel) { setProblem('Open a read panel of its dataset to see its evidence.'); return; }
    const select = () => {
      const difference = findLoadedDifference(focus.datasetId!, liftKey, focus.chrom!, { id: focus.id, hap: '', pos: focus.start ?? 0, kind: 'insertion' });
      if (!difference) return false;
      useDifferenceSelection.getState().select({ datasetId: focus.datasetId!, panelId: panel.id, viewKey: liveLiftViewKey(panel), chrom: focus.chrom!, difference });
      return true;
    };
    if (select()) return;
    const start = focus.start ?? 0;
    void getDifferences({ datasetId: focus.datasetId, liftKey, chrom: focus.chrom, start: Math.max(0, start - 2), end: (focus.end ?? start) + 3, minBp: 0 })
      .then(r => { rememberDifferences(r); if (!select()) setProblem('This difference is not in the lifted assembly\'s differences here now.'); })
      .catch(e => setProblem(`Could not load the difference: ${String(e?.message ?? e)}`));
  }, [focus?.kind, focus?.id, focus?.datasetId, focus?.chrom, has, subject]); // eslint-disable-line react-hooks/exhaustive-deps
  // A line kept from an earlier focus is not this one's.
  const problemKey = useRef<string>('');
  const key = focus ? `${focus.kind}|${focus.id}|${focus.datasetId ?? ''}` : '';
  if (problemKey.current !== key) { problemKey.current = key; if (problem !== null) setProblem(null); }
  return { problem, matches: has };
}

/** For an SV: which SNP alleles travel with it (3.2.0's Variants › SVs "SNP alleles", same testids). */
function SvLinkageCard({ focus, state, duplicates }: { focus: VariantRef; state: NormalizedVariantsState; duplicates: boolean }) {
  const sv = svOfFeature(focus)!;
  // (a selected split panel of the dataset: exactly its reads, as Inspect's carrier counts read them; Codex 321 r2 #12)
  const targetKey = useBrowserStore(s => {
    const ds = focus.datasetId ?? '';
    const t = svScanTarget(s, ds);
    const ids = splitCohortSelected(s, ds) ? displayedReadIds(s, ds) : t.readIds;
    return JSON.stringify({ ...t, ...(ids ? { readIds: ids } : {}) });
  });
  const conflictKey = useBrowserStore(s => JSON.stringify(s.svConflictOptions ?? null));
  const target = JSON.parse(targetKey) as ReturnType<typeof svScanTarget>;
  const layered = useBrowserStore(s => hasVariantLayers(s.datasets.find(d => d.id === focus.datasetId)));
  const [link, setLink] = useState<SvLinkage | 'loading' | { error: string } | null>(null);
  // The whole population the comparison reads: the target (displayed cohort included), every read filter (Max gap,
  // quality, Min footprints...), Hide read and panel subsets, the Spanning view, the SNP parameters and the evidence
  // policy. A change clears the result, and an answer asked under another population is never shown (Codex 321 r1 #6).
  const readQuery = useBrowserStore(() => explicitReadFilterQuery());
  const viewKey = useBrowserStore(s => JSON.stringify(spanningView(s).view ?? null));
  const cohort = useReadCohortRevision();
  const workspaceKey = useWorkspaceSettingsKey();
  const identity = JSON.stringify([focus.id, focus.datasetId ?? '', targetKey, readQuery, viewKey, cohort, workspaceKey, duplicates, state.params, state.policy,
    conflictKey]);
  const current = useRef(identity);
  current.current = identity;
  useEffect(() => { setLink(null); }, [identity]);
  const load = () => {
    setLink('loading');
    const asked = identity;
    const settle = (v: SvLinkage | { error: string }) => { if (current.current === asked) setLink(v); };
    svLinkage({ ...target, datasetId: focus.datasetId ?? target.datasetId }, state.params, duplicates, sv, undefined, state.policy)
      .then(r => settle(r))
      .catch(err => settle({ error: String((err as Error)?.message ?? err).replace(/^API error \d+: /, '') }));
  };
  return (
    <section className="flex flex-col gap-1 rounded border border-slate-200 p-2 text-[12px] dark:border-slate-700" data-testid="variants-evidence-linkage">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-semibold text-ink">Linkage · the SNP alleles its carriers have</span>
        <span className="flex-1" />
        <AnalysisButton variant="soft" theme="rose" onClick={load} disabled={link === 'loading' || layered} data-testid="variants-sv-linkage"
          title={layered ? VARIANT_LAYER_NEEDS_BAM : "Which SNP alleles the carriers have and the reference reads don't (or the other way round)"}>SNP alleles</AnalysisButton>
      </div>
      {link === 'loading' && <div className="text-ink-muted">Comparing the carriers' and reference reads' SNP alleles…</div>}
      {link && typeof link === 'object' && 'error' in link && <div className="text-ink-muted" role="status">Not compared: {link.error}</div>}
      {link && typeof link === 'object' && 'snps' in link && (
        <div className="rounded border border-slate-200 p-1.5 dark:border-slate-700" data-testid="variants-sv-linkage-result">
          <div className="text-ink-muted">
            {link.counts.carriers.toLocaleString()} carriers, {link.counts.reference.toLocaleString()} reference reads:{' '}
            <span className="font-medium text-ink" data-testid="variants-sv-linked">{link.linked.toLocaleString()} of {link.tested.toLocaleString()} SNPs</span>{' '}
            separate them (minor allele in ≥ 90% of one group and ≤ 10% of the other).
          </div>
          {link.snps.length > 0 && (
            <table className="mt-1 w-full text-left tabular-nums text-[11px]">
              <thead className="text-ink-muted"><tr><th className="font-medium">SNP</th><th className="font-medium">Minor allele</th><th className="font-medium">Carriers</th><th className="font-medium">Reference</th></tr></thead>
              <tbody>
                {link.snps.slice(0, 6).map(s => (
                  <tr key={s.id} className="border-t border-slate-100 dark:border-slate-800">
                    <td>{(s.pos + 1).toLocaleString()}</td><td className="font-mono">{s.alleles[1]}</td>
                    <td>{pct(s.carriers.fraction)} <span className="text-ink-muted">of {s.carriers.n.toLocaleString()}</span></td>
                    <td>{pct(s.reference.fraction)} <span className="text-ink-muted">of {s.reference.n.toLocaleString()}</span></td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {link.linked > 0 && (
            <AnalysisButton className="mt-1" data-testid="variants-evidence-select-linked" onClick={() => showVariantsPlace({ tab: 'genotype' }, {
              selected: link.snps.filter(s => s.linked).slice(0, 4).map(s => s.id),
            })}>Select the linked SNPs (up to 4) → Genotype</AnalysisButton>
          )}
        </div>
      )}
    </section>
  );
}

/** What Evidence shows for a SNP: its own card above (no Difference inspector, which is for SVs and lift differences). */
export const SNP_EVIDENCE_LINE = 'A SNP\'s evidence is its card above: allele counts by strand (read direction), DAF status, and the SVs linked to it '
  + '(Find linked SVs). "Reads at the site by allele" groups its reads. The Difference inspector is for SVs and lifted differences.';

/** What Evidence shows for a graph insertion with no difference inspected for it. */
export const GRAPH_EVIDENCE_LINE = 'A graph insertion\'s evidence is the paths and reads through it: Inspect › Graph shows them. Its SV row in Find '
  + '(when the reads call one) opens the Difference inspector here.';

export function InspectEvidenceView({ focus, state, duplicates, row = null, snp = false }: { focus: VariantRef | undefined; state: NormalizedVariantsState;
  duplicates: boolean; row?: FindRow | null; snp?: boolean }) {
  const graph = !snp && (focus?.kind as string) === 'graph-bubble';
  const { problem, matches } = useResolveFocusSelection(snp || graph ? undefined : focus, row);
  const selection = useDifferenceSelection(s => s.selection);
  // Only this focus's own difference (never the one inspected for an earlier focus).
  const shown = !snp && !graph && Boolean(focus && selection && selection.inspect !== false && matches);
  const sv = focus && !snp ? svOfFeature(focus) : null;
  if (snp) {
    return (
      <div className="flex flex-col gap-2" data-testid="variants-inspect-evidence">
        <div className="text-[11px] text-ink-muted" role="note" data-testid="variants-evidence-snp">{SNP_EVIDENCE_LINE}</div>
      </div>
    );
  }
  return (
    <div className="flex flex-col gap-2" data-testid="variants-inspect-evidence" data-has-selection={shown ? 'true' : undefined}>
      {shown ? <DockedDifferenceInspector /> : graph ? (
        <div className="text-[11px] text-ink-muted" role="note" data-testid="variants-evidence-empty">{GRAPH_EVIDENCE_LINE}</div>
      ) : (
        <div className="text-[11px] text-ink-muted" role="note" data-testid="variants-evidence-empty">
          {problem ?? (focus ? 'Loading its evidence…'
            : 'Nothing inspected yet: click a row in Find, ⌘-click (or right-click › Inspect) a difference or the SV row on the reads, or a graph insertion\'s Inspect.')}
        </div>
      )}
      {sv && focus && <SvLinkageCard focus={focus} state={state} duplicates={duplicates} />}
    </div>
  );
}
