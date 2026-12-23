/**
 * An Associate seed from outside the hub (3.2.1 Variants › Compare's "Associate with a class"): the hub shell takes it
 * as its Associate seed (a set as A, M1) when it mounts or while it is open, then clears it. Inside the hub the shell's
 * own seed (Sets › Associate…) is used directly.
 */
import { create } from 'zustand';
import type { AssocSeed } from './AssocTab';

export const usePendingAssocSeed = create<{ seed: AssocSeed | null }>(() => ({ seed: null }));

export function setPendingAssocSeed(seed: AssocSeed | null): void {
  usePendingAssocSeed.setState({ seed });
}

export function takePendingAssocSeed(): AssocSeed | null {
  const seed = usePendingAssocSeed.getState().seed;
  if (seed) usePendingAssocSeed.setState({ seed: null });
  return seed;
}
