/**
 * The State rules tab's store extension (`stateRules`): saved with the session and undo steps.
 */
import { registerStoreExtension } from '../../stores/storeExtensions';
import { DEFAULT_CONFIG, invalidateStateRuns, normalizeConfig, replacedPatch, requestOpen, type StateRulesConfig } from './config';

const TRANSIENT = ['runRequest', 'replacedRequests', 'requestOutcomes'] as const;
function settingsOf(c: StateRulesConfig | undefined): string {
  if (!c) return '';
  const rest: Record<string, unknown> = { ...c };
  for (const k of TRANSIENT) delete rest[k];
  return JSON.stringify(rest);
}
const RESTORED = 'Replaced: an imported session (or a restored step changing the State rules settings) arrived before this run finished; run again';

/** The restored config: when it changes the settings, every run in flight is stale and a queued or running notebook
 *  request reads back as replaced (audit 63 e4: never an old run's table published into the restored session); the
 *  transient notebook bookkeeping is the page's, kept across the restore. */
function restored(cur: StateRulesConfig | undefined, next: StateRulesConfig, always = false): StateRulesConfig {
  if (!cur) { invalidateStateRuns(); return next; }
  // An imported session is another session (its datasets, view, anchors) even with the same rules: always (audit 63
  // e5); an undo or redo step only when it changes the State rules settings.
  const changed = always || settingsOf(cur) !== settingsOf(next);
  let book: StateRulesConfig = { ...cur };
  if (changed) {
    const queued = invalidateStateRuns();
    for (const id of new Set([queued ?? '', requestOpen(cur.runRequest) ? cur.runRequest!.id : ''])) {
      if (id) book = { ...book, ...replacedPatch(book, id, RESTORED) };
    }
  }
  return { ...next, runRequest: book.runRequest ?? null,
    ...(book.replacedRequests ? { replacedRequests: book.replacedRequests } : {}),
    ...(book.requestOutcomes ? { requestOutcomes: book.requestOutcomes } : {}) };
}
let getState: (() => { stateRules?: StateRulesConfig }) | null = null;

declare module '../../stores/browserStore' {
  interface BrowserState {
    stateRules: StateRulesConfig;
    setStateRules: (patch: Partial<StateRulesConfig> | ((cur: StateRulesConfig) => Partial<StateRulesConfig>)) => void;
  }
}

let registered = false;
export function registerStateRulesState(): void {
  if (registered) return;
  registered = true;
  registerStoreExtension({
    id: 'stateRules',
    keys: ['stateRules'],
    create: (set, get) => (getState = get, {
      stateRules: DEFAULT_CONFIG,
      setStateRules: (patch: Partial<StateRulesConfig> | ((cur: StateRulesConfig) => Partial<StateRulesConfig>)) =>
        set(s => ({ stateRules: normalizeConfig({ ...s.stateRules, ...(typeof patch === 'function' ? patch(s.stateRules) : patch) }) })),
    }),
    // A notebook's run request is this page's transient handshake, never part of a saved session or undo step.
    serialize: s => {
      if (!s.stateRules) return { stateRules: s.stateRules };   // a partial store (tests, early boot): as before
      const { runRequest: _transient, replacedRequests: _replaced, requestOutcomes: _outcomes, ...rest } = s.stateRules;
      return { stateRules: rest as StateRulesConfig };
    },
    // A restored or imported session replaces the settings a queued notebook run was asked with: that run is dropped
    // (never run against the restored settings; audit 63 e3).
    restoreSnapshot: saved => {
      if (!('stateRules' in saved)) return {};
      return { stateRules: restored(getState?.().stateRules, normalizeConfig(saved.stateRules)) };
    },
    importSession: (frontend, state) => ({ stateRules: restored(state.stateRules, normalizeConfig(frontend?.stateRules), true) }),
    refreshFree: true,
  });
}
