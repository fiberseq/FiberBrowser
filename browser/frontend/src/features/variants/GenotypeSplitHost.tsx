/**
 * The one genotype action's Split into panels… dialog (genotypeActions.ts), wherever the action ran (Genotype, the SNP
 * selection, the feature chip, Combinations): 3.2.0's dialog (top 4 ticked, asks above the soft limit, at most 16),
 * over every dataset whose reads were grouped.
 */
import { useEffect } from 'react';
import { useGenotypeStore } from './genotypeActions';
import { VariantSplitDialog } from './VariantSplitDialog';
import { normalizeVariantsState, updateVariantsState, useVariantsPanelState } from './variantsState';

export function GenotypeSplitHost({ inPanel = false }: {
  /** The Variants panel's own host: while one is mounted, the app-wide host (registerBrowserHost) stays empty. */
  inPanel?: boolean;
}) {
  const pending = useGenotypeStore(s => s.pending);
  const panelHosts = useGenotypeStore(s => s.panelHosts);
  const panelState = useVariantsPanelState();
  useEffect(() => {
    if (!inPanel) return;
    useGenotypeStore.setState(s => ({ panelHosts: s.panelHosts + 1 }));
    return () => useGenotypeStore.setState(s => ({ panelHosts: Math.max(0, s.panelHosts - 1) }));
  }, [inPanel]);
  if (!pending || (!inPanel && panelHosts > 0)) return null;
  const soft = normalizeVariantsState(panelState).splitSoftLimit;
  // (a pooled split's SV columns are per dataset: the largest dataset's count)
  const svs = Math.max(pending.split.rule.splitSvs?.length ?? 0,
    ...Object.values(pending.split.ruleBy ?? {}).map(r => r.splitSvs?.length ?? 0));
  return (
    <VariantSplitDialog split={pending.split} ticked={pending.ticked} datasetId={pending.datasetId} title={pending.title}
      snps={pending.snps as never} softLimit={soft} onSoftLimit={panelState ? n => updateVariantsState({ splitSoftLimit: n }) : undefined}
      onClose={() => useGenotypeStore.getState().close()}
      onOpened={n => useGenotypeStore.getState().note({ origin: 'genotype', action: 'split', title: pending.title, at: Date.now(),
        message: `Opened ${n} panel${n === 1 ? '' : 's'} by ${pending.title}.` })}
      key={pending.title + JSON.stringify(pending.ticked ?? [])}
      note={svs > 1
        ? 'With several SVs the panels stay on the reference; a panel whose reads all carry an insertion can show it expanded: “Expand …” in its header, or in its “…” menu when the panel is narrow.'
        : undefined} />
  );
}
