import { useEffect, useRef } from 'react';
import { create } from 'zustand';
import { useBrowserStore } from '../stores/browserStore';
import { adoptIntoStore, checkServerReadSettings, explicitWrites, joinReadSetting, onServerReadSettings, READ_SETTINGS_POLL_MS,
  readSettingsRestoreEpoch, serialWrites, settingsWrite, useExplicitWrites } from './readSettingsJoin';
import { getWorkspaceGeneration } from '../features/checkpoints/workspaceGeneration';

/** The workspace read settings the server confirmed it composes reads with: legacy-layer inference (``legacy``:
 *  JSON [enabled, nuc_min_size]) and the read-end footprint cutoff (``readEnd``: hide_short). ``revision`` counts the
 *  confirmations that changed the server's settings. Reads keyed on these settings (the graph panel) reload on the
 *  confirmed values and revision, not on the local edit: a load sent before the settings POST applied would answer
 *  with the old rows and be cached as current (same mechanism as useConfirmedQualityFilters). */
export const useConfirmedReadSettings = create<{ legacy: string | null; readEnd: boolean | null; revision: number; pending: number }>(
  () => ({ legacy: null, readEnd: null, revision: 0, pending: 0 }));

// Writes of each setting go to the server in the order made (Codex r5: true -> false -> true could settle as false).
const legacyWrites = serialWrites();
const readEndWrites = serialWrites();

/** Sync legacy-layer inference to the server; confirm the applied values (useConfirmedReadSettings).
 *  The first sync joins the workspace (hooks/readSettingsJoin.ts): the server keeps a value a client already set
 *  (the page adopts it unless an explicit change was made meanwhile) or applies the page's, in one step. Another
 *  window's later change is adopted (checkServerReadSettings). */
export function useLegacyLayerInferenceSync(enabled: boolean, nucMinSize: number, active: boolean): void {
  const sent = useRef<string | null>(null);
  const opened = useRef<[boolean, number]>([enabled, nucMinSize]);
  const latest = useRef<[boolean, number]>([enabled, nucMinSize]);
  latest.current = [enabled, nucMinSize];
  const joined = useRef<'no' | 'joining' | 'yes'>('no');
  const writeCount = useExplicitWrites(w => w.legacy_layer_inference);
  const sentWrites = useRef(0);
  useEffect(() => onServerReadSettings((server, invalidate) => {
    const v = server.legacy_layer_inference;
    if (!v || typeof v.enabled !== 'boolean' || typeof v.nuc_min_size !== 'number' || (!server._restored && joined.current !== 'yes')) return false;
    if (server._restored) joined.current = 'yes';
    const applied = JSON.stringify([v.enabled, v.nuc_min_size]);
    const changed = applied !== sent.current;
    if (!changed && !invalidate) return false;
    sent.current = applied;
    sentWrites.current = explicitWrites('legacy_layer_inference');
    useConfirmedReadSettings.setState(s => ({ legacy: applied, revision: s.revision + 1 }));
    if (applied !== JSON.stringify(latest.current)) {
      adoptIntoStore(st => ({ legacyLayerInference: v.enabled as boolean, legacyNucMinSize: v.nuc_min_size as number,
        refreshGeneration: st.refreshGeneration + 1 }));
    }
    return changed;
  }), []);
  useEffect(() => {
    if (!active) return;
    const send = (on: boolean, size: number) => {
      const key = JSON.stringify([on, size]);
      const originEpoch = readSettingsRestoreEpoch();
      const originGen = getWorkspaceGeneration();
      sent.current = key;
      sentWrites.current = explicitWrites('legacy_layer_inference');
      useConfirmedReadSettings.setState(s => ({ pending: s.pending + 1 }));
      legacyWrites(() => settingsWrite('/api/legacy_layer_inference', { enabled: on, nuc_min_size: size }, {
        restoreEpoch: originEpoch,
        workspaceGeneration: originGen,
      })).then(res => {
        if (res.status === 409 || readSettingsRestoreEpoch() !== originEpoch) return null;
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.json();
      }).then((body: { changed?: boolean; enabled?: boolean; nuc_min_size?: number } | null) => {
        if (!body || readSettingsRestoreEpoch() !== originEpoch) return;
        // An answer for a superseded edit: the later POST's answer confirms (and counts) the server's change.
        if (sent.current !== key) return;
        const legacy = typeof body?.enabled === 'boolean' && typeof body?.nuc_min_size === 'number'
          ? JSON.stringify([body.enabled, body.nuc_min_size]) : key;
        useConfirmedReadSettings.setState(s => {
          const changed = typeof body?.changed === 'boolean' ? body.changed : s.legacy !== legacy;
          return { legacy, revision: s.revision + (changed ? 1 : 0) };
        });
      }).catch(err => {
        if (readSettingsRestoreEpoch() !== originEpoch) return;
        console.error('Failed to sync legacy layer inference settings:', err);
      }).finally(() => {
        useConfirmedReadSettings.setState(s => ({ pending: Math.max(0, s.pending - 1) }));
      });
    };
    if (joined.current === 'joining') return;
    if (joined.current === 'no') {
      joined.current = 'joining';
      const [on0, size0] = latest.current;
      const sentKey = JSON.stringify([on0, size0]);
      void joinReadSetting<{ enabled?: boolean; nuc_min_size?: number }>(
        'legacy_layer_inference', { enabled: on0, nuc_min_size: size0 },
      ).then(answer => {
        joined.current = 'yes';
        const [on, size] = latest.current;
        const now = JSON.stringify([on, size]);
        const explicit = explicitWrites('legacy_layer_inference') > 0
          || on !== opened.current[0] || size !== opened.current[1];
        sentWrites.current = explicitWrites('legacy_layer_inference');
        if (!answer || typeof answer.enabled !== 'boolean' || typeof answer.nuc_min_size !== 'number') {
          if (explicit) send(on, size);  // an edit or restore made while it tried: this page's, sent
          else sent.current = null;      // not joined: the watcher takes the server's value once it answers
          return;
        }
        const applied = JSON.stringify([answer.enabled, answer.nuc_min_size]);
        if (answer.adopted && !explicit) {
          sent.current = applied;
          useConfirmedReadSettings.setState({ legacy: applied });
          if (applied !== now) {
            adoptIntoStore(st => ({ legacyLayerInference: answer.enabled as boolean,
              legacyNucMinSize: answer.nuc_min_size as number, refreshGeneration: st.refreshGeneration + 1 }));
          }
          return;
        }
        if (!answer.adopted) {
          sent.current = sentKey;
          useConfirmedReadSettings.setState(s => ({ legacy: applied, revision: s.revision + (answer.changed ? 1 : 0) }));
        }
        if (answer.adopted || now !== sentKey) send(on, size);
      });
      return;
    }
    if (sent.current === JSON.stringify([enabled, nucMinSize]) && sentWrites.current === writeCount) return;
    send(enabled, nucMinSize);
  }, [enabled, nucMinSize, active, writeCount]);
}

/** Sync the read-end footprint setting to the server; confirm the applied value. Reads (whose URL carries
 *  appliedHideShortEndFootprints) are fetched again under the confirmed setting, analyses through the refresh
 *  generation, graph rows through useConfirmedReadSettings. The first sync joins the workspace, and another window's
 *  later change is adopted, as above. */
export function useReadEndFootprintsSync(hideShort: boolean, active: boolean): void {
  const sent = useRef<boolean | null>(null);
  const opened = useRef(hideShort);
  const latest = useRef(hideShort);
  latest.current = hideShort;
  const joined = useRef<'no' | 'joining' | 'yes'>('no');
  const writeCount = useExplicitWrites(w => w.read_end_footprints);
  const sentWrites = useRef(0);
  useEffect(() => onServerReadSettings((server, invalidate) => {
    const hide = server.read_end_footprints?.hide_short;
    if (typeof hide !== 'boolean' || (!server._restored && joined.current !== 'yes')) return false;
    if (server._restored) joined.current = 'yes';
    const changed = hide !== sent.current;
    if (!changed && !invalidate) return false;
    sent.current = hide;
    sentWrites.current = explicitWrites('read_end_footprints');
    const store = useBrowserStore.getState();
    store.setAppliedHideShortEndFootprints(hide);
    if (hide !== latest.current) adoptIntoStore({ hideShortEndFootprints: hide });
    useConfirmedReadSettings.setState(s => ({ readEnd: hide, revision: s.revision + 1 }));
    return changed;
  }), []);
  useEffect(() => {
    if (!active) return;
    const send = (hide: boolean) => {
      const originEpoch = readSettingsRestoreEpoch();
      const originGen = getWorkspaceGeneration();
      sent.current = hide;
      sentWrites.current = explicitWrites('read_end_footprints');
      useConfirmedReadSettings.setState(s => ({ pending: s.pending + 1 }));
      readEndWrites(() => settingsWrite('/api/read_end_footprints', { hide_short: hide }, {
        restoreEpoch: originEpoch,
        workspaceGeneration: originGen,
      })).then(res => {
        if (res.status === 409 || readSettingsRestoreEpoch() !== originEpoch) return null;
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.json();
      }).then((body: { changed?: boolean; hide_short?: boolean } | null) => {
        if (!body || readSettingsRestoreEpoch() !== originEpoch) return;
        // An answer for a superseded edit: the later POST's answer applies and confirms (writes land in order).
        if (sent.current !== hide) return;
        const store = useBrowserStore.getState();
        const confirmed = typeof body?.hide_short === 'boolean' ? body.hide_short : null;
        if (confirmed !== null) store.setAppliedHideShortEndFootprints(confirmed);
        if (body?.changed) store.triggerRefresh();
        const readEnd = confirmed ?? hide;
        useConfirmedReadSettings.setState(s => {
          const changed = typeof body?.changed === 'boolean' ? body.changed : s.readEnd !== readEnd;
          return { readEnd, revision: s.revision + (changed ? 1 : 0) };
        });
      }).catch(err => {
        if (readSettingsRestoreEpoch() !== originEpoch) return;
        console.error('Failed to sync the read-end footprint setting:', err);
      }).finally(() => {
        useConfirmedReadSettings.setState(s => ({ pending: Math.max(0, s.pending - 1) }));
      });
    };
    if (joined.current === 'joining') return;
    if (joined.current === 'no') {
      joined.current = 'joining';
      const sentHide = latest.current;
      void joinReadSetting<{ hide_short?: boolean }>('read_end_footprints', { hide_short: sentHide }).then(answer => {
        joined.current = 'yes';
        const now = latest.current;
        const explicit = explicitWrites('read_end_footprints') > 0 || now !== opened.current;
        sentWrites.current = explicitWrites('read_end_footprints');
        if (!answer || typeof answer.hide_short !== 'boolean') {
          if (explicit) send(now);   // an edit or restore made while it tried: this page's, sent
          else sent.current = null;  // not joined: the watcher takes the server's value once it answers
          return;
        }
        const applied = answer.hide_short;
        const store = useBrowserStore.getState();
        if (answer.adopted && !explicit) {
          sent.current = applied;
          store.setAppliedHideShortEndFootprints(applied);
          if (applied !== now) adoptIntoStore({ hideShortEndFootprints: applied });
          useConfirmedReadSettings.setState({ readEnd: applied });
          return;
        }
        if (!answer.adopted) {
          sent.current = sentHide;
          store.setAppliedHideShortEndFootprints(applied);
          if (answer.changed) store.triggerRefresh();
          useConfirmedReadSettings.setState(s => ({ readEnd: applied, revision: s.revision + (answer.changed ? 1 : 0) }));
        }
        if (answer.adopted || now !== sentHide) send(now);
      });
      return;
    }
    if (sent.current === hideShort && sentWrites.current === writeCount) return;
    send(hideShort);
  }, [hideShort, active, writeCount]);
}

/** Check the workspace's read settings when this window gains focus or becomes visible, and every
 *  READ_SETTINGS_POLL_MS while visible: when another window changed them, this window adopts them (3.1.5). */
export function useReadSettingsWatch(active: boolean, pollMs = READ_SETTINGS_POLL_MS): void {
  useEffect(() => {
    if (!active) return;
    const check = () => { if (document.visibilityState !== 'hidden') void checkServerReadSettings(); };
    const onVisibility = () => { if (document.visibilityState === 'visible') check(); };
    window.addEventListener('focus', check);
    document.addEventListener('visibilitychange', onVisibility);
    const timer = window.setInterval(check, pollMs);
    return () => {
      window.removeEventListener('focus', check);
      document.removeEventListener('visibilitychange', onVisibility);
      window.clearInterval(timer);
    };
  }, [active, pollMs]);
}
