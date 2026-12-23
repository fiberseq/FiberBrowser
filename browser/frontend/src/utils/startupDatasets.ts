import { useBrowserStore } from '../stores/browserStore';
import type { Dataset } from '../types';
import { linkChoseViewport } from './sessionLinks';

/**
 * The startup dataset list (fetched at mount) replaces the store's datasets once it arrives only if nothing replaced
 * them meanwhile. A dataset generation counts every replacement: a change of the ordered dataset IDs (an add, a close,
 * a session with datasets, crash recovery) and, explicitly, a session import or recovery even when the IDs stay the
 * same (an empty session imported over the still-empty page). A metadata refresh that only re-maps the list (the hub
 * refreshing layers) keeps the generation. Module state, not store state: undo and recovery must not rewind it.
 */
let generation = 0;
let startupHydrations = 0;
let viewportGeneration = 0;
let urlViewportChosen = false;

export function datasetGeneration(): number {
  return generation;
}

/** While initial startup hydration (datasets + initial_position status) is in flight, heartbeat dataset adoption waits. */
export function beginStartupHydration(): void {
  startupHydrations += 1;
}

export function endStartupHydration(): void {
  startupHydrations = Math.max(0, startupHydrations - 1);
}

export function startupHydrationsInFlight(): number {
  return startupHydrations;
}

/** Record that explicit URL query coordinates (?chr=&start=&end= or meta-locus URL) chose the initial viewport. */
export function markUrlChoseViewport(): void {
  urlViewportChosen = true;
}

export function urlChoseViewport(): boolean {
  return urlViewportChosen;
}

/** Reset URL-chosen viewport state in unit tests. */
export function resetStartupAutoJumpForTests(): void {
  urlViewportChosen = false;
  startupHydrations = 0;
}

/** A session import or recovery replaced the datasets (called where it writes them). */
export function bumpDatasetGeneration(): void {
  generation += 1;
}

function sameIds(a: readonly Dataset[], b: readonly Dataset[]): boolean {
  return a.length === b.length && a.every((d, i) => d.id === b[i].id);
}

// Subscribed on first use, not at import: this module is imported by modules the store itself may reach.
let watching = false;
function watchStoreTransitions(): void {
  if (watching) return;
  watching = true;
  useBrowserStore.subscribe((state, previous) => {
    if (state.datasets !== previous.datasets && !sameIds(state.datasets ?? [], previous.datasets ?? [])) {
      generation += 1;
    }
    if (state.chrom !== previous.chrom || state.start !== previous.start || state.end !== previous.end) {
      viewportGeneration += 1;
    }
  });
}

/** Monotonic counter incremented on every main viewport change (captures navigation before async work). */
export function viewportMoveGeneration(): number {
  watchStoreTransitions();
  return viewportGeneration;
}

/** Whether a startup/adoption auto-jump captured at `capturedViewportGen` is still permitted. */
export function autoJumpAllowed(capturedViewportGen: number): boolean {
  watchStoreTransitions();
  return !urlViewportChosen && !linkChoseViewport() && viewportGeneration === capturedViewportGen;
}

/** Taken when the startup requests go out; `stillApplies()` once the startup list arrives. */
export function startupDatasetsGuard(): { stillApplies(): boolean } {
  watchStoreTransitions();
  const atStartup = generation;
  return { stillApplies: () => generation === atStartup };
}
