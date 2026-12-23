/**
 * The class selection's parameters (store extension `classSelectParams`): saved with the session and undo steps,
 * adjustable in the selection bar's Options. The selection itself is `selectedFeatures` (core).
 */
import { registerStoreExtension } from '../../stores/storeExtensions';
import { CLASS_SELECT_DEFAULTS, normalizeParams, type ClassSelectParams } from './model';

declare module '../../stores/browserStore' {
  interface BrowserState {
    classSelectParams: ClassSelectParams;
    setClassSelectParams: (patch: Partial<ClassSelectParams>) => void;
  }
}

let registered = false;
export function registerClassSelectState(): void {
  if (registered) return;
  registered = true;
  registerStoreExtension({
    id: 'classSelect',
    keys: ['classSelectParams'],
    create: set => ({
      classSelectParams: CLASS_SELECT_DEFAULTS,
      setClassSelectParams: (patch: Partial<ClassSelectParams>) =>
        set(s => ({ classSelectParams: normalizeParams({ ...s.classSelectParams, ...patch }) })),
    }),
    serialize: s => ({ classSelectParams: s.classSelectParams }),
    restoreSnapshot: saved => ('classSelectParams' in saved ? { classSelectParams: normalizeParams(saved.classSelectParams) } : {}),
    importSession: frontend => ({ classSelectParams: normalizeParams(frontend?.classSelectParams) }),
    refreshFree: true,
  });
}
