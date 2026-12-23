/**
 * Parameter help text: plain sentences, with a CLI flag or Python name at the end in `backticks`.
 * helpNodes renders the backticked parts as <code>; helpPlain drops the backticks (tooltips, title attributes).
 */
import { Fragment, type ReactNode } from 'react';

export function helpNodes(text: string | null | undefined): ReactNode {
  if (!text) return null;
  const parts = text.split('`');
  if (parts.length < 3) return text;
  return parts.map((part, i) => i % 2
    ? <code key={i} className="rounded bg-gray-100 px-0.5 font-mono text-[10px] dark:bg-white/10">{part}</code>
    : <Fragment key={i}>{part}</Fragment>);
}

export function helpPlain(text: string | null | undefined): string {
  return (text ?? '').replace(/`/g, '');
}
