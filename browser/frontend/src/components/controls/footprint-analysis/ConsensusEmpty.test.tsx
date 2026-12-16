import '../../../features/testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it } from 'vitest';
import { ConsensusProgress } from './ConsensusProgress';
import { PrereqProgress } from '../../../features/plots/prereqActions';
import { useLiveJobs } from '../../../stores/liveJobsStore';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const EMPTY = { job_id: 'j', status: 'empty', stage: 'complete', created_at: 1, finished_at: 2,
  message: 'No reads pass the current filters in this region (3 with fewer footprint calls than Min footprints).',
  request: { dataset_ids: ['d'], chrom: 'c', start: 0, end: 10, chemistry_overrides: {} }, filters: {} } as any;

let host: HTMLDivElement, root: Root;
beforeEach(() => { host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host); });
afterEach(() => { act(() => root.unmount()); host.remove(); useLiveJobs.setState({ consensus: null } as any); });

it('a Find classes run the filters leave empty shows neutral words, not an error (owner decision 2)', () => {
  act(() => root.render(<ConsensusProgress job={EMPTY} />));
  expect(host.textContent).toContain('No reads pass the current filters');
  expect(host.textContent).not.toMatch(/failed/i);
});

it('the Plots prerequisite shows the empty result too (Codex r1 M4: it was mounted only for live jobs)', () => {
  useLiveJobs.setState({ consensus: EMPTY } as any);
  act(() => root.render(<PrereqProgress kind="classes" />));
  expect(host.querySelector('[data-testid="plots-prereq-progress-classes"]')).not.toBeNull();
  expect(host.textContent).toContain('No reads pass the current filters');
});

it('the Plots prerequisite button treats an empty run as finished (Codex r2 M8)', async () => {
  const { PrereqButton, PREREQ_ACTIONS } = await import('../../../features/plots/prereqActions');
  const run = PREREQ_ACTIONS.classes.run;
  PREREQ_ACTIONS.classes.run = async () => true;
  try {
    act(() => root.render(<PrereqButton kind="classes" />));
    await act(async () => { (host.querySelector('[data-testid="plots-prereq-run-classes"]') as HTMLButtonElement).click(); });
    expect(host.querySelector('[data-testid="plots-prereq-classes"]')?.getAttribute('data-state')).toBe('running');
    // The run this click submitted (startConsensus records its id: Codex r4 M4), then its empty result.
    await act(async () => { useLiveJobs.setState({ submitted: (EMPTY as any).job_id, consensus: { ...EMPTY, created_at: Date.now() / 1000 } } as any); });
    const button = host.querySelector('[data-testid="plots-prereq-run-classes"]') as HTMLButtonElement;
    expect(host.querySelector('[data-testid="plots-prereq-classes"]')?.getAttribute('data-state')).toBe('empty');
    expect(button.disabled).toBe(false);
    expect(host.textContent).toContain('No reads pass the current filters');
  } finally {
    PREREQ_ACTIONS.classes.run = run;
  }
});
