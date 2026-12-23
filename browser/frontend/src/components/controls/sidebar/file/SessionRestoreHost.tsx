import { useEffect, useState } from 'react';
import { checkSessionFiles, importSession, type SessionFileCheck } from '../../../../api/session';
import { useBrowserStore } from '../../../../stores/browserStore';
import { useCheckpointStore } from '../../../../stores/checkpointStore';
import { guardDestructiveActionWithContext } from '../../../../features/checkpoints/autoCheckpoint';
import { releaseProtectionToken } from '../../../../api/checkpoints';
import { broadcastWorkspaceReplaced } from '../../../../features/checkpoints/windowSync';
import { getWorkspaceGeneration } from '../../../../features/checkpoints/workspaceGeneration';
import { buildSessionManifest } from '../../../../utils/sessionManifest';
import { duringSessionRestore, setSessionRestoreHandler, type SessionRestoreOutcome } from '../../../../utils/sessionRestore';
import { SessionRelinkDialog } from './SessionRelinkDialog';
import { ensureClusterRefsConnected } from '../../../../utils/connectCluster';
import { previewSessionNote } from '../../../../utils/previewFeatures';
import { findMigrationNotices } from '../../../../features/hub/hubMigration';

export const CLUSTER_NOT_CONNECTED =
  'Not connected to the cluster, so the session was not restored (what is open now is unchanged). '
  + 'Use Connect to cluster… and restore it again.';

async function restore(
  session: Record<string, unknown>,
  pathMapping?: Record<string, string>,
  options?: { importCheckpoints?: boolean },
): Promise<SessionRestoreOutcome> {
  return duringSessionRestore(() => restoreInner(session, pathMapping, options));
}

async function restoreInner(
  session: Record<string, unknown>,
  pathMapping?: Record<string, string>,
  options?: { importCheckpoints?: boolean },
): Promise<SessionRestoreOutcome> {
  const originatingGen = getWorkspaceGeneration();
  const originatingProjectId = useCheckpointStore.getState().projectId;
  const guard = await guardDestructiveActionWithContext({
    reason: 'before_session_replace',
    name: 'Before replacing session',
    actionLabel: 'replace the current session',
  });
  if (!guard.proceed) {
    return { restored: false, message: 'Session import cancelled.' };
  }
  const boundProjectId = originatingProjectId ?? guard.projectId ?? useCheckpointStore.getState().projectId;
  const boundGeneration = originatingGen ?? guard.workspaceGeneration ?? getWorkspaceGeneration();
  // R5-4 & H03: If a safety backup succeeded on a cold store, refuse replacing the workspace unless BOTH
  // its initiating project identity AND workspace generation were resolved and can be bound on the import!
  if (guard.backupCreated && (!boundProjectId || boundGeneration === null)) {
    if (guard.protectionToken) void releaseProtectionToken(guard.protectionToken, boundProjectId);
    useBrowserStore.getState().setError('Could not determine the initiating checkpoint project or workspace generation after safety backup; session import cancelled.');
    return { restored: false, message: 'Session import cancelled.' };
  }
  const setError = useBrowserStore.getState().setError;
  const findBefore = new Set(findMigrationNotices());
  try {
    const importOpts = {
      ...(options?.importCheckpoints === false ? { importCheckpoints: false } : {}),
      ...(boundGeneration !== null ? { expectedGeneration: boundGeneration } : {}),
      ...(boundProjectId ? { expectedProjectId: boundProjectId } : {}),
      ...(guard.protectionToken ? { protectionToken: guard.protectionToken } : {}),
    };
    const result = Object.keys(importOpts).length > 0
      ? await importSession(session, pathMapping, importOpts)
      : await importSession(session, pathMapping);
    if (result.stale === true || result.success === false) {
      return {
        restored: false,
        message: 'Session import was superseded by a newer workspace change.',
      };
    }
    const importResults = result.results as any;
    const importedCkpts = Number(importResults?.checkpoints_imported ?? 0);
    const nextGen = typeof result.workspace_generation === 'number'
      ? result.workspace_generation
      : (getWorkspaceGeneration() ?? 1);
    const sessionLabel = typeof session.name === 'string' && session.name.trim()
      ? session.name.trim()
      : 'Imported session';
    if (importedCkpts > 0 || result.project_id || typeof result.workspace_generation === 'number') {
      void useCheckpointStore.getState().refresh();
      broadcastWorkspaceReplaced({
        workspaceGeneration: nextGen,
        checkpointRevision: typeof result.checkpoint_revision === 'number' ? result.checkpoint_revision : undefined,
        activeCheckpointId: typeof result.active_checkpoint_id === 'string' ? result.active_checkpoint_id : null,
        checkpointName: sessionLabel,
        previousGeneration: boundGeneration,
        previousProjectId: boundProjectId,
        previousCheckpointId: (result.previous_workspace as { safety_checkpoint_id?: string | null } | undefined)?.safety_checkpoint_id ?? null,
      });
    }
    const failedDatasets = importResults?.datasets_failed?.length ?? 0;
    const failedOverlays = importResults?.overlays_failed?.length ?? 0;
    const failedAnnotations = importResults?.annotations_failed?.length ?? 0;
    const failedConsensus = Array.isArray((importResults as { consensus_runs_failed?: unknown[] } | undefined)?.consensus_runs_failed)
      ? ((importResults as { consensus_runs_failed: unknown[] }).consensus_runs_failed)
      : [];
    const rejectedRefills = (result as { _rejectedRefills?: Record<string, string> })._rejectedRefills;
    const rejectedRefillKeys = rejectedRefills ? Object.keys(rejectedRefills) : [];
    const malformedFields = (result as { _malformedFields?: string[] })._malformedFields ?? [];
    const incompleteConsensus = Boolean(result.incomplete_consensus_runs || failedConsensus.length > 0);
    // Expose a committed-but-unverified recovery state if refills, consensus runs, or fields were incomplete (R12-H05, R13-M04).
    if (rejectedRefillKeys.length > 0 || incompleteConsensus || malformedFields.length > 0 || importResults?.contact_map_error) {
      useCheckpointStore.getState().noteRestored(
        typeof result.active_checkpoint_id === 'string' ? result.active_checkpoint_id : null,
        {
          checkpointName: sessionLabel,
          projectId: typeof result.project_id === 'string' ? result.project_id : null,
          workspaceGeneration: typeof result.workspace_generation === 'number' ? result.workspace_generation : null,
          verification: {
            verified: false,
            timedOut: false,
            panels: {},
            ...(rejectedRefills ? { rejectedRefills } : {}),
          },
        },
      );
    }
    // Parts of the session written by plugin packs this build doesn't have (api/sessionPacks.ts): one line.
    const packNote = typeof result.pack_note === 'string' ? result.pack_note : '';
    if (
      failedDatasets
      || failedOverlays
      || failedAnnotations
      || failedConsensus.length > 0
      || rejectedRefillKeys.length > 0
      || importResults?.fasta_error
      || importResults?.contact_map_error
      || packNote
    ) {
      setError([
        failedDatasets ? `${failedDatasets} dataset${failedDatasets === 1 ? '' : 's'} failed` : '',
        // Live lift turned off on this server: say how to open them (services/lift/registration.py).
        ...((importResults?.datasets_failed ?? []) as Array<{ error?: string }>)
          .map(f => f.error ?? '').filter(e => e.includes('FIBERBROWSER_LIVE_LIFT')).slice(0, 1),
        failedOverlays ? `${failedOverlays} overlay${failedOverlays === 1 ? '' : 's'} failed` : '',
        failedAnnotations ? `${failedAnnotations} annotation file${failedAnnotations === 1 ? '' : 's'} failed` : '',
        failedConsensus.length > 0 ? `Consensus runs not restored: ${failedConsensus.map(String).join(', ')}` : '',
        rejectedRefillKeys.length > 0 ? `Saved cluster refills could not be restored for panel(s): ${rejectedRefillKeys.join(', ')}` : '',
        importResults?.fasta_error ? `FASTA: ${importResults.fasta_error}` : '',
        importResults?.contact_map_error ? `Contact map: ${importResults.contact_map_error}` : '',
        packNote,
      ].filter(Boolean).join('; '));
    }
    const warnings = buildSessionManifest(useBrowserStore.getState()).warnings;
    // Preview features the session uses while previews are off: kept, and said in one line (utils/previewFeatures).
    const previewNote = previewSessionNote(useBrowserStore.getState() as never);
    const popoutTreeMissing = typeof importResults?.popout_tree_missing_reads === 'number'
      ? importResults.popout_tree_missing_reads
      : 0;
    const popoutTreeNote = popoutTreeMissing > 0
      ? `Pop-out tree: ${popoutTreeMissing.toLocaleString()} saved read ID${popoutTreeMissing === 1 ? '' : 's'} missing from changed source BAMs.`
      : '';
    // The hub's Find tabs (3.2, flag on): a hidden hub tile shown again (features/hub/hubMigration.ts).
    const ckptNote = importedCkpts > 0
      ? `Imported ${importedCkpts} checkpoint${importedCkpts === 1 ? '' : 's'}.`
      : '';
    const notes = [ckptNote, packNote, previewNote, popoutTreeNote, ...findMigrationNotices().filter(n => !findBefore.has(n))].filter(Boolean).join(' ');
    // TODO: report read loading through completion; tracks keep loading locally in useReadTrackData, not the browser loading flag.
    return {
      restored: true,
      message: notes ? `Session restored. ${notes}` : warnings.length === 0
        ? 'Session restored.'
        : `Session restored with ${warnings.length} warning${warnings.length === 1 ? '' : 's'} (see Save session in the sidebar).`,
    };
  } catch (error: any) {
    if (guard.protectionToken) {
      void releaseProtectionToken(guard.protectionToken, boundProjectId);
    }
    setError(error?.message || 'Failed to restore session');
    return { restored: false };
  }
}

/** Mounted once: restores sessions requested anywhere, via the relink dialog when files moved. */
export function SessionRestoreHost() {
  const [pending, setPending] = useState<{
    session: Record<string, unknown>;
    check: SessionFileCheck;
    importCheckpoints?: boolean;
    resolve: (outcome: SessionRestoreOutcome) => void;
  } | null>(null);

  useEffect(() => {
    setSessionRestoreHandler(async (session, options) => {
      // Check the session's files before touching current state, so a session
      // saved on another computer can be relinked instead of half-restoring.
      let check: SessionFileCheck | null = null;
      try {
        check = await checkSessionFiles(session);
      } catch {
        check = null;
      }
      // Files on a cluster: connect to their host first (the dialog opens
      // prefilled with the host and folders). Closing the dialog cancels the
      // restore and keeps what is open now, like opening from the Library.
      if (check?.remote && check.remote.disconnected > 0) {
        const connected = await ensureClusterRefsConnected(check.remote.refs.map(r => r.ref), 'This session');
        if (!connected) {
          return { restored: false, message: CLUSTER_NOT_CONNECTED };
        }
      }
      if (check && (check.missing > 0 || check.changed > 0)) {
        // A newer restore supersedes one still waiting in the relink dialog: the older one is settled (not restored),
        // never left pending (its count would block other work for good).
        return new Promise<SessionRestoreOutcome>(resolve => setPending(prev => {
          prev?.resolve({ restored: false });
          return { session, check: check!, importCheckpoints: options?.importCheckpoints, resolve };
        }));
      }
      return restore(session, undefined, options);
    });
    return () => setSessionRestoreHandler(null);
  }, []);

  if (!pending) return null;
  return (
    <SessionRelinkDialog
      session={pending.session}
      initialCheck={pending.check}
      initialImportCheckpoints={pending.importCheckpoints ?? true}
      onCancel={() => {
        pending.resolve({ restored: false });
        setPending(null);
      }}
      onRestore={(mapping, relinkOptions) => {
        const { session, resolve, importCheckpoints } = pending;
        setPending(null);
        const finalOpt = relinkOptions?.importCheckpoints !== undefined
          ? { importCheckpoints: relinkOptions.importCheckpoints }
          : (importCheckpoints !== undefined ? { importCheckpoints } : undefined);
        void restore(session, mapping, finalOpt).then(resolve);
      }}
    />
  );
}
