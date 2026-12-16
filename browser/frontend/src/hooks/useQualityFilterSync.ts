import { useEffect, useRef } from 'react';
import { create } from 'zustand';
import { fetchApiResponse } from '../api/sharedFetch';
import { useBrowserStore } from '../stores/browserStore';
import type { LayerQualityFilter } from '../types';
import { readPolicyKeyOf } from '../utils/readPolicyKey';

/** The quality filters the server confirmed it applies (``key``: the synced settings; ``revision``: counts the
 *  confirmations that changed the server's settings). Reads keyed on the settings (the graph panel) reload on the
 *  revision, not on the local edit: a load sent before the settings POST applied would answer with the old rows and
 *  never be asked again. (A revision, not the key: A → B → A changes the server twice with the same final key.) */
export const useConfirmedQualityFilters = create<{ key: string | null; revision: number; pending: number; failed: string | null }>(
  () => ({ key: null, revision: 0, pending: 0, failed: null }));

/** Settings writes go to the server one after another, in edit order (Codex r2 M7: A → B → A could land as A, A, B
 *  and leave the server on B with A confirmed); ``pending`` counts the ones not yet answered. */
let writeChain: Promise<unknown> = Promise.resolve();

/** Keep read construction in sync without invalidating it for identical settings. */
export function useQualityFilterSync(filters: LayerQualityFilter[], enabled: boolean): Promise<void> {
  const synced = useRef<string | null>(null);
  const initial = useRef<{ promise: Promise<void>; resolve: () => void } | null>(null);
  if (!initial.current) {
    let resolve!: () => void;
    const promise = new Promise<void>(done => { resolve = done; });
    initial.current = { promise, resolve };
  }
  const key = JSON.stringify(filters.filter(f => f.enabled && f.minValue > 0)
    .map(f => ({ layer: f.layer, quality_name: f.qualityName, min_value: f.minValue })));
  useEffect(() => {
    if (!enabled) { initial.current?.resolve(); return; }
    if (synced.current === key) return;
    synced.current = key;
    useConfirmedQualityFilters.setState(s => ({ pending: s.pending + 1 }));
    const write = () => fetchApiResponse('/api/quality_filters', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ filters: JSON.parse(key) }),
    });
    const sent = writeChain.then(write, write);
    writeChain = sent.catch(() => undefined);
    sent.then(response => {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.json();
    }).then(body => {
      // This also covers the first sync: child tracks may have started their
      // reads before the parent's effect invalidated the cache generation.
      if (synced.current !== key) return;
      const changed = body.changed !== false;
      useConfirmedQualityFilters.setState(s => ({ key, revision: s.revision + (changed ? 1 : 0), failed: null }));
      if (changed) useBrowserStore.getState().triggerRefresh();
    }).catch(error => {
      console.error('Failed to sync quality filters:', error);
      useConfirmedQualityFilters.setState({ failed: String(error?.message ?? error) });
    }).finally(() => {
      useConfirmedQualityFilters.setState(s => ({ pending: Math.max(0, s.pending - 1) }));
      initial.current?.resolve();
    });
  }, [enabled, key]);
  return initial.current.promise;
}

/** The read policy a read request is sent under (Codex r4 H5): the view's filters and the server's quality-settings
 *  revision at sending. ``resolveFetchPolicy`` gives its key once the server is known to have answered it under the
 *  view's quality rules: the confirmed rules are the shown ones and the server's settings have not changed since the
 *  request was sent. Otherwise unknown (undefined): a pending or failed write, or a change after sending. */
export interface FetchPolicy { key: string; shown: string; revision: number }

export function shownQualityKey(s: ReturnType<typeof useBrowserStore.getState>): string {
  return JSON.stringify((s.activeColormap?.qualityFilters ?? []).filter(f => f.enabled && f.minValue > 0)
    .map(f => ({ layer: f.layer, quality_name: f.qualityName, min_value: f.minValue })));
}

export function fetchReadPolicy(): FetchPolicy {
  const s = useBrowserStore.getState();
  return { key: readPolicyKeyOf(s), shown: shownQualityKey(s), revision: useConfirmedQualityFilters.getState().revision };
}

export function resolveFetchPolicy(p: FetchPolicy | undefined): string | undefined {
  if (!p) return undefined;
  const c = useConfirmedQualityFilters.getState();
  if (c.pending > 0 || c.failed !== null || c.revision !== p.revision) return undefined;
  // Nothing confirmed yet: known only for a view without rules (nothing to confirm).
  if (c.key === null) return p.shown === '[]' ? p.key : undefined;
  return c.key === p.shown ? p.key : undefined;
}
