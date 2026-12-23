import { useCallback, useEffect, useState } from 'react';
import { pickFile } from '../api/files';
import { loadFasta } from '../api/reference';
import { showLoadedReference } from '../utils/referenceNavigation';
import { useBrowserStore } from '../stores/browserStore';
import { autoSaveNow } from './useAutoSave';
import { markReferenceChosen } from '../stores/referenceNoticeStore';
import { guardDestructiveActionWithContext } from '../features/checkpoints/autoCheckpoint';
import { releaseProtectionToken } from '../api/checkpoints';
import { getObservedWorkspaceGeneration, getWorkspaceGeneration } from '../features/checkpoints/workspaceGeneration';
import { useCheckpointStore } from '../stores/checkpointStore';
import { noteSequenceDigest, referenceKey } from '../utils/regionReference';

export interface ReferenceFileStatus {
  has_gtf: boolean;
  gene_count: number;
  fasta_error?: string | null;
}

let fastaLoadOpSeq = 0;

export function useReferenceFastaLoader(
  status: ReferenceFileStatus | null,
  onRemoveGtf: () => void,
) {
  const [fastaLoading, setFastaLoading] = useState(false);
  const [fastaError, setFastaError] = useState<string | null>(null);
  const hasFasta = useBrowserStore(s => s.hasFasta);
  const fastaPath = useBrowserStore(s => s.fastaPath);
  const setHasFasta = useBrowserStore(s => s.setHasFasta);
  const setFastaPath = useBrowserStore(s => s.setFastaPath);
  const setCurrentGenome = useBrowserStore(s => s.setCurrentGenome);

  useEffect(() => {
    if (status?.fasta_error) {
      setFastaError(prev => prev ?? status.fasta_error ?? null);
    }
  }, [status?.fasta_error]);

  const handleLoadFasta = useCallback(async () => {
    const myOpSeq = ++fastaLoadOpSeq;
    setFastaLoading(true);
    setFastaError(null);
    let protToken: string | null = null;
    let protProjectId: string | null = null;
    let protGen: number | null = null;
    let startGen = getWorkspaceGeneration();
    let startObsGen = getObservedWorkspaceGeneration();
    let startProjectId = useCheckpointStore.getState().projectId ?? null;
    const isStale = (): boolean => {
      if (myOpSeq !== fastaLoadOpSeq) return true;
      const curGen = getWorkspaceGeneration();
      const curObs = getObservedWorkspaceGeneration();
      const curProj = useCheckpointStore.getState().projectId ?? null;
      if (startGen !== null && curGen !== null && curGen !== startGen) return true;
      if (startObsGen !== null && curObs !== null && curObs !== startObsGen) return true;
      if (startGen !== null && curObs !== null && curObs > startGen) return true;
      if (startProjectId !== null && curProj !== null && curProj !== startProjectId) return true;
      return false;
    };
    try {
      const picked = await pickFile('fasta');
      if (!picked.success || !picked.path) {
        setFastaLoading(false);
        return;
      }
      if (isStale()) return;

      const curBrowser = useBrowserStore.getState();
      if (curBrowser.hasFasta && curBrowser.fastaPath !== picked.path) {
        const guard = await guardDestructiveActionWithContext({
          reason: 'before_reference_change',
          name: 'Before changing reference FASTA',
          actionLabel: 'change the reference FASTA',
        });
        if (!guard.proceed) {
          setFastaLoading(false);
          return;
        }
        protToken = guard.protectionToken;
        protProjectId = guard.projectId;
        protGen = guard.workspaceGeneration;
        if (protGen !== null) startGen = protGen;
        if (protProjectId !== null) startProjectId = protProjectId;
      }
      if (isStale()) return;

      const loadOpts = {
        ...(protToken ? { protectionToken: protToken } : {}),
        ...(protProjectId ? { expectedProjectId: protProjectId } : {}),
        ...(protGen !== null ? { expectedGeneration: protGen } : {}),
      };
      const res = Object.keys(loadOpts).length > 0
        ? await loadFasta(picked.path, loadOpts)
        : await loadFasta(picked.path);
      if (isStale()) return;
      if (res.success) {
        markReferenceChosen();
        const nextFastaPath = res.path || picked.path;
        const nextGenome = res.inferred_genome ?? null;
        setHasFasta(true);
        setFastaPath(nextFastaPath);
        setCurrentGenome(nextGenome);
        if ('reference_sequence_digest' in res) {
          noteSequenceDigest(referenceKey(nextGenome, nextFastaPath), res.reference_sequence_digest ?? null);
        }
        if (status?.has_gtf) {
          onRemoveGtf();
        }
        void showLoadedReference({
          isStale,
          expectedGeneration: startGen,
          expectedProjectId: startProjectId,
        });
        setTimeout(() => {
          if (!isStale()) void autoSaveNow();
        }, 500);
      } else {
        setFastaError(res.error || 'Failed to load FASTA');
      }
    } catch (e) {
      if (!isStale()) {
        setFastaError(e instanceof Error ? e.message : 'Failed to load FASTA');
      }
    } finally {
      if (protToken) void releaseProtectionToken(protToken, protProjectId);
      setFastaLoading(false);
    }
  }, [onRemoveGtf, setCurrentGenome, setFastaPath, setHasFasta, status?.has_gtf]);

  return {
    fastaLoading,
    fastaError,
    fastaPath,
    hasFasta,
    handleLoadFasta,
    setFastaError,
  };
}
