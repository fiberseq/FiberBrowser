/** Merge audit 63 Codex 321 r1 #6: Inspect's SV linkage result belongs to the population it was read under: a Max gap
 *  change clears a completed result, and an answer asked under another population is never shown. */
import '../../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../../stores/browserStore';
import { svLinkage } from '../api';
import { normalizeVariantsState } from '../variantsState';
import { InspectEvidenceView } from './InspectEvidenceView';

vi.mock('../api', async importOriginal => ({ ...(await importOriginal<typeof import('../api')>()), svLinkage: vi.fn() }));

const result = { counts: { carriers: 3, reference: 4, not_informative: 0 }, linked: 0, tested: 2, snps: [] };
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let root: Root; let container: HTMLDivElement;
beforeEach(() => {
  container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container);
  useBrowserStore.setState({ datasets: [{ id: 'd', label: 'D', data_type: 'bam' }], hideTerminalGaps: true, terminalGapThreshold: 500,
    panels: [{ id: 'p', contentType: 'dataset', datasetId: 'd', subTracks: [{ type: 'reads', visible: true }], collapsed: false, linkGroup: 'default', layoutRow: 0 }] } as never);
});
afterEach(() => { act(() => root.unmount()); container.remove(); vi.mocked(svLinkage).mockReset();
  useBrowserStore.setState({ hideTerminalGaps: true, terminalGapThreshold: 500, svConflictOptions: undefined } as never); });

const focus = { kind: 'sv', id: 'D:1000:300', datasetId: 'd', chrom: 'chr1', start: 1000, end: 1300 } as never;
const shown = () => container.querySelector('[data-testid="variants-sv-linkage-result"]');
const click = () => act(() => (container.querySelector('[data-testid="variants-sv-linkage"]') as HTMLButtonElement).click());

describe('Inspect SV linkage identity', () => {
  it('cleared by a Max gap change; a pending answer from before it is dropped', async () => {
    vi.mocked(svLinkage).mockResolvedValue(result as never);
    act(() => root.render(<InspectEvidenceView focus={focus} state={normalizeVariantsState({})} duplicates={false} />));
    click();
    await act(async () => { await Promise.resolve(); });
    expect(shown()).not.toBeNull();
    act(() => useBrowserStore.setState({ terminalGapThreshold: 200 } as never));
    expect(shown()).toBeNull();
    let resolve!: (v: unknown) => void;
    vi.mocked(svLinkage).mockReturnValue(new Promise(r => { resolve = r; }) as never);
    click();
    act(() => useBrowserStore.setState({ terminalGapThreshold: 300 } as never));
    await act(async () => { resolve(result); await Promise.resolve(); });
    expect(shown()).toBeNull();
    // the SV conflict options are part of it too (r2 #12)
    vi.mocked(svLinkage).mockResolvedValue(result as never);
    click();
    await act(async () => { await Promise.resolve(); });
    expect(shown()).not.toBeNull();
    act(() => useBrowserStore.setState({ svConflictOptions: { minSupport: 3 } } as never));
    expect(shown()).toBeNull();
  });
});
