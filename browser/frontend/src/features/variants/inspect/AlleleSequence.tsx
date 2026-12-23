/**
 * Inspect › Sequence's input line, and Identify on a graph allele (3.2.1, V4; mock 06): the lens consensus (Reads),
 * the observed read (Evidence › Identify observed) or a graph allele (Graph › Identify this allele).
 */
import { useBrowserStore } from '../../../stores/browserStore';
import { AnalysisButton } from '../../../components/controls/shared';
import { IdentifyTab } from '../../insertion/IdentifyTab';
import { useAlleleIdentify } from './alleleIdentify';

export function SequenceInputLine() {
  return (
    <div className="text-[11px] text-ink-muted" data-testid="variants-sequence-input">
      Input: the lens consensus (Reads) · or the observed read (Evidence) · or a graph allele (Graph › Identify this allele).
    </div>
  );
}

/** Identify on the graph allele chosen in Graph (while one is chosen). */
export function AlleleSequence() {
  const input = useAlleleIdentify(s => s.input);
  const dark = useBrowserStore(s => Boolean(s.darkMode));
  if (!input) return null;
  return (
    <div className="flex flex-col gap-1.5" data-testid="variants-sequence-allele" data-key={input.key}>
      <div className="flex flex-wrap items-center gap-2 text-[12px]">
        <span>Identifying: <span className="font-medium">{input.label}</span></span>
        <AnalysisButton variant="quiet" data-testid="variants-sequence-allele-clear" onClick={() => useAlleleIdentify.getState().set(null)}>
          Back to the lens consensus
        </AnalysisButton>
      </div>
      <IdentifyTab response={input.response} datasetId={input.datasetId} identifyKey={input.key} reversed={false} visible dark={dark} />
    </div>
  );
}
