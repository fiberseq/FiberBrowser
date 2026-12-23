import { describe, expect, it } from 'vitest';
import { formatRate, formatTransfer, genomeDownloadSteps, genomeDownloadView } from './genomeDownloadProgress';

const running = { genome_id: 'hg38', state: 'running' as const, run: 2 };

describe('genome download card text', () => {
  it('is starting until this run reports (no status, or a previous run finished)', () => {
    expect(genomeDownloadView('hg38', 'genes', null).stage).toBe('Starting…');
    const old = genomeDownloadView('hg38', 'genes', { genome_id: 'hg38', state: 'finished', stage: 'indexing', bytes: 9, total: 9 });
    expect(old.stage).toBe('Starting…');
    expect(old.progress).toBeNull();
  });

  it('fills the bar by bytes of the announced total, with the rate and the host', () => {
    const v = genomeDownloadView('hg38', 'genes', {
      ...running, stage: 'downloading', item: 'genes', url: 'https://ftp.example.org/gencode.gtf.gz',
      bytes: 12_300_000, total: 45_600_000, rate: 35_200,
    });
    expect(v.stage).toBe('Downloading hg38 genes from ftp.example.org');
    expect(v.determinate).toBe(true);
    expect(v.progress).toEqual({ fraction: 12_300_000 / 45_600_000, completed: 12.3, total: 45.6, unit: 'MB' });
    expect(v.message).toBe('35 KB/s');
    expect(v.stepIndex).toBe(0);
  });

  it('is indeterminate when the server gives no size, or the bytes outgrew it', () => {
    const none = genomeDownloadView('dm6', 'genes', { ...running, stage: 'downloading', item: 'genes', bytes: 800_000, total: null, rate: 4_000 });
    expect(none.progress).toBeNull();
    expect(none.message).toBe('800 KB received · 4.0 KB/s · size not given by the server');
    const outgrown = genomeDownloadView('dm6', 'genes', { ...running, stage: 'downloading', item: 'genes', bytes: 2_000, total: 1_000 });
    expect(outgrown.determinate).toBe(false);
  });

  it('names the later stages: decompressing, then "Indexing genes…"', () => {
    expect(genomeDownloadView('hg38', 'genes', { ...running, stage: 'decompressing', item: 'genes' })).toMatchObject({ stage: 'Decompressing hg38 genes…', stepIndex: 1 });
    expect(genomeDownloadView('hg38', 'genes', { ...running, stage: 'indexing', item: 'genes' })).toMatchObject({ stage: 'Indexing genes…', stepIndex: 2 });
  });

  it('walks a whole genome through sequence, then genes', () => {
    expect(genomeDownloadSteps('genome').map(s => s.label)).toEqual(['Sequence', 'Index sequence', 'Genes', 'Index genes']);
    expect(genomeDownloadView('dm6', 'genome', { ...running, stage: 'downloading', item: 'sequence', bytes: 1, total: 10 }).stepIndex).toBe(0);
    expect(genomeDownloadView('dm6', 'genome', { ...running, stage: 'indexing', item: 'sequence' })).toMatchObject({ stage: 'Indexing dm6 sequence…', stepIndex: 1 });
    expect(genomeDownloadView('dm6', 'genome', { ...running, stage: 'downloading', item: 'genes', bytes: 1, total: 10 }).stepIndex).toBe(2);
    expect(genomeDownloadView('dm6', 'genome', { ...running, stage: 'indexing', item: 'genes' }).stepIndex).toBe(3);
  });

  it('says a cancel is under way', () => {
    expect(genomeDownloadView('hg38', 'genes', { ...running, state: 'cancelling', stage: 'downloading', item: 'genes', bytes: 1, total: 5 }).state).toBe('cancelling');
  });

  it('formats sizes and rates', () => {
    expect(formatTransfer(0)).toBe('0 KB');
    expect(formatTransfer(999)).toBe('1 KB');
    expect(formatTransfer(3_210_000_000)).toBe('3.21 GB');
    expect(formatRate(null)).toBeNull();
    expect(formatRate(1_500_000)).toBe('1.5 MB/s');
  });
});
