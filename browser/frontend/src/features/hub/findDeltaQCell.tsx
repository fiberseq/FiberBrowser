/**
 * The Find tables' Δ and q cell (mock 02): "+12 pp" with q under it, coloured by sign when q passes the threshold;
 * "—" when the feature was not testable (with the reason in the title). Use with useFindDeltaQ (findDeltaQ.ts).
 *
 * `as`: a `<td>` in a table (the default), a `<span>` in a flex row (the Footprints class list, the NFR variant rows,
 * the geometry list). `DeltaQHeader` is the column's header, with what Δ and q are in its tooltip.
 */
import type { DeltaQ } from './findDeltaQ';

const qText = (q: number | null) => (q == null ? '—' : q < 0.001 ? '<0.001' : q.toFixed(q < 0.01 ? 3 : 2));

/** What Δ and q are (the header's tooltip and the footnote's). */
export function deltaQHelp(datasetLabel: string, referenceLabel: string, qMax = 0.05): string {
  return `Δ: the change in share in ${datasetLabel} against ${referenceLabel} (the first open dataset), in percentage points.\n`
    + `q: the Differential engine's FDR-adjusted p (Benjamini–Hochberg over this run's features; Fisher's exact test per feature).\n`
    + `Coloured when q ≤ ${qMax}: red higher, blue lower than ${referenceLabel}.`;
}

/** Fixed width of a span cell (rows line up under DeltaQHeader). */
export const DELTA_Q_SPAN_W = 'w-[5.75rem]';

export function DeltaQHeader({ datasetLabel, referenceLabel, as = 'th', qMax = 0.05, testId = 'find-delta-q-head' }: {
  datasetLabel: string; referenceLabel: string; as?: 'th' | 'span'; qMax?: number; testId?: string;
}) {
  const body = <><span className="block truncate">Δ · q</span><span className="block truncate text-[10px] font-normal text-ink-muted">{datasetLabel}</span></>;
  const title = deltaQHelp(datasetLabel, referenceLabel, qMax);
  if (as === 'span') return <span className={`${DELTA_Q_SPAN_W} flex-shrink-0 px-1 text-right font-medium leading-3 text-gray-600 dark:text-gray-300`} data-testid={testId} title={title}>{body}</span>;
  return <th className="px-1 text-right font-medium" data-testid={testId} title={title}>{body}</th>;
}

export function DeltaQCell({ value, qMax = 0.05, testId = 'find-delta-q', as = 'td', dataset, pending = true, missing, againstLabel }: {
  value: DeltaQ | undefined; qMax?: number; testId?: string; as?: 'td' | 'span'; dataset?: string;
  /** The dataset's label this Δ is taken against when it is not the column's reference (DeltaQ.against). */
  againstLabel?: string;
  /** Still computing ("…"); settled without a value: "—" with `missing` (the reason) in the title. */
  pending?: boolean; missing?: string | null;
}) {
  const Tag = as;
  const base = as === 'span' ? `${DELTA_Q_SPAN_W} flex-shrink-0 whitespace-nowrap px-1 text-right text-[11px]` : 'px-1 text-right';
  if (!value && pending) return <Tag className={`${base} text-ink-muted`} data-testid={testId} data-dataset={dataset} data-pending="true" title="Computing Δ and q…">…</Tag>;
  if (!value) return <Tag className={`${base} text-ink-muted`} data-testid={testId} data-dataset={dataset} title={missing || 'No Δ and q for this one'}>—</Tag>;
  if (!value.testable || value.delta == null) return <Tag className={`${base} text-ink-muted`} data-testid={testId} data-dataset={dataset} title={value.reason ?? 'not testable'}>—</Tag>;
  const pp = Math.round(value.delta * 100);
  const called = value.q != null && value.q <= qMax;
  const tone = !called ? '' : pp > 0 ? 'text-red-700 dark:text-red-300' : pp < 0 ? 'text-blue-700 dark:text-blue-300' : '';
  return (
    <Tag className={`${base} tabular-nums ${tone}`} data-testid={testId} data-dataset={dataset} data-delta={value.delta} data-q={value.q ?? ''}
      data-against={value.against ?? undefined}
      title={`${againstLabel ? `vs ${againstLabel} (the first dataset this variant is compared in): ` : ''}Δ ${(value.delta * 100).toFixed(1)} pp (95% ${value.deltaLo != null ? (value.deltaLo * 100).toFixed(1) : '—'} to ${value.deltaHi != null ? (value.deltaHi * 100).toFixed(1) : '—'}), q ${qText(value.q)}; ${value.nA} / ${value.nB} reads`}>
      {pp > 0 ? '+' : pp < 0 ? '−' : ''}{Math.abs(pp)} pp <span className="text-[10px] text-ink-muted">q {qText(value.q)}</span>
      {/* (taken against another dataset than the column's: said in the cell, not only its title; Codex audit 63 G6 #16) */}
      {againstLabel && <span className="block text-[10px] text-ink-muted" data-testid={`${testId}-against`}>vs {againstLabel}</span>}
    </Tag>
  );
}
