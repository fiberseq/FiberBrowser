/**
 * DddA CpG mask, shared by the New run wizard and the Library re-call: a policy (--cpg-mask-policy) or off
 * (--no-use-m5c). unmethylated-only is FiberHMM's default and is never passed. The values come from the installed
 * FiberHMM (/api/pipeline/status cpg_mask_policies, read from its --help): a value it does not list is shown
 * disabled with a one-line note.
 */
import type { CpgMaskPolicy } from '../../../api/pipeline';

export const CPG_DEFAULT_POLICY: CpgMaskPolicy = 'unmethylated-only';
export const CPG_OFF_NOTE = 'Off needs a FiberHMM with --no-use-m5c.';

/** One plain sentence per value. */
export const CPG_MASK_HELP: Record<CpgMaskPolicy, string> = {
  'unmethylated-only': 'Default: every CpG is left out of calling except inside regions fiberhmm-tag-m5c marked as unmethylated. DddA cannot mark methylated CpGs, so they would look like footprints.',
  'methylated-only': 'Methylated regions only: only CpGs inside regions marked as methylated are left out; every other CpG counts (the pre-3.0 setting).',
  off: 'Off: every CpG counts. For organisms without CpG methylation, such as Drosophila.',
};

const LABELS: Record<CpgMaskPolicy, string> = {
  'unmethylated-only': 'All CpGs except unmethylated regions (default)',
  'methylated-only': 'Only CpGs in methylated regions',
  off: 'Off',
};

const ORDER: CpgMaskPolicy[] = ['unmethylated-only', 'methylated-only', 'off'];

/** Can this FiberHMM take the value? ``policies`` null/undefined: not known (only the default is sure). */
export function cpgMaskSupported(policy: CpgMaskPolicy, policies: readonly string[] | null | undefined): boolean {
  if (policy === CPG_DEFAULT_POLICY) return true;
  if (!policies) return true;   // not readable: the server checks the run against the pipeline's --help
  return policies.includes(policy);
}

export function CpgMaskControl({ value, onChange, policies, className, testId = 'cpg-mask', disabled }: {
  value: CpgMaskPolicy;
  onChange: (value: CpgMaskPolicy) => void;
  policies: readonly string[] | null | undefined;
  className?: string;
  testId?: string;
  disabled?: boolean;
}) {
  const offOk = cpgMaskSupported('off', policies);
  return (
    <span className="flex flex-col gap-0.5 min-w-0">
      <select className={className} value={value} disabled={disabled}
        onChange={e => onChange(e.target.value as CpgMaskPolicy)} data-testid={testId}>
        {ORDER.map(p => (
          <option key={p} value={p} disabled={!cpgMaskSupported(p, policies) && p !== value}>
            {p === 'off' && !offOk ? 'Off (needs a newer FiberHMM)' : LABELS[p]}
          </option>
        ))}
      </select>
      <span className="text-[11px] text-gray-500 dark:text-gray-400" data-testid={`${testId}-help`}>{CPG_MASK_HELP[value] ?? ''}</span>
      {!offOk && <span className="text-[11px] text-gray-400" data-testid={`${testId}-needs`}>{CPG_OFF_NOTE}</span>}
    </span>
  );
}
