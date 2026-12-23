/**
 * Inspect's variant card (3.2.1, V4; mock 03): kind, size, locus, zygosity (graph or native evidence), "seen as"
 * badges (the pooled Find row's aliases: SV row, lift difference, graph bubble, SNP scan), the carriers per dataset with
 * their tiers (`/api/variants/carriers`, the shared policy), and Go to · Expand in place · Show source span · Copy
 * sequence.
 */
import { useState } from 'react';
import { useBrowserStore } from '../../../stores/browserStore';
import { getDatasetDisplayLabel } from '../../../utils/datasetLabels';
import { AnalysisButton } from '../../../components/controls/shared';
import { usePreviewsEnabled } from '../../../utils/previewFeatures';
import { expandDifference, useDifferenceSelection } from '../../differences/selectionStore';
import { expandableAltBlock } from '../../differences/capabilities';
import { openSourceView } from '../../liveLift/sourceView';
import { toggleInsertExpanded } from '../../altAllele/altAllelePanel';
import { VARIANTS_LENS_HOST } from '../../insertion/insertionLensTarget';
import { useLensConsensus } from '../../insertion/lensConsensus';
import type { EvidencePolicy } from '../variantIdentity';
import type { VariantRef } from '../variantsState';
import { focusIsSelection } from '../variantsOpeners';
import { carrierLine, carriersByHap, consensusIsFocus, describeFocus, locusText, sizeText, zygosityOf } from './inspectModel';
import { datasetPanelView } from '../../../utils/panelScope';
import { sameChrom } from '../../../utils/chromAliases';
import type { InspectData } from './useInspectData';
import { useInspectGraph } from './inspectGraphStore';

const SEEN_AS: Record<string, { label: string; className: string; title: string }> = {
  sv: { label: 'SV', className: 'bg-violet-100 text-violet-800 dark:bg-violet-900/40 dark:text-violet-200', title: 'Seen in the SV row (reads aligned to this genome)' },
  diff: { label: 'LIFT', className: 'bg-teal-100 text-teal-800 dark:bg-teal-900/40 dark:text-teal-200', title: 'Seen as a live-lift difference (an assembly lifted onto this genome)' },
  graph: { label: 'GRAPH', className: 'bg-stone-200 text-stone-800 dark:bg-stone-700 dark:text-stone-100', title: 'Seen as a graph bubble (a registered graph package)' },
  snp: { label: 'SNP', className: 'bg-rose-100 text-rose-800 dark:bg-rose-900/40 dark:text-rose-200', title: 'Seen in a SNP scan' },
};

export function VariantCard({ focus, data, policy }: { focus: VariantRef; data: InspectData; policy: EvidencePolicy }) {
  const f = describeFocus(focus);
  const datasets = useBrowserStore(s => s.datasets);
  const label = (id: string | null) => {
    const d = id ? datasets.find(x => x.id === id) : undefined;
    return d ? getDatasetDisplayLabel(d) : id ?? 'graph';
  };
  const previews = usePreviewsEnabled();
  const selection = useDifferenceSelection(s => s.selection);
  const ownSelection = selection && focusIsSelection(focus, selection) ? selection : null;
  const consensus = useLensConsensus(s => s.byHost[VARIANTS_LENS_HOST] ?? null);
  // (The reference each dataset's panel shows now: the consensus must be on it.)
  const genomeOf = (datasetId: string) => datasetPanelView(useBrowserStore.getState(), datasetId).genome ?? null;
  const graph = useInspectGraph(s => s.byFocus[focus.id] ?? null);
  const [note, setNote] = useState<string | null>(null);
  const say = (t: string) => { setNote(t); window.setTimeout(() => setNote(n => (n === t ? null : n)), 6000); };
  const row = data.row;
  const length = f.length ?? row?.length ?? null;
  const kind = row?.kind ?? f.kind;
  const seen = row?.seen_as?.length ? row.seen_as : [f.source];
  const responses = data.carriers.flatMap(c => (c.response ? [c.response] : []));
  const zyg = zygosityOf(responses);
  const isIns = kind === 'ins';

  const goTo = () => {
    const pad = Math.max(1000, (length ?? 0) * 2);
    const mid = f.start + (Math.max(f.end, f.start) - f.start) / 2;
    useBrowserStore.getState().setViewport(f.chrom, Math.max(0, Math.round(mid - pad)), Math.round(mid + pad));
  };
  const nativePanel = useBrowserStore(s => s.panels.find(p => p.contentType === 'dataset' && p.datasetId === focus.datasetId && !p.readSubset)?.id ?? null);
  const expand = (() => {
    if (ownSelection && expandableAltBlock(ownSelection.difference)) return { run: () => { expandDifference(ownSelection); }, title: 'Open the insertion across this view (live lift)' };
    if (isIns && f.source === 'sv' && nativePanel && previews) return { run: () => { void toggleInsertExpanded(nativePanel); }, title: 'Show this dataset\'s panel with the insert expanded (carriers re-aligned; Preview)' };
    return null;
  })();
  const sourceSpan = (() => {
    if (graph?.showSource) return { run: graph.showSource, title: 'Move a source view (or a path view) to the inserted bases on a carrier path' };
    if (ownSelection && ownSelection.difference.src.contig && ownSelection.difference.src.start !== null) {
      return { run: () => { void openSourceView(ownSelection); }, title: 'Open the source assembly\'s reads at this difference (locally linked)' };
    }
    return null;
  })();
  const sequence = (() => {
    if (graph?.loadSequence) return { run: graph.loadSequence, title: 'Copy the carried graph allele\'s bases' };
    // Only this variant's own consensus: its dataset, reference and insertion (never another dataset's at this place).
    if (consensus && consensusIsFocus(consensus, focus, row, genomeOf, sameChrom)) {
      const seq = consensus.seq;
      return { run: async () => seq, title: 'Copy the lens consensus (Inspect › Reads)' };
    }
    return null;
  })();
  const copy = async () => {
    if (!sequence) return;
    try {
      const seq = await sequence.run();
      if (!seq) { say('No bases to copy.'); return; }
      await navigator.clipboard?.writeText(seq);
      say(`Copied ${seq.length.toLocaleString()} bases.`);
    } catch (e) { say(`Could not copy the sequence: ${String((e as Error)?.message ?? e)}`); }
  };

  return (
    <div className="flex flex-col gap-1 rounded border border-slate-200 p-2 dark:border-slate-700" data-testid="variants-card"
      data-kind={kind} data-variant-key={row?.variantKey ?? focus.variantKey ?? ''} data-seen-as={seen.join(' ')}>
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="rounded bg-violet-100 px-1 text-[10px] font-bold text-violet-800 dark:bg-violet-900/40 dark:text-violet-200" data-testid="variants-card-tag">{f.tag}</span>
        <span className="text-[13px] font-semibold text-ink" data-testid="variants-card-title">{f.word}{sizeText(kind, length) ? ` ${sizeText(kind, length)}` : ''}</span>
        <span className="font-mono text-ink-secondary" data-testid="variants-card-locus">{locusText(f.chrom, f.start)}</span>
        {zyg && (
          <span className="rounded bg-slate-100 px-1.5 font-medium dark:bg-slate-800" data-testid="variants-card-zygosity" data-from={zyg.from}
            title={zyg.from === 'graph' ? 'From the graph package\'s paths' : 'From the native evidence: the carrier share of the informative reads'}>{zyg.word}</span>
        )}
        <span className="flex-1" />
        {seen.map(s => (
          <span key={s} className={`rounded px-1 text-[10px] font-bold ${SEEN_AS[s]?.className ?? ''}`} title={SEEN_AS[s]?.title} data-testid="variants-card-seen-as" data-source={s}>
            {SEEN_AS[s]?.label ?? s}
          </span>
        ))}
      </div>
      {focus.label && <div className="text-[11px] text-ink-muted">{focus.label}</div>}
      {data.ambiguous.length > 1 && (
        <div className="text-[11px] text-ink-muted" role="note" data-testid="variants-card-ambiguous">
          Find lists {data.ambiguous.length} variants about as close to this one
          ({data.ambiguous.map(r => locusText(r.chrom, r.start)).join(', ')}): which one it is is not certain, so only its own
          dataset's carriers are counted here. Inspect it from its Find row to see the others.
        </div>
      )}
      <ul className="flex flex-col gap-0.5 text-[11px]" data-testid="variants-card-carriers">
        {data.carriers.map(c => (
          <li key={`${c.request.source}|${c.request.datasetId ?? ''}|${JSON.stringify(c.request.body.feature ?? '')}`} data-testid="variants-card-carrier-row"
            data-source={c.request.source} data-dataset={c.request.datasetId ?? ''}>
            <span className="font-medium">{c.request.source === 'graph' ? 'Graph paths' : label(c.request.datasetId)}</span>
            {c.request.source === 'lifted' ? ' (lifted)' : c.request.source === 'graph' ? ' (all bound datasets)' : ''}:{' '}
            {c.response ? <>
              <span className="tabular-nums" data-testid="variants-card-carrier-counts">{carrierLine(c.response.source, c.response.counts, c.response.tiers)}</span>
              {c.response.source !== 'native' && carriersByHap(c.response.reads).length > 0 && (
                <span className="text-ink-muted"> · carriers by haplotype: {carriersByHap(c.response.reads).map(([h, n]) => `${h} ${n}`).join(', ')}</span>
              )}
            </> : c.error ? <span className="text-ink-muted">not counted ({c.error})</span> : <span className="text-ink-muted">counting…</span>}
          </li>
        ))}
        {!data.carriers.length && !data.loading && (
          <li className="text-ink-muted">{data.findError ? `Carriers not counted: ${data.findError}` : 'No carrier counts for this variant (no SV, lift difference or graph insertion names it).'}</li>
        )}
        {!data.carriers.length && data.loading && <li className="text-ink-muted">Looking up where this variant is seen…</li>}
      </ul>
      <div className="flex flex-wrap items-center gap-1.5">
        <AnalysisButton onClick={goTo} data-testid="variants-card-goto" title="Move the view to this variant">Go to</AnalysisButton>
        <AnalysisButton onClick={() => expand?.run()} disabled={!expand} data-testid="variants-card-expand"
          title={expand?.title ?? (isIns ? 'Expand in place needs a lift difference inspected (Evidence), a native panel of its dataset with previews on, or the graph\'s own Expand' : 'Only insertions expand in place')}>Expand in place</AnalysisButton>
        <AnalysisButton onClick={() => sourceSpan?.run()} disabled={!sourceSpan} data-testid="variants-card-source-span"
          title={sourceSpan?.title ?? 'A source span exists for a graph insertion (Graph) or a lift difference inspected (Evidence)'}>Show source span</AnalysisButton>
        <AnalysisButton onClick={() => void copy()} disabled={!sequence} data-testid="variants-card-copy"
          title={sequence?.title ?? 'Bases come from a graph allele (Graph) or the lens consensus of this insertion in its own dataset (Reads)'}>Copy sequence</AnalysisButton>
        <span className="text-[11px] text-ink-muted" data-testid="variants-card-policy" title="Variants › Find › Evidence ▸ sets it; Find, the lens, Genotype and Compare read it">
          Evidence: confirmed{policy.includePutative ? ' + putative' : ''}{policy.includeConflicting ? ' + conflicting' : ''}{policy.includeAmbiguous ? ' + ambiguous' : ''} (shared policy)
        </span>
      </div>
      {note && <div className="text-[11px] text-ink-muted" role="status" data-testid="variants-card-note">{note}</div>}
    </div>
  );
}
