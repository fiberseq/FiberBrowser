/**
 * Variants › Compare (3.2.1, V6; design §2.5, mock 05): do carriers differ from non-carriers?
 *
 * - A graph insertion: the graph Quantify card's body, docked (same options, test ids and numbers as 3.2.0's floating
 *   card). "Quantify this insertion…" and the graph inspector's Quantify open it here.
 * - A native SV or a lift difference (new): the same body on `/api/variants/quantify`: junction ± N and flanks for both
 *   groups, and an insertion's interior on the alt-allele axis (each carrier's own inserted bases, from the lens);
 *   carriers × dataset, carriers vs non-carriers, genotype group × dataset (the one genotype engine) or datasets.
 * - A graph deletion or replacement: refused with the reason. A SNP: its reads by allele are Genotype's.
 * - Take it further: Open in Hub › Quantify (comparison = selection), Differential (two datasets), Associate with a
 *   class (M1).
 */
import { useEffect, useMemo, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../../stores/browserStore';
import { useReadActionsStore } from '../../../stores/readActionsStore';
import { strandsByDataset } from '../scanTarget';
import { useQualityFiltersCanDropReads } from '../workspaceSettingsKey';
import { useElementWidth } from '../../../hooks/useElementWidth';
import { getDatasetDisplayLabel } from '../../../utils/datasetLabels';
import { CarrierQuantBody, COMPARISON_LABELS, GraphQuantDocked, useQuantEvidenceKey, type CarrierQuantSettings } from '../../graphPanel/carriers/GraphQuantCard';
import { poolDatasets } from '../findModel';
import { engineRef, genotypeBody, genotypeInputs, genotypeOptions, genotypeSourcePool, inputProblem, snpChromProblem, svLike } from '../genotypeModel';
import { svComboView, svFeatureInView } from '../svFeatures';
import { genotypeReadScope, openReadDatasets, useReadCohortRevision, variantGenome } from '../genotypeActions';
import { sameChrom } from '../../../utils/chromAliases';
import { scanFor, showVariantsPlace, updateVariantsState, useEffectiveEvidencePolicy, useVariantsStore, type NormalizedVariantsState } from '../variantsState';
import { normalizeQuantSpec, type QuantSpec } from '../../windowQuant/spec';
import {
  compareAliases, compareDatasets, compareState, compareSubject, DELETION_NOTE, DELETION_PARTS, effectivePart, fetchVariantQuant, graphOpenFor, GRAPH_REFUSAL,
  normalizeVariantQuantSettings, VARIANT_COMPARISONS, VARIANT_PARTS, type CompareAlias, type CompareState, type VariantQuantRequest, type VariantQuantSettings,
  variantQuantBody, compareViews,
} from './compareModel';
import { handOffAssociate, handOffDifferential, handOffQuantify } from './compareHandoffs';

const BTN = 'rounded border border-line px-2 py-0.5 text-[11px] hover:bg-gray-50 dark:border-white/10 dark:hover:bg-white/5';

/** ``ids`` in Genotype's pool order on ``genome`` (openReadDatasets), the rest after. */
export function genotypeOrder(ids: readonly string[], genome: string | null): string[] {
  const order = openReadDatasets(genome);
  const rank = (id: string) => { const i = order.indexOf(id); return i < 0 ? order.length : i; };
  return [...ids].sort((a, b) => rank(a) - rank(b));
}

function patchCompare(raw: unknown, patch: Partial<CompareState>): void {
  const cur = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  updateVariantsState({ compare: { ...cur, ...patch } as Record<string, unknown> });
}

export function CompareTab({ state }: { state: NormalizedVariantsState }) {
  const raw = state.compare;
  const cs = useMemo(() => compareState(raw), [raw]);
  const graphOpen = useBrowserStore(s => Boolean(s.graphQuant?.open));
  const openGraph = useBrowserStore(s => s.openGraphQuant);
  const { panels, datasets } = useBrowserStore(useShallow(s => ({ panels: s.panels, datasets: s.datasets })));

  // The compared variant: the focus (a Find row's Compare ›, a graph insertion's Quantify), else the first selected
  // SV, difference or graph bubble (the Find footer's Compare ›).
  const selectedVariant = useBrowserStore(s => s.selectedFeatures.find(f => ['sv', 'var-diff', 'graph-bubble'].includes(f.kind as string)));
  const focus = state.focus ?? (selectedVariant as typeof state.focus);
  const aliases = compareAliases(cs, focus);
  const subject = compareSubject(cs, focus, graphOpen, aliases);
  // The pool on the compared variant's reference (its dataset's panel's own genome, else the main one), as Find's:
  // never another assembly's datasets at these coordinates (Codex audit 63 D-14).
  const genome = useBrowserStore(() => variantGenome((focus as { datasetId?: string } | undefined)?.datasetId));
  const pool = useMemo(() => poolDatasets(panels, datasets, d => getDatasetDisplayLabel(d as never), genome), [panels, datasets, genome]);
  const [notice, setNotice] = useState<string | null>(null);

  // A saved floating card (a pre-3.2.1 session, V2's hand-off): open it here once.
  const handed = cs.graph;
  useEffect(() => {
    if (!handed) return;
    // (Already open: the session restored the card itself; the hand-off is spent either way, so a closed card stays closed.)
    if (!graphOpen) openGraph(handed);
    patchCompare(raw, { graph: undefined, subject: 'graph' });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [handed]);

  return (
    <div className="flex flex-col gap-2 px-3 py-2 text-[12px]" data-testid="variants-compare" data-subject={subject.kind}>
      {subject.kind === 'graph-open' && <GraphQuantDocked />}
      {subject.kind === 'graph-insertion' && (
        <div className="flex flex-col gap-1.5 rounded border border-line p-2 dark:border-white/10" data-testid="variants-compare-graph-offer">
          <div className="font-semibold">Carriers vs non-carriers · {subject.label}</div>
          <p className="text-[11px] text-ink-muted">A graph insertion is compared on graph bounds: carriers on their inserted sequence, non-carriers at the junction.</p>
          <button type="button" className={`${BTN} self-start`} data-testid="variants-compare-open-graph"
            onClick={() => { openGraph(graphOpenFor(subject.ref, subject.label)); patchCompare(raw, { subject: 'graph' }); }}>Quantify this insertion</button>
        </div>
      )}
      {subject.kind === 'graph-refused' && (
        <div className="rounded border border-amber-200 bg-amber-50 px-2 py-1 text-[11px] text-amber-900 dark:border-amber-800/50 dark:bg-amber-900/20 dark:text-amber-100"
          data-testid="variants-compare-refusal" role="note">
          <span className="font-semibold">{subject.label}:</span> {GRAPH_REFUSAL}. Genotype groups its reads by path (carried / absent).
        </div>
      )}
      {subject.kind === 'snp' && (
        <div className="text-[11px] text-ink-muted" data-testid="variants-compare-snp">
          {subject.label}: a SNP's reads by allele are grouped on Genotype ›{' '}
          <button type="button" className="underline" onClick={() => showVariantsPlace({ tab: 'genotype' })}>Genotype</button>; Compare takes SVs, lift differences and graph insertions.
        </div>
      )}
      {subject.kind === 'unresolved' && <div className="text-[11px] text-ink-muted" data-testid="variants-compare-unresolved">{subject.label}: {subject.why}</div>}
      {subject.kind === 'none' && (
        <div className="text-[11px] text-ink-muted" data-testid="variants-compare-empty">
          Nothing compared yet: pick a variant in Find (its row menu › Compare ›), or right-click a graph insertion › Quantify this insertion…
          Compare measures its carriers against its non-carriers per dataset (openings, accessibility, nucleosomes; bars with intervals and the profile along an insertion).
        </div>
      )}
      {subject.kind === 'variant' && <VariantQuantDocked subject={subject} cs={cs} raw={raw} state={state} aliases={aliases} />}
      {graphOpen && subject.kind === 'variant' && (
        <button type="button" className="self-start text-[11px] underline" data-testid="variants-compare-back-to-graph"
          onClick={() => patchCompare(raw, { subject: 'graph' })}>Back to the graph insertion's Quantify</button>
      )}
      {subject.kind !== 'none' && (
        <div className="flex flex-col gap-1 rounded border border-line p-2 dark:border-white/10" data-testid="variants-compare-handoffs">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-semibold">Take it further</span>
            <button type="button" className={BTN} data-testid="variants-compare-hub-quantify" title="Hub › Quantify, comparing the selected variants' genotype groups per dataset"
              onClick={() => setNotice(handOffQuantify(focus))}>Open in Hub › Quantify</button>
            <button type="button" className={BTN} data-testid="variants-compare-hub-differential" title="Hub › Compare › Differential: two datasets, the selected variants as features"
              disabled={pool.filter(d => d.kind !== 'other').length !== 2}
              onClick={() => setNotice(handOffDifferential(pool, focus))}>Differential</button>
            <button type="button" className={BTN} data-testid="variants-compare-hub-associate" title="Hub › Associate (M1): carriage of this variant vs membership of a class"
              onClick={() => setNotice(handOffAssociate(focus))}>Associate with a class</button>
          </div>
          {pool.filter(d => d.kind !== 'other').length !== 2 && (
            <div className="text-[11px] text-ink-muted" data-testid="variants-compare-differential-why">Differential compares two datasets: {pool.filter(d => d.kind !== 'other').length} are pooled here.</div>
          )}
          {notice && <div className="text-[11px] text-ink-muted" data-testid="variants-compare-handoff-note" role="status">{notice}</div>}
        </div>
      )}
    </div>
  );
}

/** The compared variant's reference span (its SV's, or its difference's target), if known. */
function subjectSpan(r: { sv?: { t: string; ref: number; len: number; end?: number }; target?: Record<string, unknown> }): [number, number] | null {
  if (r.sv) return [r.sv.ref, r.sv.end ?? (r.sv.t === 'D' ? r.sv.ref + r.sv.len : r.sv.ref)];
  const t = r.target as { ref_start?: number; ref_end?: number } | undefined;
  return t && typeof t.ref_start === 'number' && typeof t.ref_end === 'number' ? [t.ref_start, t.ref_end] : null;
}

/** Whether Genotype's view holds the variant (its reads are grouped there; Codex audit 63 D-12). */
function subjectInView(r: Parameters<typeof subjectSpan>[0], view: { start: number; end: number }): boolean {
  const span = subjectSpan(r);
  return !span || (span[1] >= view.start && span[0] <= view.end);
}

function VariantQuantDocked({ subject, cs, raw, state, aliases }: { subject: Extract<ReturnType<typeof compareSubject>, { kind: 'variant' }>; cs: CompareState;
  raw: unknown; state: NormalizedVariantsState; aliases: CompareAlias[] }) {
  const [ref, measured] = useElementWidth(320, 560);
  const width = Math.max(320, measured);
  const spanning = useBrowserStore(s => s.spanningOnly);
  const { panels, datasets, selected } = useBrowserStore(useShallow(s => ({ panels: s.panels, datasets: s.datasets, selected: s.selectedFeatures })));
  const genome = useBrowserStore(() => variantGenome(subject.request.dataset_id));
  const pool = useMemo(() => poolDatasets(panels, datasets, d => getDatasetDisplayLabel(d as never), genome), [panels, datasets, genome]);
  const evidenceKey = useQuantEvidenceKey();
  const settings = cs.settings ?? normalizeVariantQuantSettings(null);
  const spec = cs.spec!;
  const part = effectivePart(settings, subject.deletion);
  const inputs = useMemo(() => genotypeInputs(selected, state.selected ?? [], id => id, undefined, state.selectedOn),
    [selected, state.selected, state.selectedOn]);
  // Find's and Inspect's policy (Codex r2 HIGH 7): the read track's Show duplicates / QC-fail decide those reads.
  const policy = useEffectiveEvidencePolicy(state.policy);
  const opts = genotypeOptions(state);
  const datasetsCompared = compareDatasets(subject.request, pool, aliases);
  // Genotype's own request (Codex audit 63 D-12): its view, read scope, SNP filters and phasing, read by the full engine;
  // a subject on another chromosome than that view, or a SNP of another chromosome, is refused (m1 #4).
  const view = useBrowserStore(useShallow(s => ({ chrom: s.chrom, start: s.start, end: s.end })));
  const cohortRev = useReadCohortRevision();
  // (in Genotype's pool order, so a pool on a panel's own reference reads the same first member's view, G3 #14)
  const scope = useMemo(() => genotypeReadScope(genotypeOrder(datasetsCompared.map(d => d.dataset_id), genome), genome),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [JSON.stringify(datasetsCompared), panels, view.chrom, view.start, view.end, cohortRev]);
  // Genotype's own eligibility (Codex audit 63 G3 #11): selected variants only for the "selected" source; HP,
  // informative SNPs and haplotype grouping need none.
  const selectedSource = opts.source === 'selected';
  // Genotype's source rules (G4 #13): haplotypes come from lifted datasets, HP tags and informative SNPs from aligned
  // BAMs; selected SVs are read in their combo view, as Genotype reads them.
  // (the pool's kinds, as Find and the engine read them: a FiberHMM variant-layers dataset is native)
  const kinds = datasetsCompared.map(d => pool.find(x => x.id === d.dataset_id)?.kind ?? 'other');
  const svIn = inputs.filter(i => i.kind === 'sv');
  const offView = selectedSource ? svLike(inputs).filter(i => i.ref && !svFeatureInView(i.ref, svIn[0]?.datasetId ? svComboView(svIn[0].datasetId) : view)) : [];
  // (one source rule with Genotype: each source's datasets, HP only those with HP-tagged reads; G5 #17)
  const ids = datasetsCompared.map(d => d.dataset_id);
  const kindOf = (id: string) => kinds[ids.indexOf(id)] ?? 'other';
  const hpTagged = (id: string) => scanFor(id, useVariantsStore.getState(), undefined)?.hp?.tagged;
  const sourcePool = genotypeSourcePool(opts.source, ids, kindOf, hpTagged);
  const sourceWhy = sourcePool.why
    ?? (offView.length ? 'A selected SV is outside the view Genotype reads it in: go there (Genotype) to compare its genotype groups.' : null);
  const genotypeWhy = sourceWhy ?? (selectedSource && !inputs.length ? 'Select variants (tick rows in Find) for genotype groups.'
    : (selectedSource ? inputProblem(inputs) : null) ?? (!sameChrom(scope.chrom, subject.request.chrom) || !subjectInView(subject.request, scope)
      ? `Genotype reads the view (${scope.chrom}:${Math.floor(scope.start + 1).toLocaleString()}-${Math.ceil(scope.end).toLocaleString()}); this variant is on ${subject.request.chrom}${subjectSpan(subject.request) ? ` at ${(subjectSpan(subject.request)![0] + 1).toLocaleString()}` : ''}: go there to compare its genotype groups.`
      : selectedSource ? snpChromProblem(inputs, scope.chrom) : null));
  const genotype = settings.comparison === 'genotype-datasets' && !genotypeWhy ? genotypeBody({
    chrom: scope.chrom, start: scope.start, end: scope.end, datasets: sourcePool.pool, source: opts.source,
    options: opts, refs: selectedSource ? inputs.map(i => engineRef(i)) : [], policy, params: state.params, readIds: scope.readIds }) : null;
  const qDrops = useQualityFiltersCanDropReads();
  const viewsJson = useBrowserStore(s => JSON.stringify(compareViews(s, ids, subject.request.chrom)));
  void qDrops;
  const views = JSON.parse(viewsJson) as Record<string, [number, number]> | null;
  const strandsKey = useBrowserStore(s => JSON.stringify(strandsByDataset(s, ids)));
  const request: VariantQuantRequest = {
    ref: subject.request, datasets: datasetsCompared,
    comparison: settings.comparison,
    options: { part, flank: settings.flank, junction: settings.junction, margin: settings.margin, spanning, opening_bp: settings.opening_bp,
      axis: settings.axis, interior_bins: settings.interior_bins, flank_bins: settings.flank_bins, size_from: settings.size_from, size_to: settings.size_to,
      max_carriers: settings.max_carriers, max_reference: settings.max_reference },
    measures: settings.measures, policy,
    ...(genotype ? { genotype } : {}),
    // (the displayed reads measured in every comparison, not only the genotype one, G3 #13)
    ...(scope.readIds ? { read_ids: scope.readIds } : {}),
    // (each dataset's displayed view when Spanning or read-dropping quality filters are active)
    ...(views ? { views } : {}),
  };
  // Keyed by the exact body it sends (Codex audit 63 D-19: conflict rules, hidden reads, DAF strands), re-read when they change.
  const conflictKey = useBrowserStore(s => JSON.stringify(s.svConflictOptions ?? null));
  const hiddenKey = useReadActionsStore(s => s.excludedReadIds);
  // A genotype comparison that cannot run is not computed as another one: no request, the reason shown (G3 #11).
  const blocked = settings.comparison === 'genotype-datasets' && !!genotypeWhy;
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const key = useMemo(() => (blocked ? '' : JSON.stringify([variantQuantBody(request), evidenceKey, genome])), [blocked, JSON.stringify(request), evidenceKey, conflictKey, hiddenKey, strandsKey, genome]);
  const set = (patch: Partial<CarrierQuantSettings>) => patchCompare(raw, { settings: normalizeVariantQuantSettings({ ...settings, ...patch }) as VariantQuantSettings });
  const updateSpec = (patch: Partial<QuantSpec>) => patchCompare(raw, { spec: normalizeQuantSpec({ ...spec, ...patch }) });
  const comparisons = VARIANT_COMPARISONS.map(c => ({ value: c, label: COMPARISON_LABELS[c] ?? c,
    disabled: c === 'genotype-datasets' ? genotypeWhy : null }));
  const parts = subject.deletion ? DELETION_PARTS : VARIANT_PARTS;
  return (
    <div ref={ref} className="min-w-0" data-testid="variants-compare-variant" data-deletion={subject.deletion ? 'true' : 'false'} data-part={part}>
      <CarrierQuantBody prefix="variant-quant" docked width={width} requestKey={key} load={signal => fetchVariantQuant(request, signal)}
        title={res => `Carriers vs non-carriers · ${subject.label}${res?.feature?.bp ? ` (${res.feature.bp.toLocaleString('en-US')} bp)` : ''}`}
        settings={{ ...settings, part, min_allele_fraction: 0.5, native_window: 50, native_non_carriers: true, native_partial_bp: 10 } as CarrierQuantSettings}
        set={set} spec={spec} updateSpec={updateSpec} parts={parts} comparisons={comparisons} optionSet="variant" spanning={spanning}
        what={subject.deletion ? 'deletion' : 'insertion'}
        notice={<>
          {subject.deletion && <div className="text-[11px] text-ink-muted" data-testid="variant-quant-deletion-note">{DELETION_NOTE}</div>}
          {settings.comparison === 'genotype-datasets' && genotypeWhy && <div className="text-[11px] text-ink-muted" data-testid="variant-quant-genotype-why">{genotypeWhy}</div>}
        </>}
        onClose={() => patchCompare(raw, { dismissed: subject.request.id, subject: undefined })} />
    </div>
  );
}
