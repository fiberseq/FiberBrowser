/**
 * Merge audit 63: Hide terminal gaps / Max gap (3.1.4) is part of every Variants request and identity on 3.2.1 —
 * Find's scan identity and its linkage (FindTab's `identity` / `linkageIdentity` carry signalFilterUrl), Inspect's SNP
 * linkage (snpReadIdentity), and the SNP scan / SV / Genotype requests (signalFilterUrl on their URLs): a Max gap change
 * is another read set, so a result read under another Max gap is never shown or reused.
 */
import '../testSetup';
import { afterEach, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { signalFilterUrl } from '../../utils/signalFilters';
import { snpReadIdentity } from './inspect/SnpFocus';

const gapOf = (url: string) => new URLSearchParams(url.split('?')[1] ?? '').get('max_terminal_gap');

afterEach(() => useBrowserStore.setState({ hideTerminalGaps: true, terminalGapThreshold: 500 } as never));

describe('Max gap in the Variants requests and identities', () => {
  it('every Variants route carries Max gap off its default (0 when Hide terminal gaps is off)', () => {
    const routes = ['/api/variants/find', '/api/variants/snps', '/api/variants/alleles', '/api/variants/svs',
      '/api/variants/sv_linkage', '/api/variants/carriers', '/api/variants/genotype', '/api/variants/quantify',
      '/api/sv/scan', '/api/sv/split'];
    useBrowserStore.setState({ hideTerminalGaps: true, terminalGapThreshold: 500 } as never);
    for (const r of routes) expect(gapOf(signalFilterUrl(r)), r).toBeNull();      // the default: URLs unchanged
    useBrowserStore.setState({ terminalGapThreshold: 200 } as never);
    for (const r of routes) expect(gapOf(signalFilterUrl(r)), r).toBe('200');
    useBrowserStore.setState({ hideTerminalGaps: false } as never);
    for (const r of routes) expect(gapOf(signalFilterUrl(r)), r).toBe('0');
  });

  it("Inspect's SNP linkage identity changes with Max gap (a check read under another Max gap is cleared)", () => {
    const ids = [500, 200].map(t => {
      useBrowserStore.setState({ hideTerminalGaps: true, terminalGapThreshold: t } as never);
      return snpReadIdentity(useBrowserStore.getState(), 'A');
    });
    useBrowserStore.setState({ hideTerminalGaps: false } as never);
    ids.push(snpReadIdentity(useBrowserStore.getState(), 'A'));
    expect(new Set(ids).size).toBe(3);
  });
});
