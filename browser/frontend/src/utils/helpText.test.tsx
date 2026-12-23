import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { helpNodes, helpPlain } from './helpText';

describe('parameter help text', () => {
  it('renders backticked flags as code and leaves plain text alone', () => {
    expect(renderToStaticMarkup(<p>{helpNodes('Cores to use. `cores`, `--cores`')}</p>)).toBe(
      '<p>Cores to use. <code class="rounded bg-gray-100 px-0.5 font-mono text-[10px] dark:bg-white/10">cores</code>, '
      + '<code class="rounded bg-gray-100 px-0.5 font-mono text-[10px] dark:bg-white/10">--cores</code></p>');
    expect(helpNodes('No flag here.')).toBe('No flag here.');
    expect(helpNodes('')).toBeNull();
  });
  it('drops backticks for tooltips', () => {
    expect(helpPlain('Minimum MAPQ. `--min-mapq`')).toBe('Minimum MAPQ. --min-mapq');
  });
});
