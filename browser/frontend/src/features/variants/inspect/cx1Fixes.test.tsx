/**
 * Codex round-1 fixes in Variants › Inspect (3.2.1): a replacement keeps its geometry through focus resolution and a
 * restored session (HIGH 2); the exact SV before a neighbour (HIGH 4); Copy sequence bound to the variant's own
 * dataset, reference and identity (HIGH 9); a pooled SNP resolves its own dataset's scan (MED).
 */
import '../../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import '../../../plugins/builtinPanels';
import { useBrowserStore } from '../../../stores/browserStore';
import { resetPreviewsForTests } from '../../../utils/previewFeatures';
import { fetchJson } from '../../../api/sharedFetch';
import { useDifferenceSelection, type DifferenceSelection } from '../../differences/selectionStore';
import { VariantsPanel } from '../VariantsPanel';
import { setVariantsClassic } from '../variantsClassicFlag';
import { focusOfDifference, inspectVariant } from '../variantsOpeners';
import { normalizeVariantsState } from '../variantsState';
import { rowRef, type PoolDataset } from '../findModel';
import { svClusterOfFeature } from '../svFeatures';
import type { FindRow } from '../variantIdentity';

vi.mock('../../../api/sharedFetch', async importOriginal => ({
  ...(await importOriginal<typeof import('../../../api/sharedFetch')>()),
  fetchJson: vi.fn(),
}));
vi.mock('../../liveLift/api', async importOriginal => ({ ...(await importOriginal<typeof import('../../liveLift/api')>()), getDifferences: vi.fn(() => new Promise(() => {})), getDifferenceReads: vi.fn(() => new Promise(() => {})) }));
vi.mock('../../insertion/api', async importOriginal => ({ ...(await importOriginal<typeof import('../../insertion/api')>()) }));

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const wait = (ms: number) => act(async () => { await new Promise(r => setTimeout(r, ms)); });

const NATIVE = { id: 'aligned', label: 'Sample A · aligned', path: '/a.bam', data_type: 'bam' };
const NATIVE_B = { id: 'other', label: 'Sample B · aligned', path: '/b.bam', data_type: 'bam' };
const POOL: PoolDataset[] = [{ id: 'aligned', label: 'A', kind: 'native' }, { id: 'other', label: 'B', kind: 'native' }];

let container: HTMLDivElement;
let root: Root;
const q = (id: string) => document.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;

function routeFetch(find: unknown = { rows: [], graph: { status: 'no_graph' } }) {
  vi.mocked(fetchJson).mockImplementation(((url: string) => {
    if (url.includes('/api/variants/find')) return Promise.resolve(find);
    if (url.includes('/api/variants/carriers')) return Promise.reject(new Error('API error 409: not counted here'));
    return new Promise(() => {});
  }) as never);
}

beforeEach(() => {
  localStorage.clear();
  setVariantsClassic(false, false);
  resetPreviewsForTests(true);
  routeFetch();
  useDifferenceSelection.getState().select(null);
  useBrowserStore.setState({
    chrom: 'chrT', start: 0, end: 4000, _historyStack: [], _historyPointer: -1, selectedFeatures: [], showDuplicateReads: false,
    datasets: [NATIVE, NATIVE_B] as never,
    panels: [
      { id: 'p-native', contentType: 'dataset', datasetId: 'aligned', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 },
      { id: 'p-other', contentType: 'dataset', datasetId: 'other', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 1 },
    ],
  } as never);
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  useDifferenceSelection.getState().select(null);
});

/** An insertion-classified replacement: 10 reference bp replaced by 110 bp (the SV row's cluster). */
const REPLACEMENT = { source: 'sv', dataset: 'aligned', datasetId: 'aligned', id: 'I:1000:100', t: 'I', ref: 1000, len: 100, end: 1010, ref_len: 10, alt_len: 110 };
const replacementRow = (): FindRow => ({ variantKey: 'chrT|ins|1000|99-107', kind: 'ins', chrom: 'chrT', start: 1000, end: 1000, length: 100, matched: false,
  seen_as: ['sv'], aliases: [REPLACEMENT as never], findKinds: ['svs', 'insertions'], cells: {} });

describe('HIGH 2: a replacement keeps its geometry (end, ref_len, alt_len)', () => {
  const expectReplacement = () => {
    const d = useDifferenceSelection.getState().selection?.difference;
    expect(d).toMatchObject({ kind: 'replacement', t_start: 1000, t_end: 1010, ref_bp: 10, alt_bp: 110 });
  };

  it('Find row → focus → a restored session (JSON) → Evidence selects the 10 → 110 bp replacement', async () => {
    const focus = JSON.parse(JSON.stringify(rowRef(replacementRow(), POOL)));
    const saved = JSON.parse(JSON.stringify({ tab: 'inspect', inspect: { view: 'evidence' }, focus }));
    expect(normalizeVariantsState(saved).focus).toMatchObject({ id: 'I:1000:100' });
    act(() => { useBrowserStore.getState().openAnalysisPanel('variants' as never);
      useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.contentType === 'variants' ? { ...p, variants: saved } : p)) })); });
    act(() => root.render(<VariantsPanel />));
    await wait(30);
    expectReplacement();
  });

  it('inspectVariant (a hub link, ⌘K) on the replacement\'s ref selects the replacement', () => {
    const focus = { ...rowRef(replacementRow(), POOL), id: 'D:1000:10', svShape: undefined } as never;
    // (a deletion-classified ref without its shape stays a plain deletion: nothing to keep)
    act(() => { inspectVariant(focus); });
    expect(useDifferenceSelection.getState().selection?.difference).toMatchObject({ kind: 'deletion', ref_bp: 10, alt_bp: 0 });
    act(() => { useDifferenceSelection.getState().select(null); inspectVariant(rowRef({ ...replacementRow(), aliases: [{ ...REPLACEMENT, t: 'D', id: 'D:1000:100', len: 100, end: 1100, ref_len: 100, alt_len: 20 } as never] }, POOL)); });
    expect(useDifferenceSelection.getState().selection?.difference).toMatchObject({ kind: 'replacement', t_end: 1100, ref_bp: 100, alt_bp: 20 });
  });

  it('the card\'s native carriers ask for a deletion-classified replacement\'s own span (ref_end)', async () => {
    const { carrierRequests } = await import('./inspectModel');
    const alias = { ...REPLACEMENT, t: 'D', id: 'D:1000:100', len: 100, end: 1100, ref_len: 100, alt_len: 20 };
    const focus = JSON.parse(JSON.stringify(rowRef({ ...replacementRow(), aliases: [alias as never] }, POOL)));
    const [req] = carrierRequests(null, focus, { window: () => [0, 4000], graphAllowed: false, liftedAllowed: false });
    expect(req.body).toMatchObject({ t: 'D', ref: 1000, len: 100, ref_end: 1100 });
    const plain = carrierRequests(null, { kind: 'sv', source: 'aligned', id: 'D:1000:100', datasetId: 'aligned', chrom: 'chrT', start: 1000, end: 1100 } as never,
      { window: () => [0, 4000], graphAllowed: false, liftedAllowed: false });
    expect(plain[0].body).not.toHaveProperty('ref_end');
  });

  it('an inspected replacement on the reads gives a focus that keeps its shape', () => {
    const selection = { datasetId: 'aligned', panelId: 'p-native', viewKey: 'k', chrom: 'chrT',
      difference: { id: 'I:1000:100', hap: '', hap_label: '', source: 'reads', kind: 'replacement', reason: 'geometry_only', t_start: 1000, t_end: 1010,
        ref_bp: 10, alt_bp: 110, chain: null, strand: null, src: { contig: 'chrT', start: null, end: null }, grch38: null, alt: null } } as unknown as DifferenceSelection;
    const focus = JSON.parse(JSON.stringify(focusOfDifference(selection)));
    expect(focus).toMatchObject({ kind: 'sv', id: 'I:1000:110', datasetId: 'aligned' });
    expect(svClusterOfFeature(focus)).toMatchObject({ t: 'I', ref: 1000, end: 1010, ref_len: 10, alt_len: 110 });
  });
});

describe('HIGH 4: the exact SV before a neighbour; an ambiguous match is said, not guessed', () => {
  const svRow = (ref: number, extra: Record<string, unknown> = {}): FindRow => ({ variantKey: `chrT|ins|${ref}|99-107`, kind: 'ins', chrom: 'chrT', start: ref, end: ref,
    length: 100, matched: true, seen_as: ['sv', 'graph'], findKinds: ['svs', 'insertions'], cells: {},
    aliases: [{ source: 'sv', dataset: 'aligned', datasetId: 'aligned', id: `I:${ref}:100`, t: 'I', ref, len: 100 }, { source: 'graph', id: `ins:g:${ref}`, registration_id: 'g', revisions: {} }, ...(extra.aliases as never[] ?? [])] });
  const focusAt = (ref: number) => ({ kind: 'sv', source: 'aligned', id: `I:${ref}:100`, datasetId: 'aligned', chrom: 'chrT', start: ref, end: ref + 1 }) as never;

  it('inspecting I:1040:100 resolves its own row, not I:1000:100 listed first', async () => {
    const { resolveFindRow, matchFindRow } = await import('./inspectModel');
    const rows = [svRow(1000), svRow(1040)];
    expect(matchFindRow(rows, focusAt(1040))?.start).toBe(1040);
    expect(matchFindRow(rows, focusAt(1000))?.start).toBe(1000);
    // a jittered ref (another view's clustering) still finds the clearly nearest row
    expect(resolveFindRow(rows, focusAt(1043))).toMatchObject({ row: { start: 1040 }, ambiguous: [] });
    // half-way between two: ambiguous, no row (no other dataset's or graph alias is guessed)
    const mid = resolveFindRow(rows, focusAt(1020));
    expect(mid.row).toBeNull();
    expect(mid.ambiguous.map(r => r.start)).toEqual([1000, 1040]);
  });

  it('the card says an ambiguous match and asks only the focus\'s own carriers', async () => {
    routeFetch({ rows: [svRow(1000), svRow(1040)], graph: { status: 'computed' } });
    act(() => { useBrowserStore.getState().openAnalysisPanel('variants' as never);
      useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.contentType === 'variants' ? { ...p, variants: { tab: 'inspect', inspect: { view: 'evidence' }, focus: focusAt(1020) } } : p)) })); });
    act(() => root.render(<VariantsPanel />));
    await wait(40);
    expect(q('variants-card-ambiguous')?.textContent).toMatch(/2 variants/);
    expect([...document.querySelectorAll('[data-testid="variants-card-carrier-row"]')].map(e => (e as HTMLElement).dataset.source)).toEqual(['native']);
  });

  it('G7 #7: the graph alias\'s carriers read every dataset\'s displayed reads (per-dataset maps)', async () => {
    routeFetch({ rows: [svRow(1000)], graph: { status: 'computed' } });
    useBrowserStore.setState({ filteredReadIds: { other: new Set<string>() } } as never);
    act(() => { useBrowserStore.getState().openAnalysisPanel('variants' as never);
      useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.contentType === 'variants' ? { ...p, variants: { tab: 'inspect', inspect: { view: 'evidence' }, focus: focusAt(1000) } } : p)) })); });
    act(() => root.render(<VariantsPanel />));
    await wait(40);
    const graph = vi.mocked(fetchJson).mock.calls.map(c => JSON.parse(String((c[1] as RequestInit | undefined)?.body ?? '{}')))
      .filter(b => b.source === 'graph').at(-1);
    expect(graph?.read_ids).toEqual({ other: [] });
    useBrowserStore.setState({ filteredReadIds: {} } as never);
  });

  it('an inspected neighbour is not this focus\'s difference (Evidence selects the focus\'s own SV)', async () => {
    const { focusIsSelection } = await import('../variantsOpeners');
    const { nativeDifference } = await import('../../differences/selection');
    const sel = (ref: number) => ({ datasetId: 'aligned', panelId: 'p-native', viewKey: 'k', chrom: 'chrT',
      difference: nativeDifference({ id: `I:${ref}:100`, t: 'I', ref, len: 100, end: ref }, 'chrT') }) as DifferenceSelection;
    expect(focusIsSelection(focusAt(1040), sel(1000))).toBe(false);
    expect(focusIsSelection(focusAt(1040), sel(1040))).toBe(true);
    // the same SV under another id (a read's own event) is still this focus's difference
    const read = { ...sel(1040), difference: { ...sel(1040).difference, id: 'native:chrT:1040:1040:100' } };
    expect(focusIsSelection(focusAt(1040), read)).toBe(true);
  });
});

describe('HIGH 9: Copy sequence copies only this variant\'s own consensus', () => {
  const card = async (focus: Record<string, unknown>) => {
    const { VariantCard } = await import('./VariantCard');
    const { DEFAULT_EVIDENCE_POLICY } = await import('../variantIdentity');
    act(() => root.render(<VariantCard focus={focus as never} policy={DEFAULT_EVIDENCE_POLICY}
      data={{ loading: false, row: null, ambiguous: [], find: null, findError: null, carriers: [] } as never} />));
    return q('variants-card-copy')!.hasAttribute('disabled') ? 'disabled' : 'enabled';
  };
  const ins = (datasetId: string, ref: number, len: number) => ({ kind: 'sv', source: datasetId, id: `I:${ref}:${len}`, datasetId, chrom: 'chrT', start: ref, end: ref + 1 });

  it('binds the lens consensus to its dataset, reference and insertion', async () => {
    const { useLensConsensus } = await import('../../insertion/lensConsensus');
    const { datasetPanelView } = await import('../../../utils/panelScope');
    const genome = datasetPanelView(useBrowserStore.getState() as never, 'aligned').genome ?? null;
    act(() => useLensConsensus.getState().put('variants', { datasetId: 'aligned', chrom: 'chrT', genome, pos: 1000, ref: 1000, len: 100, seq: 'ACGT' } as never));
    expect(await card(ins('aligned', 1000, 100))).toBe('enabled');
    // another dataset's insertion at the same place: not its bases
    expect(await card(ins('other', 1000, 100))).toBe('disabled');
    // another insertion of this dataset within 50 bp: not its bases either
    expect(await card(ins('aligned', 1030, 300))).toBe('disabled');
    // a consensus on another reference
    act(() => useLensConsensus.getState().put('variants', { datasetId: 'aligned', chrom: 'chrT', genome: 'another-reference', pos: 1000, ref: 1000, len: 100, seq: 'ACGT' } as never));
    expect(await card(ins('aligned', 1000, 100))).toBe('disabled');
    act(() => useLensConsensus.getState().put('variants', null));
  });
});

describe('MED: a pooled SNP of another dataset resolves its own dataset\'s scan', () => {
  const snp = (pos: number, a: [string, string]) => ({ id: `${pos}:snv:${a[0]}/${a[1]}`, pos, kind: 'snv', ref: a[0], alleles: a, alt: a[1], length: 1, depth: 20,
    counts: { [a[0]]: 15, [a[1]]: 5 }, minor: 5, maf: 0.25, strands: { fwd: { depth: 10, minor: 2, major: 8 }, rev: { depth: 10, minor: 3, major: 7 } },
    strand_balance: 0.4, both_strands: true, daf_safe: null, daf_reason: '', low_depth: false, passes: true });
  const KEY_A = 'aligned|chrT|0|4000|0.1|8|true|10|20|30|auto|false|false|abc';
  const KEY_B = 'other|chrT|0|4000|0.1|8|true|10|20|30|auto|false|false|def';
  const scanOf = (ds: string, key: string, snps: unknown[]) => ({ scan_key: key, dataset_id: ds, region: { chrom: 'chrT', start: 0, end: 4000 }, params: {}, mode: 'basecall',
    chemistry: null, reference: 'fasta', n_reads: 20, median_depth: 20, fixed: 0, snps, directions: { CT: 0, GA: 0, none: 0 }, hp: { tagged: 0, values: {}, untagged: 20 },
    daf_policy: '', elapsed_ms: 1, cached: true });
  // Find's ref of B's SNP (V3): the hub's var.snp hit of B's scan, no datasetId.
  const findRef = { kind: 'var-snp', source: `browser:snp:other:${KEY_B}`, id: 'snp:other:chrT:500:snv:A/T', chrom: 'chrT', start: 500, end: 501,
    hubHit: { setId: `browser:snp:other:${KEY_B}`, hitId: 'snp:other:chrT:500:snv:A/T', typeId: 'var.snp', chrom: 'chrT', start: 500, end: 501, datasets: ['other'] } };

  const open = async () => {
    act(() => { useBrowserStore.getState().openAnalysisPanel('variants' as never);
      useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.contentType === 'variants' ? { ...p, variants: { datasetId: 'aligned', tab: 'inspect', inspect: { view: 'reads' }, focus: findRef } } : p)) })); });
    act(() => root.render(<VariantsPanel />));
    await wait(40);
  };

  it('from this page\'s scans: B\'s SNP shows B\'s counts, and its reads are grouped in B', async () => {
    const { useVariantsStore } = await import('../variantsState');
    useVariantsStore.setState({ scans: { [KEY_A]: scanOf('aligned', KEY_A, [snp(500, ['A', 'G'])]) as never, [KEY_B]: scanOf('other', KEY_B, [snp(500, ['A', 'T'])]) as never },
      latest: { aligned: KEY_A, other: KEY_B } });
    await open();
    expect(q('variants-snp-focus')?.dataset.missing).toBeUndefined();
    expect(q('variants-snp-focus')?.dataset.snp).toBe('500:snv:A/T');
    await act(async () => { q('variants-snp-group')!.click(); await Promise.resolve(); });
    // V5: the 3.2.1 layout groups through the one engine (/api/variants/genotype), in B's dataset with B's SNP.
    const call = vi.mocked(fetchJson).mock.calls.find(([url]) => String(url).includes('/api/variants/genotype'));
    const body = JSON.parse(String((call?.[1] as RequestInit).body));
    expect(body).toMatchObject({ datasets: ['other'] });
    expect(JSON.stringify(body.refs)).toContain('500:snv:A/T');
  });

  it('not in this page\'s scans: B\'s cached scan is asked of the server (its region, from the scan key)', async () => {
    const { useVariantsStore } = await import('../variantsState');
    useVariantsStore.setState({ scans: { [KEY_A]: scanOf('aligned', KEY_A, [snp(500, ['A', 'G'])]) as never }, latest: { aligned: KEY_A } });
    vi.mocked(fetchJson).mockImplementation(((url: string, init?: RequestInit) => {
      if (url.includes('/api/variants/snps')) {
        const b = JSON.parse(String(init?.body));
        return Promise.resolve(b.dataset_id === 'other' ? scanOf('other', KEY_B, [snp(500, ['A', 'T'])]) : scanOf('aligned', KEY_A, []));
      }
      return new Promise(() => {});
    }) as never);
    await open();
    const call = vi.mocked(fetchJson).mock.calls.find(([url, init]) => String(url).includes('/api/variants/snps') && JSON.parse(String((init as RequestInit).body)).dataset_id === 'other');
    expect(JSON.parse(String((call?.[1] as RequestInit).body))).toMatchObject({ dataset_id: 'other', chrom: 'chrT', start: 0, end: 4000 });
    expect(q('variants-snp-focus')?.dataset.snp).toBe('500:snv:A/T');
  });
});

describe('Codex audit 63 D-13: an insertion-classified replacement keeps its reference span', () => {
  it("Inspect's native carriers send ref_end for an insertion-classified replacement, and a richer alias wins", async () => {
    const { carrierRequests } = await import('./inspectModel');
    const opts = { window: () => [0, 4000] as [number, number], graphAllowed: false, liftedAllowed: false };
    const focus = { kind: 'sv', source: 'aligned', id: 'I:1000:100', datasetId: 'aligned', chrom: 'chrT', start: 1000, end: 2000,
      svShape: { end: 2000, ref_len: 1000, alt_len: 1100 } } as never;
    expect(carrierRequests(null, focus, opts)[0].body).toMatchObject({ t: 'I', ref: 1000, len: 100, ref_end: 2000 });
    // a geometry-free focus, then the row's alias of the same dataset with its span: the alias's request is the one
    const bare = { kind: 'sv', source: 'aligned', id: 'I:1000:100', datasetId: 'aligned', chrom: 'chrT', start: 1000, end: 1001 } as never;
    const row = { variantKey: 'k', kind: 'rep', chrom: 'chrT', start: 1000, end: 2000, length: 100,
      aliases: [{ source: 'sv', dataset: 'aligned', t: 'I', ref: 1000, len: 100, end: 2000, ref_len: 1000, alt_len: 1100 }] } as never;
    const reqs = carrierRequests(row, bare, opts);
    expect(reqs).toHaveLength(1);
    expect(reqs[0].body).toMatchObject({ ref_end: 2000 });
  });

  it('the selection bridge keeps svShape both ways', async () => {
    const { applyFeatureSelectionUpdate, selectionSnapshot } = await import('../../hub/selectionParity');
    const { useBrowserStore } = await import('../../../stores/browserStore');
    const shape = { end: 2000, ref_len: 1000, alt_len: 1100 };
    applyFeatureSelectionUpdate({ mode: 'replace', refs: [{ kind: 'sv', source: 'aligned', id: 'I:1000:100', dataset_id: 'aligned',
      chrom: 'chrT', start: 1000, end: 2000, sv_shape: shape }] });
    expect((useBrowserStore.getState().selectedFeatures[0] as never as { svShape: unknown }).svShape).toEqual(shape);
    expect((selectionSnapshot().refs[0] as Record<string, unknown>).sv_shape).toEqual(shape);
  });
});
