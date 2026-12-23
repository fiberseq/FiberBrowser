/**
 * Formatting and predicate helpers for Checkpoints Phase 2 UI & automatic safety triggers.
 */
import type { CheckpointRecord, CheckpointSummary } from '../../api/checkpoints';
import type { BrowserState } from '../../stores/browserStore';
import { useDafcStore } from '../../stores/dafcStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { useGalleryStore } from '../plots/gallery';
import { isPublicMode } from '../../utils/publicMode';
import { isSandboxPage } from '../../utils/sandbox';
import { DEFAULT_PEAK_RULES } from '../../types';

const DEFAULT_PEAK_RULE_IDS = new Set(DEFAULT_PEAK_RULES.map(r => r.id));

export function checkpointsEnabledHere(): boolean {
  if (typeof window !== 'undefined' && (window as unknown as { __FIBERBROWSER_RENDER_MODE?: boolean }).__FIBERBROWSER_RENDER_MODE) {
    return false;
  }
  return !isPublicMode() && !isSandboxPage();
}

export function workspaceHasProtectableWork(state: Partial<BrowserState>): boolean {
  if ((state.datasets?.length ?? 0) > 0) return true;
  if ((state.orthogonalTracks?.length ?? 0) > 0) return true;
  if ((state.annotationFiles?.length ?? 0) > 0) return true;
  if ((state.modificationOverlays?.length ?? 0) > 0) return true;
  if ((state.genes?.length ?? 0) > 0) return true;
  if (Boolean(state.fastaPath)) return true;
  if (Boolean(state.currentGenome)) return true;
  if (Boolean((state as { hasFasta?: boolean }).hasFasta)) return true;
  if (Object.values(state.clusterAssignments ?? {}).some(m => m && Object.keys(m).length > 0)) return true;
  if ((state.selectedPeaks?.size ?? 0) > 0) return true;
  if (((state as { selectedFeatures?: unknown[] }).selectedFeatures?.length ?? 0) > 0) return true;
  if ((state.footprintGroups?.length ?? 0) > 0) return true;
  if ((state.savedClusters?.length ?? 0) > 0) return true;
  if ((state.peakRules ?? []).some(r => r && !DEFAULT_PEAK_RULE_IDS.has(r.id))) return true;
  if ((state.highlights?.length ?? 0) > 0) return true;
  if ((state.cooccClusterSelections?.length ?? 0) > 0) return true;
  if (Object.values(state.filteredReadIds ?? {}).some(v => (v instanceof Set ? v.size > 0 : Array.isArray(v) && (v as unknown[]).length > 0))) return true;
  if (Object.keys(state.readFilterSources ?? {}).length > 0) return true;
  if ((state.catalog?.length ?? 0) > 0) return true;
  if ((state.savedTracks?.length ?? 0) > 0) return true;
  if ((state.captureRegions?.length ?? 0) > 0) return true;
  if ((state.compositeTracks ?? []).some(t => t && t.id !== '__default_metaprofile__')) return true;
  // Serialized Feature Hub extension state (H9): scans, anchor sets, selections, association runs, overlay, find.
  const hub = (state as {
    featureHub?: {
      scans?: unknown[];
      anchors?: unknown[];
      selected?: unknown[];
      assocRuns?: unknown[];
      overlay?: Record<string, unknown> | null;
      find?: Record<string, unknown> | null;
      pinned?: unknown[];
    };
  }).featureHub;
  if (hub && typeof hub === 'object') {
    if ((hub.scans?.length ?? 0) > 0) return true;
    if ((hub.anchors?.length ?? 0) > 0) return true;
    if ((hub.selected?.length ?? 0) > 0) return true;
    if ((hub.assocRuns?.length ?? 0) > 0) return true;
    if ((hub.pinned?.length ?? 0) > 0) return true;
    if (hub.overlay && Object.keys(hub.overlay).length > 0) return true;
    if (hub.find && Object.keys(hub.find).length > 0) return true;
  }
  if (useDafcStore.getState().dafcLoaded) return true;
  const galleryEntries = useGalleryStore.getState().entries ?? [];
  if (galleryEntries.some(e => e && e.status !== 'working')) return true;
  const readActions = useReadActionsStore.getState();
  if (Object.values(readActions.excludedReadIds ?? {}).some(s => s && s.size > 0)) return true;
  if ((readActions.pinnedReadIds?.length ?? 0) > 0) return true;
  return false;
}

export function workspaceHasExistingClustering(state: Partial<BrowserState>): boolean {
  return Object.values(state.clusterAssignments ?? {}).some(m => m && Object.keys(m).length > 0);
}

/**
 * Format a compact summary line matching the design:
 * e.g. "3 datasets · 5 panels · refill on · 1 pop-out · 2 plots"
 */
export function formatCheckpointSummary(summary: CheckpointSummary | undefined | null): string {
  if (!summary) return 'Empty workspace';
  const parts: string[] = [];
  const ds = Number(summary.dataset_count ?? 0);
  const panels = Number(summary.panel_count ?? 0);
  const popouts = Number(summary.popout_count ?? 0);
  const plots = Number(summary.plot_count ?? 0);
  const clusters = Number(summary.cluster_count ?? 0);
  const fits = Number(summary.cluster_fit_count ?? 0);

  parts.push(`${ds} dataset${ds === 1 ? '' : 's'}`);
  if (panels > 0) parts.push(`${panels} panel${panels === 1 ? '' : 's'}`);
  if (clusters > 0) {
    parts.push(`${clusters} cluster${clusters === 1 ? '' : 's'}`);
  } else if (fits > 0 && summary.cluster_k) {
    parts.push(`K=${summary.cluster_k}`);
  }
  if (summary.refill_active) parts.push('refill on');
  if (popouts > 0) parts.push(`${popouts} pop-out${popouts === 1 ? '' : 's'}`);
  if (plots > 0) parts.push(`${plots} plot${plots === 1 ? '' : 's'}`);
  return parts.join(' · ');
}

export function generateDefaultCheckpointName(state: Partial<BrowserState>, existingCount: number): string {
  const hasClusters = workspaceHasExistingClustering(state);
  const dsCount = state.datasets?.length ?? 0;
  if (state.chrom && typeof state.start === 'number' && typeof state.end === 'number') {
    const locus = `${state.chrom}:${Math.round(state.start).toLocaleString()}-${Math.round(state.end).toLocaleString()}`;
    if (hasClusters && state.clusterK) {
      return `${locus} · K=${state.clusterK}`;
    }
    return locus;
  }
  if (dsCount > 0) {
    return `Checkpoint ${existingCount + 1} (${dsCount} dataset${dsCount === 1 ? '' : 's'})`;
  }
  return `Checkpoint ${existingCount + 1}`;
}

export function formatBytesCompact(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${kb.toFixed(kb >= 100 ? 0 : 1)} KB`;
  const mb = kb / 1024;
  if (mb < 1024) return `${mb.toFixed(mb >= 100 ? 0 : 1)} MB`;
  const gb = mb / 1024;
  return `${gb.toFixed(2)} GB`;
}

export function formatCheckpointTime(iso: string | undefined | null): string {
  if (!iso) return '';
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return String(iso);
  const now = new Date();
  const sameDay =
    dt.getFullYear() === now.getFullYear()
    && dt.getMonth() === now.getMonth()
    && dt.getDate() === now.getDate();
  const timeStr = dt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  if (sameDay) return `Today, ${timeStr}`;
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  const isYesterday =
    dt.getFullYear() === yesterday.getFullYear()
    && dt.getMonth() === yesterday.getMonth()
    && dt.getDate() === yesterday.getDate();
  if (isYesterday) return `Yesterday, ${timeStr}`;
  return `${dt.toLocaleDateString([], { month: 'short', day: 'numeric' })}, ${timeStr}`;
}

export function parentCheckpointName(
  cp: CheckpointRecord,
  all: readonly CheckpointRecord[],
): string | null {
  if (!cp.parent_id) return null;
  const parent = all.find(c => c.id === cp.parent_id);
  return parent ? parent.name : null;
}
