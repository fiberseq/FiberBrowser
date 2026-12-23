/**
 * The core hub tabs' bodies (registered by coreTabs.ts): thin hosts around the tabs the 3.1.1 hub had, reading the
 * shell's shared state (the sets in scope, the scans, the seeds) instead of props from the old panel body.
 */
import { AssocTab } from './AssocTab';
import { OverlayTab } from './OverlayTab';
import { CombosTab } from '../classSelect/CombosTab';
import { SetsTab } from './SetsTab';
import { PairMatrixCard } from './PairMatrix';
import { useBrowserStore } from '../../stores/browserStore';
import { useHubShell } from './hubShellContext';
import type { HubTabProps } from './tabRegistry';

export function AssocHubTab({ host, width }: HubTabProps) {
  const { sets, scans, condition, assocSeed } = useHubShell();
  const tab = <AssocTab sets={condition ? [...sets, condition] : sets} scans={scans} seed={assocSeed} />;
  // Full window: the selection's pair matrix beside the builder and results (mock 05); docked, as 3.1.1.
  if (host !== 'hub') return tab;
  const wide = (width ?? 0) >= 860;
  return <div className={wide ? 'grid grid-cols-[minmax(0,1fr)_minmax(300px,380px)] gap-4' : 'space-y-3'} data-testid="hub-assoc-layout" data-wide={wide ? 'true' : 'false'}>
    <div className="min-w-0 overflow-x-hidden [&_select]:max-w-full">{tab}</div>
    <aside className="min-w-0 rounded-lg border border-line p-2 dark:border-white/10" data-testid="hub-assoc-matrix"><PairMatrixCard compact /></aside>
  </div>;
}

export function OverlayHubTab(_props: HubTabProps) {
  const { sets, overlaySeed } = useHubShell();
  return <OverlayTab sets={sets} seed={overlaySeed} />;
}

export function CombosHubTab({ host }: HubTabProps) {
  const { setTab } = useHubShell();
  if (host !== 'hub') return <CombosTab onAssociate={() => setTab('assoc')} />;
  // Full window (mock 05): the table at full width, the Not covered choice, the pair matrix card below.
  return <div className="space-y-3" data-testid="hub-combos-full">
    <NotCoveredToggle />
    <CombosTab onAssociate={() => setTab('assoc')} pairs={false} />
    <div className="rounded-lg border border-line p-3 dark:border-white/10"><PairMatrixCard onFullRuns={() => setTab('assoc')} /></div>
  </div>;
}

/** Reads not callable for a selected class: their own group, or left out (classSelectParams.notCovered: Cluster into
 *  combinations and Quantify by selection). */
function NotCoveredToggle() {
  const value = useBrowserStore(s => s.classSelectParams?.notCovered ?? 'separate');
  const set = useBrowserStore(s => s.setClassSelectParams);
  const seg = (on: boolean) => `px-2 py-0.5 text-[11px] ${on ? 'bg-gray-900 text-white dark:bg-white dark:text-gray-900' : 'text-ink-secondary hover:bg-gray-50 dark:hover:bg-white/5'}`;
  return <div className="flex items-center gap-2 text-[11px]" data-testid="hub-combos-not-covered" title="Reads not callable for some selected class: never counted as absent. Cluster into combinations and Quantify by selection put them in their own group, or leave them out.">
    <span className="text-ink-secondary">Not covered</span>
    <span className="inline-flex overflow-hidden rounded-md border border-line dark:border-white/15">
      <button type="button" className={seg(value === 'separate')} aria-pressed={value === 'separate'} data-testid="hub-combos-not-covered-separate" onClick={() => set({ notCovered: 'separate' })}>own group</button>
      <button type="button" className={seg(value === 'exclude')} aria-pressed={value === 'exclude'} data-testid="hub-combos-not-covered-exclude" onClick={() => set({ notCovered: 'exclude' })}>leave out</button>
    </span>
  </div>;
}

export const CORE_TAB_BODIES = { sets: SetsTab, combos: CombosHubTab, assoc: AssocHubTab, overlay: OverlayHubTab };
