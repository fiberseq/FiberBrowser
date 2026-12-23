import { useEffect, useRef } from 'react';
import { create } from 'zustand';
import { useBrowserStore } from '../stores/browserStore';
import type { LayerQualityFilter } from '../types';
import { readPolicyKeyOf } from '../utils/readPolicyKey';
import { normalizeQualityFilterLayers } from '../utils/layerAliases';
import { adoptIntoStore, explicitWrites, joinReadSetting, onServerReadSettings, readSettingsRestoreEpoch, settingsWrite, useExplicitWrites } from './readSettingsJoin';
import { getWorkspaceGeneration } from '../features/checkpoints/workspaceGeneration';

/** The quality filters the server confirmed it applies (``key``: the synced settings; ``revision``: counts the
 *  confirmations that changed the server's settings). Reads keyed on the settings (the graph panel) reload on the
 *  revision, not on the local edit: a load sent before the settings POST applied would answer with the old rows and
 *  never be asked again. (A revision, not the key: A → B → A changes the server twice with the same final key.) */
export const useConfirmedQualityFilters = create<{ key: string | null; revision: number; pending: number; failed: string | null }>(
  () => ({ key: null, revision: 0, pending: 0, failed: null }));

/** Settings writes go to the server one after another, in edit order (Codex r2 M7: A → B → A could land as A, A, B
 *  and leave the server on B with A confirmed); ``pending`` counts the ones not yet answered. */
let writeChain: Promise<unknown> = Promise.resolve();

const JOIN_FAILED = '\u0000join-failed';

/** The server-side key of quality filters: the enabled ones with a cutoff. */
function qualityKey(filters: LayerQualityFilter[]): string {
  return JSON.stringify(filters.filter(f => f.enabled && f.minValue > 0)
    .map(f => ({ layer: f.layer, quality_name: f.qualityName, min_value: f.minValue })));
}

/** Keep read construction in sync without invalidating it for identical settings.
 *
 *  Joining a workspace (3.1.5, hooks/readSettingsJoin.ts): the quality filters are one per workspace on the server,
 *  shared by every open window. A page's first sync joins: the server keeps the filters a client already set (the
 *  page adopts them, unless an explicit change was made meanwhile: then that is sent) or applies the page's, in one
 *  step. A join that fails is reported (``failed``), never replaced by sending the page's defaults. Later changes
 *  (edits, session or link restores) are sent as before. */
export function useQualityFilterSync(filters: LayerQualityFilter[], enabled: boolean, retryToken = 0): Promise<void> {
  const synced = useRef<string | null>(null);
  const opened = useRef(filters);  // the filters this page opened with
  const latest = useRef(filters);
  latest.current = filters;
  const joining = useRef(false);
  const lastRetryToken = useRef(retryToken);
  const initial = useRef<{ promise: Promise<void>; resolve: () => void } | null>(null);
  if (!initial.current || (retryToken !== lastRetryToken.current && synced.current === JOIN_FAILED && !joining.current)) {
    lastRetryToken.current = retryToken;
    if (synced.current === JOIN_FAILED && !joining.current) {
      synced.current = null;
    }
    let resolve!: () => void;
    const promise = new Promise<void>(done => { resolve = done; });
    initial.current = { promise, resolve };
  } else {
    lastRetryToken.current = retryToken;
  }
  const key = qualityKey(filters);
  const writeCount = useExplicitWrites(w => w.quality_filters);
  const sentWrites = useRef(0);  // the explicit writes already sent (or adopted over)

  const send = (sendKey: string) => {
    synced.current = sendKey;
    const originEpoch = readSettingsRestoreEpoch();
    const originGen = getWorkspaceGeneration();
    useConfirmedQualityFilters.setState(s => ({ pending: s.pending + 1 }));
    const write = () => settingsWrite('/api/quality_filters', { filters: JSON.parse(sendKey) }, {
      restoreEpoch: originEpoch,
      workspaceGeneration: originGen,
    });
    const sent = writeChain.then(write, write);
    writeChain = sent.catch(() => undefined);
    sent.then(response => {
      if (response.status === 409 || readSettingsRestoreEpoch() !== originEpoch) return null;
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.json();
    }).then(body => {
      if (!body || readSettingsRestoreEpoch() !== originEpoch) return;
      // This also covers the first sync: child tracks may have started their
      // reads before the parent's effect invalidated the cache generation.
      if (synced.current !== sendKey) return;
      const changed = body.changed !== false;
      useConfirmedQualityFilters.setState(s => ({ key: sendKey, revision: s.revision + (changed ? 1 : 0), failed: null }));
      if (changed) useBrowserStore.getState().triggerRefresh();
    }).catch(error => {
      if (readSettingsRestoreEpoch() !== originEpoch) return;
      console.error('Failed to sync quality filters:', error);
      useConfirmedQualityFilters.setState({ failed: String(error?.message ?? error) });
    }).finally(() => {
      useConfirmedQualityFilters.setState(s => ({ pending: Math.max(0, s.pending - 1) }));
      initial.current?.resolve();
    });
  };

  // Another window changed the workspace (checkServerReadSettings, on focus and on a poll): take its filters. The
  // confirmed revision moves on whenever the workspace changed (``invalidate``), even back to this page's filters.
  useEffect(() => onServerReadSettings((server, invalidate) => {
    const filters = server.quality_filters?.filters;
    if (!Array.isArray(filters) || (!server._restored && (joining.current || synced.current === null))) return false;
    const adopted: LayerQualityFilter[] = normalizeQualityFilterLayers(filters.map(f => ({
      layer: String(f.layer ?? '*'), qualityName: String(f.quality_name ?? 'nq'),
      minValue: Number(f.min_value) || 0, enabled: true,
    })));
    const adoptedKey = qualityKey(adopted);
    const changed = adoptedKey !== synced.current || useConfirmedQualityFilters.getState().failed !== null;
    if (!changed && !invalidate) return false;
    synced.current = adoptedKey;
    sentWrites.current = explicitWrites('quality_filters');
    useConfirmedQualityFilters.setState(s => ({ key: adoptedKey, revision: s.revision + 1, failed: null }));
    if (adoptedKey !== qualityKey(latest.current)) {
      adoptIntoStore(st => ({ activeColormap: { ...st.activeColormap, qualityFilters: adopted } }));
    }
    return changed;
  }), []);

  useEffect(() => {
    if (!enabled) { initial.current?.resolve(); return; }
    if (joining.current) return;  // the join is out: its answer adopts or sends
    // Sent already, unless an explicit write (a restore of the same filters, after another window changed the
    // workspace) came since: that one is sent too.
    if (synced.current === key && sentWrites.current === writeCount) return;
    if (synced.current !== null) { sentWrites.current = writeCount; send(key); return; }
    joining.current = true;
    const sentKey = key;
    useConfirmedQualityFilters.setState(s => ({ pending: s.pending + 1 }));
    void joinReadSetting<{ filters?: Array<{ layer?: unknown; quality_name?: unknown; min_value?: unknown }> }>(
      'quality_filters', { filters: JSON.parse(sentKey) },
    ).then(answer => {
      joining.current = false;
      useConfirmedQualityFilters.setState(s => ({ pending: Math.max(0, s.pending - 1) }));
      const explicit = explicitWrites('quality_filters') > 0 || latest.current !== opened.current;
      const now = qualityKey(latest.current);
      sentWrites.current = explicitWrites('quality_filters');
      if (!answer || !Array.isArray(answer.filters)) {
        useConfirmedQualityFilters.setState({ failed: 'Could not read the workspace quality filters' });
        if (explicit) { send(now); return; }  // an edit or restore made while it tried: this page's, sent
        // Not joined: a later change in this page is an explicit one and is sent; the watcher takes the server's
        // filters once it answers.
        synced.current = JOIN_FAILED;
        initial.current?.resolve();
        return;
      }
      if (answer.adopted && !explicit) {
        const adopted: LayerQualityFilter[] = normalizeQualityFilterLayers(answer.filters.map(f => ({
          layer: String(f.layer ?? '*'), qualityName: String(f.quality_name ?? 'nq'),
          minValue: Number(f.min_value) || 0, enabled: true,
        })));
        const adoptedKey = qualityKey(adopted);
        synced.current = adoptedKey;
        useConfirmedQualityFilters.setState({ key: adoptedKey, failed: null });
        if (adoptedKey !== now) {
          // The workspace's filters, as this page's own (not an undo step, not an explicit write).
          adoptIntoStore(st => ({ activeColormap: { ...st.activeColormap, qualityFilters: adopted } }));
        }
        initial.current?.resolve();
        return;
      }
      if (!answer.adopted) {
        // The server took this page's filters (a fresh workspace).
        synced.current = sentKey;
        useConfirmedQualityFilters.setState(s => ({ key: sentKey, revision: s.revision + (answer.changed ? 1 : 0), failed: null }));
        if (answer.changed) useBrowserStore.getState().triggerRefresh();
      }
      // An explicit change made while joining (or the page's own edit since): send it.
      if (answer.adopted || now !== sentKey) send(now);
      else initial.current?.resolve();
    });
  }, [enabled, key, writeCount, retryToken]);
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
