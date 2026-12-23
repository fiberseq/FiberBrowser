/** The graph Quantify card shows numbers only for the request it is showing: insertion A's answer never stays under
 * insertion B's title, a failed request shows its failure (no stale table), and a graph revision change asks again. */
import fs from 'node:fs';
import path from 'node:path';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../../stores/browserStore';
import { GraphCarrierError, fetchGraphQuant, type GraphFeatureRef, type GraphQuantResponse } from './api';
import { registerGraphQuantState } from './store';
import { GraphQuantCard } from './GraphQuantCard';

vi.mock('./api', async original => ({ ...(await original<typeof import('./api')>()), fetchGraphQuant: vi.fn() }));
(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
registerGraphQuantState();

const ROOT = path.resolve(__dirname, '../../../../../..');
const c = JSON.parse(fs.readFileSync(path.join(ROOT, 'tests/fixtures/window_quant/graph_input.json'), 'utf8')).cases[0];

const REV = { package: 'p', graph: 'g', db: 'd', maps: 'm' };
const refA: GraphFeatureRef = { registrationId: 'g1', revisions: REV, target: 'grch38_chr3', contig: 'chr3', position: 1100, bp: 310 };
const refB: GraphFeatureRef = { ...refA, position: 2200, bp: 95 };

const answer = (ref: GraphFeatureRef, id: string): GraphQuantResponse => ({
  feature: { id, contig: ref.contig, position: ref.position, bp: ref.bp, zygosity: 'heterozygous' } as never,
  options: {}, comparison: 'carriers-datasets', measures: c.defs,
  data: Object.fromEntries(Object.entries(c.units).map(([k, u]) => [k, { units: u as Record<string, number[]> }])),
  groups: c.groups, assignments: c.assignments, boundsBp: c.boundsBp, observations: [],
  counts: { carrier: 7, 'non-carrier': 5, 'not covering': 1 }, notes: [], header: ['A header'],
  profile: { axis: 'scaled', allele_bp: ref.bp ?? 0, flank: 100, bins: [], series: [] },
});

const card = () => document.querySelector('[data-testid="graph-quant-card"]') as HTMLElement;
const text = (id: string) => document.querySelector(`[data-testid="${id}"]`)?.textContent ?? null;
const cells = () => JSON.parse(document.querySelector('[data-testid="graph-quant-cells"]')!.getAttribute('data-cells')!);

describe('GraphQuantCard request identity', () => {
  let container: HTMLDivElement, root: Root;
  const openRef = (ref: GraphFeatureRef) => act(async () => {
    useBrowserStore.setState(s => ({ graphQuant: { ...s.graphQuant, open: { panelId: 'host', ref, label: `Insertion · chr3:${ref.position.toLocaleString('en-US')}` } } }) as never);
  });
  const flush = () => act(async () => { for (let i = 0; i < 4; i++) await Promise.resolve(); });

  beforeEach(() => {
    vi.mocked(fetchGraphQuant).mockReset();
    container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount()); container.remove();
    useBrowserStore.setState(s => ({ graphQuant: { ...s.graphQuant, open: null } }) as never);
  });

  it('Codex audit 63 G4 #4: the displayed cohort is in the request; hiding a read asks again (no stale answer)', async () => {
    const { graphCohort } = await import('./api');
    const { useReadActionsStore } = await import('../../../stores/readActionsStore');
    vi.mocked(fetchGraphQuant).mockImplementation(async ref => answer(ref, 'ins:A'));
    useBrowserStore.setState({ panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A', subTracks: [] }] } as never);
    await openRef(refA);
    await act(async () => { root.render(<GraphQuantCard />); });
    await flush();
    expect(fetchGraphQuant).toHaveBeenCalledTimes(1);
    act(() => useReadActionsStore.setState({ excludedReadIds: { A: new Set(['r2', 'r1']) } } as never));
    await flush();
    expect(fetchGraphQuant).toHaveBeenCalledTimes(2);
    expect(graphCohort('chr3').hidden_reads).toEqual({ A: ['r1', 'r2'] });
    act(() => useReadActionsStore.setState({ excludedReadIds: {} } as never));
    useBrowserStore.setState({ panels: [] } as never);
  });

  it('the graph cohort keeps a panel\'s Keep only on any chromosome, as the Variants paths (batch 4 final cycle)', async () => {
    const { graphCohort } = await import('./api');
    useBrowserStore.setState({ chrom: 'chr1', start: 0, end: 1000, filteredReadIds: { A: new Set(['r1']) },
      panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A', subTracks: [{ type: 'reads', visible: true }], collapsed: false,
        linkGroup: null, layoutRow: 0, viewportOverride: { chrom: 'chr1', start: 0, end: 1000 } }] } as never);
    expect(graphCohort('chr3').read_ids).toEqual({ A: ['r1'] });
    expect(graphCohort('chr1').read_ids).toEqual({ A: ['r1'] });
    useBrowserStore.setState({ panels: [], filteredReadIds: {} } as never);
  });

  it('A succeeds, then B fails: B\'s title with its failure, never A\'s numbers', async () => {
    vi.mocked(fetchGraphQuant).mockImplementation(async ref => {
      if (ref.position === refA.position) return answer(refA, 'ins:A');
      throw new GraphCarrierError(409, 'revision_conflict', 'The graph changed since this insertion was drawn: draw it again.');
    });
    await openRef(refA);
    await act(async () => { root.render(<GraphQuantCard />); });
    await flush();
    expect(card().getAttribute('data-state')).toBe('ready');
    expect(card().getAttribute('data-feature')).toBe('ins:A');
    expect(cells().length).toBeGreaterThan(0);
    expect(text('graph-quant-counts')).toContain('7 carriers');

    await openRef(refB);
    await flush();
    expect(fetchGraphQuant).toHaveBeenCalledTimes(2);
    expect(card().getAttribute('data-state')).toBe('error');
    expect(text('graph-quant-error')).toContain('The graph changed');
    expect(text('graph-quant-title')).toContain('2,200');
    expect(text('graph-quant-title')).not.toContain('1,100');
    expect(card().getAttribute('data-feature')).toBe('');
    expect(cells()).toEqual([]);
    expect(text('graph-quant-counts')).toBeNull();
    expect(document.querySelector('[data-testid="graph-quant-profile-block"]')).toBeNull();
  });

  it('while B is pending, A\'s numbers are not shown under B; a revision change alone asks again', async () => {
    let resolveB: (r: GraphQuantResponse) => void = () => {};
    vi.mocked(fetchGraphQuant).mockImplementation(ref => (ref.position === refA.position
      ? Promise.resolve(answer(ref, `ins:A:${ref.revisions.graph}`)) : new Promise(r => { resolveB = r; })));
    await openRef(refA);
    await act(async () => { root.render(<GraphQuantCard />); });
    await flush();
    expect(card().getAttribute('data-feature')).toBe('ins:A:g');

    await openRef({ ...refA, revisions: { ...REV, graph: 'g2' } });
    await flush();
    expect(fetchGraphQuant).toHaveBeenCalledTimes(2);
    expect(card().getAttribute('data-feature')).toBe('ins:A:g2');

    await openRef(refB);
    await flush();
    expect(card().getAttribute('data-state')).toBe('loading');
    expect(card().getAttribute('data-feature')).toBe('');
    expect(cells()).toEqual([]);
    expect(text('graph-quant-title')).toContain('2,200');
    await act(async () => { resolveB(answer(refB, 'ins:B')); });
    await flush();
    expect(card().getAttribute('data-state')).toBe('ready');
    expect(card().getAttribute('data-feature')).toBe('ins:B');
  });
});
