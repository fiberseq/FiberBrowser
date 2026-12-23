/**
 * Single-flight, generation-keyed hydration queue shared across checkpoint restores,
 * session imports, heartbeat generation advances, and pending hydrate bridge ops.
 *
 * Guarantees:
 * - At most one hydration pass (and one Undo baseline reset) per workspace generation.
 * - Concurrent callers requesting generation N+1 while N is running share ONE promise
 *   registered synchronously BEFORE awaiting the previous tail.
 * - Strict exact target generation matching: never returns a newer generation's
 *   verification result as an older generation's outcome.
 * - Preserves ordinary `session_import` semantics (imported history & region catalogs)
 *   instead of coalescing an ordinary import onto a concurrent `checkpoint` hydration.
 * - Centralizes `restore_ack` deduplication by op_id and workspace generation.
 */
import { getObservedWorkspaceGeneration, observeWorkspaceGeneration } from './workspaceGeneration';

export type CoordinatedHydrationMode = 'checkpoint' | 'session_import';

export interface CoordinatedHydrationOutcome<
  TVerification = Record<string, unknown>,
  TPayload extends Record<string, unknown> = Record<string, unknown>,
> {
  result: Record<string, unknown>;
  verification: TVerification;
  generation: number | null;
  payload?: TPayload;
  skippedStale?: boolean;
  reusedCached?: boolean;
  joinedInFlight?: boolean;
  supersededByGeneration?: number | null;
  mode?: CoordinatedHydrationMode;
}

interface InFlightEntry {
  mode: CoordinatedHydrationMode;
  promise: Promise<CoordinatedHydrationOutcome<any, any>>;
}

const inFlightByKey = new Map<string, InFlightEntry>();
let chainTail: Promise<void> = Promise.resolve();
let lastHydratedOutcome: (CoordinatedHydrationOutcome<any, any> & { mode: CoordinatedHydrationMode }) | null = null;

const acknowledgedOps = new Set<string>();
const acknowledgedGens = new Set<number>();
const inFlightAckOps = new Set<string>();
const inFlightAckGens = new Set<number>();

function flightKey(gen: number, mode: CoordinatedHydrationMode): string {
  return `${gen}:${mode}`;
}

function staleOutcome<TVerification, TPayload extends Record<string, unknown>>(
  generation: number | null,
  defaultVerification: TVerification,
  payload?: TPayload,
  supersededByGeneration?: number | null,
): CoordinatedHydrationOutcome<TVerification, TPayload> {
  return {
    result: {},
    verification: defaultVerification,
    generation,
    ...(payload !== undefined ? { payload } : {}),
    ...(supersededByGeneration !== undefined ? { supersededByGeneration } : {}),
    skippedStale: true,
  };
}

/**
 * Run a generation-coordinated hydration pass.
 *
 * When `targetGeneration` is a finite number:
 *  - If already hydrated at `=== targetGeneration` with a compatible mode
 *    (same mode, or `checkpoint` arriving after authoritative `session_import`),
 *    returns the cached outcome.
 *  - If already hydrated at `> targetGeneration`, returns `{ skippedStale: true }`
 *    (never masquerades a newer generation's verification as `targetGeneration`'s).
 *  - If a hydration for `(targetGeneration, mode)` is already queued or running, returns
 *    that exact shared promise immediately.
 *  - If `loadPayload()` returns a different `workspace_generation !== targetGeneration`,
 *    treats the mismatched request as stale (`skippedStale: true`) and never returns the
 *    other generation's verification to this caller.
 */
export function runCoordinatedWork<
  TVerification,
  TPayload extends { workspace_generation?: number } & Record<string, unknown>,
>(
  targetGeneration: number | null,
  loadPayload: () => Promise<TPayload>,
  applyPayload: (payload: TPayload) => Promise<{ result: Record<string, unknown>; verification: TVerification }>,
  defaultStaleVerification: TVerification,
  options: { mode?: CoordinatedHydrationMode } = {},
): Promise<CoordinatedHydrationOutcome<TVerification, TPayload>> {
  const mode: CoordinatedHydrationMode = options.mode ?? 'checkpoint';
  const hasNumTarget = typeof targetGeneration === 'number' && Number.isFinite(targetGeneration);
  const normTarget = hasNumTarget ? Math.floor(targetGeneration) : null;

  const canReuseOutcome = (
    cached: (CoordinatedHydrationOutcome<any, any> & { mode: CoordinatedHydrationMode }) | null,
    gen: number,
  ): boolean => {
    if (!cached || cached.generation !== gen) return false;
    // Same mode always coalesces; an ordinary session_import owns its generation so a trailing
    // heartbeat checkpoint hydration never clobbers its imported Undo history or catalogs.
    // Conversely, an ordinary session_import NEVER coalesces onto a checkpoint hydration.
    return cached.mode === mode || (mode === 'checkpoint' && cached.mode === 'session_import');
  };

  if (normTarget !== null) {
    // Always check live observed generation BEFORE returning a cached outcome (H6):
    // observing generation 3 makes any cached generation 2 outcome stale.
    const preObs = getObservedWorkspaceGeneration();
    if (typeof preObs === 'number' && normTarget < preObs) {
      return Promise.resolve(
        staleOutcome<TVerification, TPayload>(normTarget, defaultStaleVerification, undefined, preObs),
      );
    }
    if (lastHydratedOutcome && typeof lastHydratedOutcome.generation === 'number') {
      if (canReuseOutcome(lastHydratedOutcome, normTarget)) {
        return Promise.resolve({
          ...(lastHydratedOutcome as CoordinatedHydrationOutcome<TVerification, TPayload>),
          reusedCached: true,
        });
      }
      if (lastHydratedOutcome.generation > normTarget) {
        return Promise.resolve(
          staleOutcome<TVerification, TPayload>(normTarget, defaultStaleVerification, undefined, lastHydratedOutcome.generation),
        );
      }
    }
    const existingSame = inFlightByKey.get(flightKey(normTarget, mode));
    if (existingSame) {
      return existingSame.promise.then(out => ({
        ...(out as CoordinatedHydrationOutcome<TVerification, TPayload>),
        joinedInFlight: true,
      }));
    }
    // If a session_import is already in flight for this exact generation, a trailing checkpoint
    // hydration joins it rather than running a duplicate checkpoint-mode pass over it.
    if (mode === 'checkpoint') {
      const existingImport = inFlightByKey.get(flightKey(normTarget, 'session_import'));
      if (existingImport) {
        return existingImport.promise.then(out => ({
          ...(out as CoordinatedHydrationOutcome<TVerification, TPayload>),
          joinedInFlight: true,
        }));
      }
    }
  }

  const prevTail = chainTail;
  let releaseKey = normTarget !== null ? flightKey(normTarget, mode) : null;
  let runPromise!: Promise<CoordinatedHydrationOutcome<TVerification, TPayload>>;

  runPromise = (async (): Promise<CoordinatedHydrationOutcome<TVerification, TPayload>> => {
    try {
      await prevTail;
    } catch {
      /* proceed regardless of earlier failure */
    }

    if (normTarget !== null) {
      const queuedObs = getObservedWorkspaceGeneration();
      if (typeof queuedObs === 'number' && normTarget < queuedObs) {
        return staleOutcome<TVerification, TPayload>(normTarget, defaultStaleVerification, undefined, queuedObs);
      }
      if (lastHydratedOutcome && typeof lastHydratedOutcome.generation === 'number') {
        if (canReuseOutcome(lastHydratedOutcome, normTarget)) {
          return {
            ...(lastHydratedOutcome as CoordinatedHydrationOutcome<TVerification, TPayload>),
            reusedCached: true,
          };
        }
        if (lastHydratedOutcome.generation > normTarget) {
          return staleOutcome<TVerification, TPayload>(normTarget, defaultStaleVerification, undefined, lastHydratedOutcome.generation);
        }
      }
    }

    const payload = await loadPayload();
    const payloadGen =
      typeof payload.workspace_generation === 'number' && Number.isFinite(payload.workspace_generation)
        ? Math.floor(payload.workspace_generation)
        : null;

    // Exact target generation matching: if caller targeted generation N and the server returned
    // a different generation M !== N, NEVER apply or return M's verification as N's outcome!
    if (normTarget !== null && payloadGen !== null && payloadGen !== normTarget) {
      if (payloadGen > normTarget) {
        observeWorkspaceGeneration(payloadGen);
      }
      return staleOutcome(normTarget, defaultStaleVerification, payload, payloadGen);
    }

    const resolvedGen = payloadGen ?? normTarget;

    if (resolvedGen !== null && releaseKey === null) {
      const k = flightKey(resolvedGen, mode);
      if (!inFlightByKey.has(k)) {
        inFlightByKey.set(k, { mode, promise: runPromise });
        releaseKey = k;
      }
    }

    // Re-validate freshness immediately before mutating store state.
    const latestObserved = getObservedWorkspaceGeneration();
    if (resolvedGen !== null && typeof latestObserved === 'number' && resolvedGen < latestObserved) {
      return staleOutcome(resolvedGen, defaultStaleVerification, payload, latestObserved);
    }
    if (resolvedGen !== null && lastHydratedOutcome && typeof lastHydratedOutcome.generation === 'number') {
      if (canReuseOutcome(lastHydratedOutcome, resolvedGen)) {
        return {
          ...(lastHydratedOutcome as CoordinatedHydrationOutcome<TVerification, TPayload>),
          reusedCached: true,
        };
      }
      if (lastHydratedOutcome.generation > resolvedGen) {
        return staleOutcome(resolvedGen, defaultStaleVerification, payload, lastHydratedOutcome.generation);
      }
    }

    const { result, verification } = await applyPayload(payload);

    // Recheck observed generation AFTER async application & verification (H6):
    // if a newer workspace generation was observed while applyPayload was in flight,
    // treat this outcome as stale so callers never treat it as current or post restore_ack!
    const latestAfterApply = getObservedWorkspaceGeneration();
    if (
      resolvedGen !== null
      && typeof latestAfterApply === 'number'
      && resolvedGen < latestAfterApply
    ) {
      return staleOutcome(resolvedGen, defaultStaleVerification, payload, latestAfterApply);
    }

    const outcome: CoordinatedHydrationOutcome<TVerification, TPayload> & { mode: CoordinatedHydrationMode } = {
      result,
      verification,
      generation: resolvedGen,
      payload,
      mode,
    };
    if (resolvedGen !== null) {
      if (
        !lastHydratedOutcome
        || (lastHydratedOutcome.generation ?? 0) < resolvedGen
        || (lastHydratedOutcome.generation === resolvedGen && mode === 'session_import')
      ) {
        lastHydratedOutcome = outcome;
      }
    }
    return outcome;
  })();

  // Synchronously register BEFORE returning so concurrent callers for the same (target, mode)
  // arriving while `prevTail` is pending share this exact promise.
  if (releaseKey !== null) {
    inFlightByKey.set(releaseKey, { mode, promise: runPromise });
  }
  const cleanup = () => {
    if (releaseKey !== null && inFlightByKey.get(releaseKey)?.promise === runPromise) {
      inFlightByKey.delete(releaseKey);
    }
  };
  chainTail = runPromise.then(cleanup, cleanup);
  return runPromise;
}

export type AckDeliveryResult = void | boolean | { accepted: boolean; stale?: boolean };

/**
 * Deduplicate browser restore acknowledgments across direct restores, branches,
 * recovery restores, and the checkpoint bridge hook.
 *
 * Records completion ONLY after confirmed server acceptance (or terminal supersession),
 * so rejected/unmatched HTTP 409 ACKs are never falsely cached as delivered (R5-10).
 */
export async function acknowledgeHydrationOnce(
  sendAck: () => Promise<AckDeliveryResult>,
  options: { opId?: string | null; workspaceGeneration?: number | null },
): Promise<boolean> {
  const opId = options.opId ? String(options.opId) : null;
  const gen = typeof options.workspaceGeneration === 'number' && Number.isFinite(options.workspaceGeneration)
    ? Math.floor(options.workspaceGeneration)
    : null;

  if (opId && (acknowledgedOps.has(opId) || inFlightAckOps.has(opId))) return false;
  if (!opId && gen !== null && (acknowledgedGens.has(gen) || inFlightAckGens.has(gen))) return false;
  // Never acknowledge a workspace generation already superseded by a newer observed generation (H6).
  const latestObs = getObservedWorkspaceGeneration();
  if (gen !== null && typeof latestObs === 'number' && gen < latestObs) {
    return false;
  }

  if (opId) inFlightAckOps.add(opId);
  if (!opId && gen !== null) inFlightAckGens.add(gen);

  try {
    const res = await sendAck();
    const accepted =
      res === undefined
      || res === true
      || (typeof res === 'object' && res !== null && res.accepted === true);
    const terminalStale = typeof res === 'object' && res !== null && res.stale === true;

    if (accepted) {
      if (opId) {
        acknowledgedOps.add(opId);
        if (acknowledgedOps.size > 128) {
          const first = acknowledgedOps.values().next().value;
          if (first) acknowledgedOps.delete(first);
        }
      }
      if (gen !== null) {
        acknowledgedGens.add(gen);
        if (acknowledgedGens.size > 128) {
          const first = acknowledgedGens.values().next().value;
          if (first !== undefined) acknowledgedGens.delete(first);
        }
      }
      return true;
    }

    if (terminalStale && opId) {
      // Operation was terminally superseded on the server; do not retry this obsolete opId.
      acknowledgedOps.add(opId);
      if (acknowledgedOps.size > 128) {
        const first = acknowledgedOps.values().next().value;
        if (first) acknowledgedOps.delete(first);
      }
    }
    return false;
  } catch {
    return false;
  } finally {
    if (opId) inFlightAckOps.delete(opId);
    if (!opId && gen !== null) inFlightAckGens.delete(gen);
  }
}

export function resetHydrationCoordinatorForTests(): void {
  inFlightByKey.clear();
  chainTail = Promise.resolve();
  lastHydratedOutcome = null;
  acknowledgedOps.clear();
  acknowledgedGens.clear();
  inFlightAckOps.clear();
  inFlightAckGens.clear();
}
