/**
 * Variants › Genotype (3.2.1 V5, design §2.4, mock 04): "How do the reads split by genotype?"
 *
 * - Group reads by: the selected variants as chips, in selection order (Find's ticks, the SV row's shift-clicks, the
 *   SNP channel), × takes one out of the selection.
 * - Source: Selected variants (default) · Informative SNPs · HP tag · Haplotype (a lifted dataset's haplotypes).
 * - Options: Require calls at all selected (off: partial genotypes, "?"), Min fraction (rarer groups merge into
 *   Other), Label H1 / H2, and the shared evidence policy (set in Find › Evidence ▸).
 * - One table of genotype groups, reads per dataset with shares, a tick per group (the split's ticked groups).
 * - Group in this panel · Split into panels… · Select reads · Keep only · Clear: the one genotype action
 *   (genotypeActions.ts), as every other Group / Split button runs it.
 * - With one SV, difference or graph variant: the one-variant shortcut, Split by carrier.
 */
import { useEffect, useMemo, useState } from 'react';
import { hiddenReadsByDataset } from '../../utils/hiddenReads';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { useConfirmedReadSettings } from '../../hooks/useReadSettingsSync';
import { AnalysisButton, CheckboxRow } from '../../components/controls/shared';
import { getDatasetDisplayLabel } from '../../utils/datasetLabels';
import type { SnpScan } from './api';
import { groupColour, snpIdPosition } from './variantSplit';
import {
  MAX_SV_LIKE, actionTestIds, describeSnp, engineRef, genotypeRefIdentity, genotypeInputs, genotypeSourcePool, genotypeOptions, genotypePatch, genotypeSettingsKey, groupKey, inputProblem, inputsTitle,
  snpChromProblem, refIsSnpInput, svEngineShape, svLike,
  type GenotypeInput, type GenotypeOptions, type GenotypeResult, type GenotypeSource,
} from './genotypeModel';
import {
  ORIGIN_LABELS, genotypeReadScope, useReadCohortRevision, genotypeResult, openReadDatasets, runGenotypeAction, useGenotypeStore, variantGenome, type GenotypeAction,
} from './genotypeActions';
import { goToSvView, svComboPanel, svComboView, svFeatureInView, svOfFeature, svSelectionPlace } from './svFeatures';
import {
  showVariantsPlace, updateVariantsState, type NormalizedVariantsState, type VariantsPanelState, ticksOn, withTicksOn,
} from './variantsState';

const SOURCES: { value: GenotypeSource; label: string; title: string; testId: string }[] = [
  { value: 'selected', label: 'Selected variants', title: 'The reads by their genotype at the selected variants', testId: 'variants-source-selected' },
  { value: 'informative', label: 'Informative SNPs', title: 'Every SNP that passes the filters with at least half the median depth; linked SNPs (r² ≥ 0.8) count once (one tag SNP per block)', testId: 'variants-source-informative' },
  { value: 'hp', label: 'HP tag', title: 'The reads by their HP tag (phased upstream)', testId: 'variants-source-hp' },
  { value: 'haplotype', label: 'Haplotype (lift / graph path)', title: 'A lifted dataset\'s reads by the haplotype they are lifted from', testId: 'variants-source-haplotype' },
];

const POLICY_WORDS: [keyof NormalizedVariantsState['policy'], string][] = [
  ['includePutative', 'putative'], ['includeConflicting', 'conflicting'], ['includeAmbiguous', 'ambiguous'],
  ['includeDuplicates', 'duplicates'], ['includeQcFail', 'QC-fail'],
];

/** "confirmed + putative" for the evidence line. */
export function policyWords(p: NormalizedVariantsState['policy']): string {
  return ['confirmed', ...POLICY_WORDS.filter(([k]) => p[k]).map(([, w]) => w)].join(' + ');
}

export function GenotypeTab({ state, raw, scan, datasetId }: {
  state: NormalizedVariantsState;
  raw: VariantsPanelState | undefined;
  scan: SnpScan | null;
  /** The panel's dataset (SNP scans, HP tags and informative SNPs read it). */
  datasetId: string;
}) {
  const options = useMemo(() => genotypeOptions(raw), [raw]);
  const setOptions = (patch: Partial<GenotypeOptions>) => updateVariantsState(genotypePatch({ ...options, ...patch }));
  const selectedFeatures = useBrowserStore(useShallow(s => s.selectedFeatures));
  const panels = useBrowserStore(s => s.panels);
  const datasets = useBrowserStore(s => s.datasets);
  const view = useBrowserStore(useShallow(s => ({ chrom: s.chrom, start: s.start, end: s.end })));
  const snps = scan?.snps ?? [];
  const describe = (id: string) => describeSnp(id, snps, scan?.region.chrom);
  const inputs = useMemo(() => genotypeInputs(selectedFeatures, state.selected, describe, scan?.region.chrom, state.selectedOn),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [selectedFeatures, state.selected, state.selectedOn, scan]);
  const source = options.source;
  // The pool's reference: the panel's dataset's own genome, else the main one, as Find's (Codex audit 63 D-14).
  const genome = useBrowserStore(() => variantGenome(datasetId));
  const pool = useMemo(() => {
    // Selected variants: every open read dataset on that reference (pooled); SNP scans, HP tags: the panel's dataset;
    // haplotypes: the lifted datasets.
    const open = openReadDatasets(genome);
    if (source === 'informative' || source === 'hp') return datasetId ? [datasetId] : [];
    if (source === 'haplotype') return open.filter(d => datasets.find(x => x.id === d)?.data_type === 'bam_livelift');
    return open;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [panels, datasets, source, datasetId, genome]);
  const problem = source === 'selected' ? inputProblem(inputs) ?? snpChromProblem(inputs, genome ? genotypeReadScope(pool, genome).chrom : view.chrom) : null;
  // Selected SVs away from the view they are read in: said with where they are, Go there / Clear.
  const svInputs = inputs.filter(i => i.kind === 'sv');
  const comboView = svInputs[0]?.datasetId ? svComboView(svInputs[0].datasetId) : view;
  const offView = svLike(inputs).filter(i => i.ref && !svFeatureInView(i.ref, comboView));
  const place = offView.length ? svSelectionPlace(offView.map(i => i.ref!), comboView.end - comboView.start) : null;
  // (one source rule with Compare: HP needs HP-tagged reads in the dataset's scan, G5 #17)
  const sourceOk = source === 'selected' || genotypeSourcePool(source, pool, () => (source === 'haplotype' ? 'lifted' : 'native'),
    id => (id === datasetId ? scan?.hp?.tagged : undefined)).pool.length > 0;
  const ready = !problem && !offView.length && pool.length > 0 && sourceOk;
  const title = source === 'selected' ? inputsTitle(inputs) : SOURCES.find(s => s.value === source)!.label;

  // (Not the scan: a SNP's alleles come from its id until the scan has its call, and they are the same.)
  // Everything the engine's answer depends on: the inputs, options, pool, the effective policy (with the read track's
  // duplicates / QC-fail), the SNP filters, the SV conflict rules and each dataset's read scope and genome.
  const readToggles = useBrowserStore(useShallow(s => ({ d: Boolean(s.showDuplicateReads), q: Boolean(s.showQcFailReads), c: s.svConflictOptions })));
  // ... and every read setting the reads are taken under (Codex r2 HIGH 4): the confirmed quality filters and read
  // settings (their revisions), the refresh generation (a dataset's settings, a restored session), the signal filters,
  // the uncalled-read setting and each pooled dataset's source.
  const qualityRev = useConfirmedQualityFilters(s => `${s.key ?? ''}:${s.revision}`);
  const readRev = useConfirmedReadSettings(s => JSON.stringify([s.legacy, s.readEnd, s.revision]));
  const settingsKey = useBrowserStore(s => genotypeSettingsKey(s, pool));
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const cohortRev = useReadCohortRevision();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  // (with the pool's reads hidden with Hide read: the request sends them, so a table asked before a hide is another
  // request's, G5 #6)
  const scopeKey = useMemo(() => {
    const hidden = hiddenReadsByDataset(useBrowserStore.getState());
    return JSON.stringify([genotypeReadScope(pool, genome), pool.map(d => [d, [...(hidden[d] ?? [])].sort()])]);
  }, [panels, pool, view.chrom, view.start, view.end, cohortRev]);
  // (each input by the spec the engine reads, not its chip id: a richer replacement or pooled hit is another request, G3 #15)
  // (the scan-enriched ref the request sends: a legacy insertion gaining its bases from the scan is another request, G4 #14)
  // (allele order and labels are not the request's meaning: only what the scan adds, e.g. an insertion's bases)
  const key = JSON.stringify([inputs.map(i => [i.key, genotypeRefIdentity(engineRef(i, snps))]), options, pool, state.policy, readToggles, state.params, scopeKey, settingsKey, qualityRev, readRev,
    Math.floor(view.start), Math.ceil(view.end), view.chrom, source === 'hp' || source === 'informative' ? scan?.scan_key ?? '' : '']);
  // (The last result is kept app-wide: the tab remounts when panels open beside it, e.g. after a split.)
  const result = useGenotypeStore(s => s.table);
  const setResult = (table: { key: string; res: GenotypeResult } | null) => useGenotypeStore.setState({ table });
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [ticked, setTicked] = useState<Record<string, boolean>>({});
  useEffect(() => {
    // (Guarded on the kept table's own key: a table cleared or replaced elsewhere is asked for again.)
    if (!ready || key === useGenotypeStore.getState().table?.key) return;
    const ctrl = new AbortController();
    const timer = window.setTimeout(() => {
      setLoading(true);
      setError(null);
      void genotypeResult({ action: 'group', origin: 'genotype', refs: selectedFeatures, snpIds: state.selected, snpChroms: state.selectedOn, source,
        options, datasets: pool, view: genotypeReadScope(pool, genome), snps, signal: ctrl.signal })
        .then(res => {
          if (ctrl.signal.aborted) return;
          setLoading(false);
          if (typeof res === 'string') { setError(res); return; }
          setResult({ key, res });
          setTicked({});
        })
        .catch(err => {
          if (ctrl.signal.aborted) return;
          setLoading(false);
          setError(String((err as Error)?.message ?? err).replace(/^API error \d+: /, ''));
        });
    }, 300);
    return () => { window.clearTimeout(timer); if (!ctrl.signal.aborted) { ctrl.abort(); setLoading(false); } };
    // The request is keyed by `key` (inputs, options, pool, policy, view).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, ready]);

  const shown = ready && result?.key === key ? result.res : null;
  const live = shown?.datasets.filter(d => d.engine) ?? [];
  const rows = shown?.table ?? [];
  // Ticked groups: the top 4 genotype groups by reads unless the user ticked others (as the split dialog).
  const defaultTicked = new Set(rows.filter(r => r.kind === 'combo').slice(0, 4).map(r => r.key));
  const isTicked = (k: string) => (k in ticked ? ticked[k] : defaultTicked.has(k));
  const tickedKeys = rows.filter(r => isTicked(r.key)).map(r => r.key);
  const ids = actionTestIds(inputs, source);
  const last = useGenotypeStore(s => s.last);
  const [busy, setBusy] = useState(false);

  const run = async (action: GenotypeAction) => {
    setBusy(true);
    try {
      await runGenotypeAction({ action, origin: 'genotype', refs: selectedFeatures, snpIds: state.selected, snpChroms: state.selectedOn, source, options,
        datasets: pool, view: genotypeReadScope(pool, genome), result: shown ?? undefined, groupKeys: action === 'group' ? undefined : tickedKeys,
        snps, title, panelFor: ds => svComboPanel(ds)?.id });
    } finally {
      setBusy(false);
    }
  };
  const one = inputs.length === 1 && inputs[0].kind !== 'snp' ? inputs[0] : null;
  const runOne = async () => {
    if (!one) return;
    setBusy(true);
    try {
      if (one.kind === 'sv' && one.ref) {
        const sv = svOfFeature(one.ref)!;
        const panel = svComboPanel(one.datasetId!);
        const v = svComboView(one.datasetId!);
        await runGenotypeAction({ action: 'split', origin: 'genotype', refs: [one.ref], title: one.label,
          one: { kind: 'sv', panelId: panel?.id, sv: { ...sv, ...svEngineShape(one.ref) },
            target: { stateKey: panel ? (panel.stateKey ?? panel.datasetId ?? panel.id) : one.datasetId!, datasetId: one.datasetId!, chrom: v.chrom,
              viewStart: v.start, viewEnd: v.end, includePutative: state.policy.includePutative, includeAmbiguous: state.policy.includeAmbiguous,
              includeConflicting: state.policy.includeConflicting } } });
      } else {
        await run('split');
      }
    } finally {
      setBusy(false);
    }
  };
  const removeInput = (i: GenotypeInput) => {
    const st = useBrowserStore.getState();
    // (A SNP input is every selected ref of its id: ticked in two datasets it is one column, Codex r3.)
    if (i.ref) st.setSelectedFeatures(st.selectedFeatures.filter(f => f !== i.ref && !(i.snpId && refIsSnpInput(f, i.snpId, i.chrom))));
    // (only its tick on this input's chromosome: the same id ticked on another chromosome is another input)
    if (i.snpId) updateVariantsState(withTicksOn(state, i.chrom, ticksOn(state, i.chrom).filter(id => id !== i.snpId)));
  };
  const dsLabel = (id: string) => { const d = datasets.find(x => x.id === id); return d ? getDatasetDisplayLabel(d) : id; };
  const total = (r: typeof rows[number]) => Object.values(r.counts).reduce((n, x) => n + x, 0);
  const noReads = !shown || !live.some(d => d.groups.some(g => g.kind === 'combo' && g.count > 0));

  return (
    <div className="px-3 py-2 flex flex-col gap-2 text-[12px]" data-testid="variants-combos">
      <div className="flex flex-wrap items-center gap-1.5" data-testid="variants-genotype-chips"
        data-snps={inputs.filter(i => i.kind === 'snp').length} data-svs={svLike(inputs).length}>
        <span className="text-[11px] font-semibold uppercase tracking-wide text-ink-muted">Group reads by</span>
        {source === 'selected' && inputs.map(i => (
          <span key={i.key} className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-1.5 py-0.5 dark:border-slate-600 dark:bg-slate-900"
            data-testid="variants-genotype-chip" data-kind={i.kind} title={i.label}>
            <span className="inline-block h-2.5 w-2.5 rounded-sm" style={{ background: i.ref?.colour ?? (i.kind === 'snp' ? '#e11d48' : '#7c3aed') }} />
            <span className="max-w-[14rem] truncate">{i.kind === 'snp' ? `SNP ${i.label}` : i.label}</span>
            <button type="button" className="text-ink-muted hover:text-ink" aria-label={`Remove ${i.label}`} onClick={() => removeInput(i)}>×</button>
          </span>
        ))}
        {source === 'selected' && (
          <button type="button" className="text-[11px] text-blue-700 underline decoration-dotted dark:text-blue-300" data-testid="variants-genotype-add"
            onClick={() => showVariantsPlace({ tab: 'find' })}>+ add from Find</button>
        )}
        {source !== 'selected' && <span className="text-ink-muted">{title}</span>}
      </div>
      <fieldset className="flex flex-col gap-1 rounded border border-slate-200 px-2 py-1.5 dark:border-slate-700">
        <legend className="px-1 text-[11px] font-semibold uppercase tracking-wide text-ink-muted">Source</legend>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          {SOURCES.map(o => {
            const disabled = o.value === 'hp' && !scan?.hp?.tagged;
            return (
              <label key={o.value} className={`flex items-center gap-1 ${disabled ? 'opacity-50' : 'cursor-pointer'}`} title={disabled ? (scan?.hp ? 'No read in view carries an HP tag' : 'Find › SNPs scans the view (HP tags come with the scan)') : o.title}>
                <input type="radio" name="variants-genotype-source" checked={source === o.value} disabled={disabled}
                  onChange={() => setOptions({ source: o.value, ...(o.value === 'informative' ? { requireAll: false } : {}) })} data-testid={o.testId} />
                {o.label}{o.value === 'hp' && scan?.hp?.tagged ? ` (${scan.hp.tagged.toLocaleString()} reads)` : ''}
              </label>
            );
          })}
        </div>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          {/* (3.2.0's "Partial coverage", variants-partial, is this box off: data-partial says which.) */}
          <span data-testid="variants-partial" data-partial={String(!options.requireAll)}>
            <CheckboxRow checked={options.requireAll} onChange={v => setOptions({ requireAll: v })} testId="variants-sv-require-all" className="text-[11px]"
              title="On: only reads with a call at every selected variant are grouped; the others go to Not informative. Off: reads called at some are grouped too, with ? at the others."
              label={<span className="font-medium">Require calls at all selected</span>} />
          </span>
          <label className="flex items-center gap-1" title="Groups with fewer reads (and fewer than 3) merge into Other">
            Min fraction
            <input type="number" min={0} max={0.5} step={0.01} value={options.minFraction}
              onChange={e => { const n = Number(e.target.value); if (Number.isFinite(n)) setOptions({ minFraction: Math.max(0, Math.min(0.5, n)) }); }}
              className="w-14 rounded border border-slate-300 bg-white px-1 py-0.5 tabular-nums dark:border-slate-600 dark:bg-slate-900" data-testid="variants-min-fraction" />
          </label>
          <label className="flex items-center gap-1 cursor-pointer" title="Two complementary SNP combinations holding most reads: label them H1 / H2 (local labels for these SNPs in this view, not a phasing across loci)">
            <input type="checkbox" checked={options.labelH1H2} onChange={e => setOptions({ labelH1H2: e.target.checked })} data-testid="variants-label-h1h2" />
            Label H1 / H2
          </label>
          <button type="button" className="text-[11px] text-ink-muted underline decoration-dotted" data-testid="variants-genotype-policy"
            title="The shared evidence policy (Find › Evidence ▸): which SV carriers count" onClick={() => showVariantsPlace({ tab: 'find' })}>
            Evidence: {policyWords(state.policy)}
          </button>
        </div>
      </fieldset>
      {place && (
        <div className="flex flex-wrap items-center gap-x-1.5 text-[11px] text-amber-800 dark:text-amber-200" role="status" data-testid="variants-sv-offview">
          <span>{inputsTitle(offView)} selected at <span className="tabular-nums">{place.label}</span> · not in view</span>
          <span className="whitespace-nowrap">
            <span aria-hidden="true">· </span>
            <button type="button" className="underline decoration-dotted hover:text-ink" data-testid="variants-sv-offview-go"
              onClick={() => goToSvView(svInputs[0]?.datasetId ?? datasetId, place.view)}>Go there</button>
            <span aria-hidden="true"> / </span>
            <button type="button" className="underline decoration-dotted hover:text-ink" data-testid="variants-sv-offview-clear"
              onClick={() => { const st = useBrowserStore.getState(); const gone = new Set(offView.map(i => i.ref)); st.setSelectedFeatures(st.selectedFeatures.filter(f => !gone.has(f))); }}>
              Clear
            </button>
          </span>
        </div>
      )}
      {problem && (
        <div className="text-ink-muted" data-testid="variants-genotype-empty">
          {svLike(inputs).length > MAX_SV_LIKE ? <span data-testid="variants-combos-too-many-svs">{problem}</span> : problem}
        </div>
      )}
      {source === 'hp' && !scan?.hp?.tagged && <div className="text-ink-muted">HP tags come with the SNP scan: Find › SNPs scans the view.</div>}
      {!pool.length && <div className="text-ink-muted">{source === 'haplotype' ? 'Open a lifted dataset: its reads split by the haplotype they are lifted from.' : 'Open a BAM first.'}</div>}
      {loading && <div className="text-ink-muted" data-testid="variants-combos-loading">Grouping the reads…</div>}
      {error && <div className="text-red-600 dark:text-red-400" role="alert">{error}</div>}
      {shown && (
        <>
          <div className="text-[11px] text-ink-muted" data-testid="variants-combos-kind">
            Genotype groups ({title}): {shown.columns.some(c => c.kind === 'sv') ? '+ carrier, − reference, ' : ''}? no call. Local read-supported
            patterns, not phasing. Hub › Combinations counts the same reads when these variants are selected there.
          </div>
          <div className="text-ink-muted" data-testid="variants-combos-summary">
            {live.map(d => `${dsLabel(d.dataset_id)}: ${(d.distinct ?? 0).toLocaleString()} distinct; ${(d.partial ? d.placed ?? 0 : d.covering ?? 0).toLocaleString()} of ${(d.n_reads ?? 0).toLocaleString()} reads ${d.partial ? 'placed' : 'called at all'}`).join(' · ')}
            {live.some(d => d.tags?.length) ? ` · ${live.flatMap(d => d.tags ?? []).map(t => `${snpIdPosition(t.tag)} (${t.members.length})`).join(', ')}` : ''}
          </div>
          {live.find(d => d.phase) && (() => {
            const ph = live.find(d => d.phase)!.phase!;
            return (
              <div data-testid="variants-phase" data-diploid={String(ph.diploid)}
                className={`rounded border px-2 py-1 text-[11px] ${ph.diploid ? 'border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-500/40 dark:bg-emerald-900/20 dark:text-emerald-200' : 'border-slate-200 text-ink-muted dark:border-slate-700'}`}>
                {ph.message}
              </div>
            );
          })()}
          <table className="w-full border-collapse text-[12px]" data-testid="variants-genotype-table">
            <thead>
              <tr className="text-left text-[11px] text-ink-muted">
                <th className="w-6" />
                <th className="py-0.5 font-medium">Genotype group</th>
                {live.map(d => <th key={d.dataset_id} className="py-0.5 text-right font-medium" data-testid="variants-genotype-dataset">{dsLabel(d.dataset_id)}</th>)}
                {live.map(d => <th key={`s-${d.dataset_id}`} className="py-0.5 pl-3 font-medium">share {dsLabel(d.dataset_id)}</th>)}
              </tr>
            </thead>
            <tbody data-testid="variants-combo-list">
              {rows.filter(r => total(r) > 0 || r.kind === 'combo').map(r => {
                const colourOf = live.flatMap(d => d.groups).find(g => groupKey(g) === r.key);
                const colour = colourOf ? groupColour(colourOf) : '#9ca3af';
                return (
                  <tr key={r.key} data-testid="variants-combo" data-kind={r.kind} data-count={total(r)} data-key={r.key}
                    className="border-t border-slate-100 dark:border-white/5">
                    <td className="py-0.5">
                      <input type="checkbox" checked={isTicked(r.key)} aria-label={`Tick ${r.label}`} data-testid="variants-genotype-tick"
                        onChange={e => setTicked({ ...ticked, [r.key]: e.target.checked })} />
                    </td>
                    <td className="py-0.5">
                      <span className="inline-flex items-center gap-1.5">
                        <span className="inline-block h-2.5 w-2.5 flex-shrink-0 rounded-sm" style={{ background: colour }} />
                        <span className={r.kind === 'combo' ? 'font-mono' : 'text-ink-muted'} title={r.label}>{r.label}</span>
                      </span>
                    </td>
                    {live.map(d => <td key={d.dataset_id} className="py-0.5 text-right tabular-nums">{(r.counts[d.dataset_id] ?? 0).toLocaleString()}</td>)}
                    {live.map(d => {
                      const share = r.shares[d.dataset_id];
                      return (
                        <td key={`s-${d.dataset_id}`} className="py-0.5 pl-3">
                          {r.kind === 'combo' && share != null && (
                            <span className="inline-flex items-center gap-1 tabular-nums">
                              <span className="inline-block h-1.5 w-12 overflow-hidden rounded bg-slate-100 dark:bg-white/10" aria-hidden="true">
                                <span className="block h-full" style={{ width: `${100 * share}%`, background: colour }} />
                              </span>
                              {share.toFixed(2)}
                            </span>
                          )}
                        </td>
                      );
                    })}
                  </tr>
                );
              })}
            </tbody>
          </table>
          {shown.datasets.filter(d => d.notes.length).map(d => (
            <div key={d.dataset_id} className="text-[11px] text-ink-muted" data-testid="variants-genotype-note">{dsLabel(d.dataset_id)}:{' '}
              {d.notes.map((n, i) => (
                <span key={i}>{i > 0 && ' '}{/need the BAM/.test(n) ? <span className="text-amber-700 dark:text-amber-300" data-testid="variants-combos-needs-bam">{n}</span> : n}</span>
              ))}
            </div>
          ))}
        </>
      )}
      <div className="flex flex-wrap items-center gap-1.5" data-testid="variants-genotype-actions">
        <AnalysisButton disabled={busy || noReads} onClick={() => void run('group')} data-testid={ids.group} data-action="group"
          title="Colour each dataset's reads by genotype group (its read panel's clusters; one undo step)">Group in this panel</AnalysisButton>
        <AnalysisButton variant="soft" theme="rose" disabled={busy || noReads} onClick={() => void run('split')} data-testid={ids.split} data-action="split"
          title="One read panel per ticked genotype group and dataset (asks above the panel limit, at most 16)">
          Split into panels…{tickedKeys.length ? ` (${tickedKeys.length} ticked)` : ''}
        </AnalysisButton>
        <AnalysisButton variant="soft" disabled={busy || noReads} onClick={() => void run('select')} data-testid="variants-genotype-select"
          title="Select the reads of the ticked groups in every panel of their dataset">Select reads</AnalysisButton>
        <AnalysisButton variant="soft" disabled={busy || noReads} onClick={() => void run('keep')} data-testid="variants-genotype-keep"
          title="Show only the reads of the ticked groups (a filter of its own: Clear puts back what was there)">Keep only</AnalysisButton>
        <AnalysisButton variant="quiet" disabled={busy} onClick={() => void run('clear')} data-testid="variants-genotype-clear"
          title="Clear what Keep only and Select reads did (other filters stay)">Clear</AnalysisButton>
      </div>
      <div className="min-h-[16px] break-words text-[11px] text-ink-muted" data-testid="variants-notice" role="status">
        {last && <span data-testid="variants-combos-notice">{`${ORIGIN_LABELS[last.origin]} › ${last.action}: ${last.message ?? last.title}`}</span>}
      </div>
      {one && (
        <div className="flex flex-col gap-1 rounded border border-slate-200 px-2 py-1.5 dark:border-slate-700" data-testid="variants-genotype-one">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-semibold">One-variant shortcut</span>
            <span className="text-ink-muted">{one.label} alone: carriers · non-carriers · not covering</span>
            <AnalysisButton variant="soft" className="ml-auto" disabled={busy} onClick={() => void runOne()} data-testid="variants-genotype-carrier-split">Split by carrier</AnalysisButton>
          </div>
          <div className="text-[11px] text-ink-muted">
            The SV row’s “Split into panels by this SV”, the toolbar feature chip, the graph’s Carriers submenu and the lens’s
            “Group by this insertion” all run this same action.
          </div>
        </div>
      )}
    </div>
  );
}
