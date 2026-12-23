/**
 * Checkpoint Phase D hydration & displayed-read identity verification.
 *
 * Reuses the shared `hydrateServerImportResult()` path from `api/session.ts` inside
 * `duringCheckpointRestore()` + `duringSessionRestore()`, adopts confirmed backend
 * read settings without writing stale local values back, restores completed cluster
 * refill maps without refitting, establishes a fresh single-baseline Undo stack, and
 * verifies rendered displayed read identities (`activeReadIds`) against the checkpoint's
 * recorded `panel_read_scopes`.
 */
import { useBrowserStore } from '../../stores/browserStore';
import { useDafcStore } from '../../stores/dafcStore';
import { clearLoadedReadRegions } from '../../api/loadedReadRegion';
import { hydrateServerImportResult } from '../../api/session';
import { duringSessionRestore } from '../../utils/sessionRestore';
import { adoptRestoredReadSettings, type ServerReadSettings } from '../../hooks/readSettingsJoin';
import { setPlotsTab, setWorkspace, type PlotsTab, type WorkspaceView } from '../plots/workspace';
import { duringCheckpointRestore, setWorkspaceGeneration } from './workspaceGeneration';
import {
  acknowledgeHydrationOnce,
  resetHydrationCoordinatorForTests,
  runCoordinatedWork,
  type CoordinatedHydrationOutcome,
} from './hydrationCoordinator';
import { waitForPanelsSettled } from './panelSettle';
import type { SavedPanelReadScope } from './capture';

export { acknowledgeHydrationOnce, resetHydrationCoordinatorForTests };

export interface PanelReadVerification {
  panelKey: string;
  datasetId: string;
  expectedCount: number;
  actualCount: number;
  membershipMatch: boolean;
  orderMatch: boolean;
  exactMatch: boolean;
  missingPanel?: boolean;
  missingIds: string[];
  extraIds: string[];
}

export interface CheckpointVerificationReport {
  verified: boolean;
  timedOut: boolean;
  panels: Record<string, PanelReadVerification>;
  rejectedRefills?: Record<string, string>;
  contactMapError?: string | null;
  incompleteConsensusRuns?: boolean;
  consensusRunsFailed?: string[];
  malformedFields?: string[];
}

export interface CheckpointHydrationPayload extends Record<string, unknown> {
  success?: boolean;
  workspace_generation?: number;
  read_settings?: ServerReadSettings;
  checkpoint?: { id?: string; name?: string };
  panel_read_scopes?: Record<string, SavedPanelReadScope>;
  workspace_view?: { view?: WorkspaceView; plotsTab?: PlotsTab } | null;
  op_id?: string;
}

export function verifyDisplayedReadScopes(
  scopes: Record<string, SavedPanelReadScope> | undefined,
  activeReadIds: Record<string, string[]>,
): CheckpointVerificationReport {
  const panels: Record<string, PanelReadVerification> = {};
  let allVerified = true;

  for (const [key, scope] of Object.entries(scopes ?? {})) {
    if (!scope || !Array.isArray(scope.displayed_ids)) continue;
    const expected = scope.displayed_ids;
    const actual = Array.isArray(activeReadIds?.[key]) ? activeReadIds[key] : [];
    const expectedSet = new Set(expected);
    const actualSet = new Set(actual);
    const missingIds = expected.filter(id => !actualSet.has(id));
    const extraIds = actual.filter(id => !expectedSet.has(id));
    const membershipMatch = missingIds.length === 0 && extraIds.length === 0 && expectedSet.size === actualSet.size;
    const orderMatch =
      expected.length === actual.length && expected.every((id, idx) => actual[idx] === id);
    const exactMatch = membershipMatch && orderMatch;
    if (!exactMatch) allVerified = false;
    panels[key] = {
      panelKey: key,
      datasetId: scope.dataset_id,
      expectedCount: expected.length,
      actualCount: actual.length,
      membershipMatch,
      orderMatch,
      exactMatch,
      missingIds: missingIds.slice(0, 50),
      extraIds: extraIds.slice(0, 50),
    };
  }

  return { verified: allVerified, timedOut: false, panels };
}

/**
 * Hydrate a server-committed checkpoint restore payload into the frontend store,
 * preserving global UI preferences, resetting Undo to one baseline, adopting server
 * read settings, and optionally verifying displayed read identities once settled.
 */
export async function hydrateCheckpointPayload(
  payload: CheckpointHydrationPayload,
  options: {
    verifyDisplayedReads?: boolean;
    settleTimeoutMs?: number;
  } = {},
): Promise<{ result: Record<string, unknown>; verification: CheckpointVerificationReport }> {
  const { verifyDisplayedReads = true, settleTimeoutMs = 45_000 } = options;

  return duringCheckpointRestore(() =>
    duringSessionRestore(async () => {
      clearLoadedReadRegions();
      useBrowserStore.setState({ readTrackStatus: {}, activeReadIds: {} } as any);

      const cpName = payload.checkpoint?.name ? String(payload.checkpoint.name) : 'checkpoint';
      const hydrated = await hydrateServerImportResult(payload, {
        checkpointMode: true,
        historyBaselineLabel: `Restored ${cpName}`,
      });

      if (payload.read_settings) {
        adoptRestoredReadSettings(payload.read_settings);
      }

      const wsView = (payload.workspace_view ??
        (payload.frontend as Record<string, unknown> | undefined)?.workspaceView) as
        | { view?: WorkspaceView; plotsTab?: PlotsTab }
        | undefined;
      if (wsView && typeof wsView === 'object') {
        if (wsView.plotsTab === 'plot' || wsView.plotsTab === 'gallery') {
          setPlotsTab(wsView.plotsTab);
        }
        if (wsView.view === 'browser' || wsView.view === 'plots' || wsView.view === 'hub') {
          setWorkspace(wsView.view);
        }
      }

      // Advance applied workspace generation ONLY after state hydration completed cleanly.
      if (typeof payload.workspace_generation === 'number') {
        setWorkspaceGeneration(payload.workspace_generation);
      }

      const rejectedRefills = (hydrated as { _rejectedRefills?: Record<string, string> })._rejectedRefills;
      const hasRejectedRefills = Boolean(rejectedRefills && Object.keys(rejectedRefills).length > 0);
      const malformedFields = (hydrated as { _malformedFields?: string[] })._malformedFields;
      const hasMalformedFields = Boolean(Array.isArray(malformedFields) && malformedFields.length > 0);
      const hydratedResults = (hydrated as { results?: { contact_map_error?: unknown; consensus_runs_failed?: unknown[] } })?.results;
      const payloadResults = (payload.results as { contact_map_error?: unknown; consensus_runs_failed?: unknown[] } | undefined);
      const rawFailedConsensus = Array.isArray(hydratedResults?.consensus_runs_failed)
        ? hydratedResults.consensus_runs_failed
        : (Array.isArray(payloadResults?.consensus_runs_failed) ? payloadResults.consensus_runs_failed : []);
      const consensusRunsFailed = rawFailedConsensus.map(String);
      const backendVerif = (payload.verification_backend ?? (hydrated as { verification_backend?: unknown }).verification_backend) as
        | { verified?: boolean }
        | undefined;
      const incompleteConsensusRuns = Boolean(
        payload.incomplete_consensus_runs
        || (hydrated as { incomplete_consensus_runs?: boolean }).incomplete_consensus_runs
        || consensusRunsFailed.length > 0,
      );
      const backendUnverified = Boolean(backendVerif && backendVerif.verified === false);
      const rawContactMapErr =
        (hydrated as { contact_map_error?: unknown })?.contact_map_error
        ?? hydratedResults?.contact_map_error
        ?? payloadResults?.contact_map_error;
      let contactMapError = typeof rawContactMapErr === 'string' && rawContactMapErr.trim()
        ? rawContactMapErr.trim()
        : null;
      // Explicitly verify restored contact-map file, BigBed companion, AND exact resolution together (R10-H11, R11-H13).
      const expectedCm = (payload.contact_map ?? (hydrated as { contact_map?: unknown })?.contact_map) as
        | { cool_file?: string; bigbed_file?: string | null; current_resolution?: number | null }
        | null
        | undefined;
      if (!contactMapError && expectedCm && typeof expectedCm.cool_file === 'string' && expectedCm.cool_file) {
        const dafc = useDafcStore.getState();
        const expectedBigbed = typeof expectedCm.bigbed_file === 'string' && expectedCm.bigbed_file.trim()
          ? expectedCm.bigbed_file.trim()
          : null;
        if (!dafc.dafcLoaded) {
          contactMapError = `Expected contact map ${expectedCm.cool_file} is not loaded after hydration.`;
        } else if (dafc.dafcCoolFile && dafc.dafcCoolFile !== expectedCm.cool_file) {
          contactMapError = `Contact map file mismatch: expected ${expectedCm.cool_file}, hydrated ${dafc.dafcCoolFile}.`;
        } else if (
          typeof expectedCm.current_resolution === 'number'
          && Number.isFinite(expectedCm.current_resolution)
          && dafc.dafcResolution !== expectedCm.current_resolution
        ) {
          contactMapError = `Contact map resolution mismatch: expected ${expectedCm.current_resolution}, hydrated ${dafc.dafcResolution}.`;
        } else if (expectedBigbed && (!dafc.dafcHasBigbed || (dafc.dafcBigbedFile && dafc.dafcBigbedFile !== expectedBigbed))) {
          contactMapError = `Contact map BigBed companion ${expectedBigbed} was not reconstructed.`;
        }
      }
      const scopes = (payload.panel_read_scopes && typeof payload.panel_read_scopes === 'object')
        ? payload.panel_read_scopes
        : {};
      const st = useBrowserStore.getState();
      // R18-H06: Ordinary backend hydration responses place the frontend snapshot at `payload.frontend`
      // (while test/session envelopes may place it at `payload.session.frontend` or `payload.frontend_state`).
      const rawFrontendObj = (
        (payload.frontend && typeof payload.frontend === 'object' ? payload.frontend : null)
        ?? (
          payload.session
          && typeof payload.session === 'object'
          && (payload.session as { frontend?: unknown }).frontend
          && typeof (payload.session as { frontend?: unknown }).frontend === 'object'
            ? (payload.session as { frontend: Record<string, unknown> }).frontend
            : null
        )
        ?? (
          (payload as unknown as { frontend_state?: unknown }).frontend_state
          && typeof (payload as unknown as { frontend_state?: unknown }).frontend_state === 'object'
            ? (payload as unknown as { frontend_state: Record<string, unknown> }).frontend_state
            : null
        )
      ) as Record<string, unknown> | null;
      const rawFePanels = (rawFrontendObj && Array.isArray(rawFrontendObj.panels))
        ? (rawFrontendObj.panels as Array<Record<string, unknown>>)
        : [];
      const hasDeclaredPanels = rawFePanels.length > 0;
      const seenPanelIds = new Set<string>();
      const nonDatasetPanelIds = new Set<string>();
      const seenAllStateKeys = new Set<string>();
      const panelIdToOwnSk = new Map<string, string | null>();
      const skToDeclaredPanel = new Map<string, { id: string | null; datasetId: string }>();
      const structuralPanelErrors: string[] = [];
      for (const p of rawFePanels) {
        if (!p || typeof p !== 'object') continue;
        const pid = typeof p.id === 'string' ? p.id.trim() : '';
        let ownSk: string | null = null;
        // R19-M02 / R20-M05: Apply legacy panel default ONLY when contentType is omitted; explicitly
        // reject null, false, empty/whitespace string, or non-string contentType!
        const hasExplicitContentType = Object.prototype.hasOwnProperty.call(p, 'contentType') && p.contentType !== undefined;
        if (hasExplicitContentType && (typeof p.contentType !== 'string' || !p.contentType.trim())) {
          structuralPanelErrors.push(`malformed_panel_content_type:${pid || 'panel'}`);
        }
        const effectiveContentType = !hasExplicitContentType
          ? (typeof p.datasetId === 'string' && p.datasetId.trim() ? 'dataset' : '')
          : (typeof p.contentType === 'string' ? p.contentType.trim() : '');
        if (effectiveContentType === 'dataset' && typeof p.datasetId === 'string' && p.datasetId.trim()) {
          ownSk = (typeof p.stateKey === 'string' && p.stateKey.trim()) ? p.stateKey.trim() : p.datasetId.trim();
          if (seenAllStateKeys.has(ownSk)) {
            structuralPanelErrors.push(`duplicate_panel_state_key:${ownSk}`);
          } else {
            seenAllStateKeys.add(ownSk);
            skToDeclaredPanel.set(ownSk, { id: pid || null, datasetId: p.datasetId.trim() });
          }
        } else if (pid) {
          nonDatasetPanelIds.add(pid);
        }
        if (pid) {
          if (seenPanelIds.has(pid)) {
            structuralPanelErrors.push(`duplicate_panel_id:${pid}`);
          } else {
            seenPanelIds.add(pid);
            panelIdToOwnSk.set(pid, ownSk);
          }
        }
      }
      // R16-H10: Detect cross-namespace panel.id vs another panel's stateKey collisions
      // and conflicting embedded panel_id / dataset_id values in panel_read_scopes!
      for (const [pid, ownSk] of panelIdToOwnSk.entries()) {
        if (seenAllStateKeys.has(pid) && pid !== ownSk) {
          structuralPanelErrors.push(`ambiguous_panel_id_state_key:${pid}`);
        }
      }
      const seenScopePids = new Map<string, string>();
      for (const [skey, sc] of Object.entries(scopes)) {
        if (!sc || typeof sc !== 'object') continue;
        const scPid = typeof sc.panel_id === 'string' && sc.panel_id.trim() ? sc.panel_id.trim() : null;
        if (scPid) {
          const prevOwner = seenScopePids.get(scPid);
          if (prevOwner && prevOwner !== skey) {
            structuralPanelErrors.push(`duplicate_scope_panel_id:${scPid}`);
          } else {
            seenScopePids.set(scPid, skey);
          }
          if (nonDatasetPanelIds.has(scPid)) {
            structuralPanelErrors.push(`non_dataset_scope_panel_id:${scPid}`);
          }
        }
        const decl = skToDeclaredPanel.get(skey);
        if (hasDeclaredPanels && !decl) {
          // R17-H09 / R18-H06: Reject undeclared/orphan scope keys whenever ANY panel declarations
          // exist (including plot-only panel lists with zero dataset panels!).
          structuralPanelErrors.push(`undeclared_scope_key:${skey}`);
        } else if (decl) {
          if (sc.dataset_id && sc.dataset_id !== decl.datasetId) {
            structuralPanelErrors.push(`conflicting_scope_dataset_id:${skey}`);
          }
          if (scPid && decl.id && scPid !== decl.id) {
            structuralPanelErrors.push(`conflicting_scope_panel_id:${skey}`);
          }
        }
      }
      for (const [scPid, ownerSk] of seenScopePids.entries()) {
        if (Object.prototype.hasOwnProperty.call(scopes, scPid) && scPid !== ownerSk) {
          structuralPanelErrors.push(`ambiguous_scope_identifier:${scPid}`);
        }
      }
      const rawFullViewId = rawFrontendObj?.fullViewPanelId;
      const effectiveFullViewId = st.fullViewPanelId || (typeof rawFullViewId === 'string' ? rawFullViewId : null);
      const danglingFullView = Boolean(
        effectiveFullViewId
        && !st.panels.some(p => p.id === effectiveFullViewId)
        && !seenPanelIds.has(effectiveFullViewId),
      );
      if (danglingFullView) {
        structuralPanelErrors.push(`dangling_fullViewPanelId:${effectiveFullViewId}`);
      }
      const allMalformedFields = [...(malformedFields ?? []), ...structuralPanelErrors];
      const hasAnyMalformed = allMalformedFields.length > 0;
      const visibleDatasetPanels = st.panels.filter(
        p => p.contentType === 'dataset' && Boolean(p.datasetId) && !p.collapsed && (!st.fullViewPanelId || p.id === st.fullViewPanelId),
      );
      const scopeEntries = Object.entries(scopes);
      // NEVER treat missing or empty panel_read_scopes as verified=true when visible dataset
      // panels exist and display verification was requested, OR when consensus/refill/backend
      // verification failed or structural panel checks failed (R12-H04, R14-M03, R15-H05)!
      if (!verifyDisplayedReads || (visibleDatasetPanels.length === 0 && scopeEntries.length === 0) || structuralPanelErrors.length > 0) {
        const structuralPanels: Record<string, PanelReadVerification> = {};
        if (structuralPanelErrors.length > 0) {
          for (const [key, sc] of scopeEntries) {
            if (!sc) continue;
            const panel = st.panels.find(p => p.contentType === 'dataset' && (p.stateKey ?? p.datasetId) === key);
            if (!panel) {
              const expected = Array.isArray(sc.displayed_ids) ? sc.displayed_ids : [];
              structuralPanels[key] = {
                panelKey: key,
                datasetId: sc.dataset_id ?? key,
                expectedCount: expected.length,
                actualCount: 0,
                membershipMatch: false,
                orderMatch: false,
                exactMatch: false,
                missingPanel: true,
                missingIds: expected.slice(0, 50),
                extraIds: [],
              };
            }
          }
        }
        return {
          result: hydrated,
          verification: {
            verified:
              !hasRejectedRefills
              && !hasAnyMalformed
              && !contactMapError
              && !incompleteConsensusRuns
              && !backendUnverified
              && !danglingFullView,
            timedOut: false,
            panels: structuralPanels,
            ...(hasRejectedRefills ? { rejectedRefills } : {}),
            ...(hasAnyMalformed ? { malformedFields: allMalformedFields } : {}),
            ...(contactMapError ? { contactMapError } : {}),
            ...(incompleteConsensusRuns ? { incompleteConsensusRuns: true, consensusRunsFailed } : {}),
          },
        };
      }

      // Derive required visible panel keys centrally from BOTH reconstructed visible panels
      // AND declared scopes so omitted visible panels, duplicate stateKeys, or dangling
      // fullViewPanelId NEVER escape verification (R10-H09, R11-H06, R15-H05)!
      const missingPanelKeys: string[] = [];
      const unsettledScopeKeys: string[] = [];
      const omittedVisibleKeys: string[] = [];
      const duplicateStateKeys: string[] = [];
      const targetKeys: string[] = [];
      const seenKeys = new Set<string>();
      for (const panel of visibleDatasetPanels) {
        const pkey = panel.stateKey ?? panel.datasetId!;
        if (seenKeys.has(pkey)) {
          duplicateStateKeys.push(pkey);
          continue;
        }
        seenKeys.add(pkey);
        const sc = scopes[pkey];
        if (!sc) {
          omittedVisibleKeys.push(pkey);
        } else if (!Array.isArray(sc.displayed_ids)) {
          unsettledScopeKeys.push(pkey);
        } else {
          targetKeys.push(pkey);
        }
      }
      for (const [key, sc] of Object.entries(scopes)) {
        if (!sc || seenKeys.has(key)) continue;
        const panel = st.panels.find(p => p.contentType === 'dataset' && (p.stateKey ?? p.datasetId) === key);
        if (!Array.isArray(sc.displayed_ids)) {
          if (!panel || (!panel.collapsed && (!st.fullViewPanelId || panel.id === st.fullViewPanelId))) {
            unsettledScopeKeys.push(key);
          }
          continue;
        }
        if (!panel) {
          missingPanelKeys.push(key);
        } else if (!panel.collapsed && (!st.fullViewPanelId || panel.id === st.fullViewPanelId)) {
          targetKeys.push(key);
        }
      }

      const settled = await waitForPanelsSettled(targetKeys, settleTimeoutMs, {
        requireMountedInStore: true,
      });
      const filteredScopes = Object.fromEntries(
        targetKeys.map(k => [k, scopes[k]]),
      ) as Record<string, SavedPanelReadScope>;
      const verification = verifyDisplayedReadScopes(filteredScopes, useBrowserStore.getState().activeReadIds);
      for (const key of omittedVisibleKeys) {
        const panel = visibleDatasetPanels.find(p => (p.stateKey ?? p.datasetId) === key);
        verification.panels[key] = {
          panelKey: key,
          datasetId: panel?.datasetId ?? key,
          expectedCount: 0,
          actualCount: (useBrowserStore.getState().activeReadIds?.[key] ?? []).length,
          membershipMatch: false,
          orderMatch: false,
          exactMatch: false,
          missingIds: [],
          extraIds: [],
        };
        verification.verified = false;
      }
      for (const key of unsettledScopeKeys) {
        const sc = scopes[key];
        verification.panels[key] = {
          panelKey: key,
          datasetId: sc?.dataset_id ?? key,
          expectedCount: 0,
          actualCount: (useBrowserStore.getState().activeReadIds?.[key] ?? []).length,
          membershipMatch: false,
          orderMatch: false,
          exactMatch: false,
          missingIds: [],
          extraIds: [],
        };
        verification.verified = false;
      }
      for (const key of missingPanelKeys) {
        const sc = scopes[key];
        const expected = Array.isArray(sc?.displayed_ids) ? sc.displayed_ids : [];
        verification.panels[key] = {
          panelKey: key,
          datasetId: sc?.dataset_id ?? key,
          expectedCount: expected.length,
          actualCount: 0,
          membershipMatch: false,
          orderMatch: false,
          exactMatch: false,
          missingPanel: true,
          missingIds: expected.slice(0, 50),
          extraIds: [],
        };
        verification.verified = false;
      }
      if (hasRejectedRefills) {
        verification.rejectedRefills = rejectedRefills;
        verification.verified = false;
      }
      if (hasMalformedFields) {
        verification.malformedFields = malformedFields;
        verification.verified = false;
      }
      if (contactMapError) {
        verification.contactMapError = contactMapError;
        verification.verified = false;
      }
      if (incompleteConsensusRuns) {
        verification.incompleteConsensusRuns = true;
        verification.consensusRunsFailed = consensusRunsFailed;
        verification.verified = false;
      }
      if (duplicateStateKeys.length > 0 || danglingFullView) {
        verification.verified = false;
      }
      if (backendUnverified) {
        verification.verified = false;
      }
      verification.timedOut = !settled;
      if (!settled) verification.verified = false;
      return { result: hydrated, verification };
    }),
  );
}

// ---------------------------------------------------------------------------
// Single-flight hydration coordinator (prevents duplicate hydration / double Undo reset)
// ---------------------------------------------------------------------------

export type HydrationOutcome = CoordinatedHydrationOutcome<CheckpointVerificationReport, CheckpointHydrationPayload>;

/**
 * Deduplicate hydration per workspace generation across direct restores, session imports,
 * heartbeat generation advances, pending hydrate ops, and BroadcastChannel notifications.
 * Guarantees at most one hydration pass and one fresh Undo baseline per server generation.
 */
export async function runCoordinatedHydration(
  targetGeneration: number | null,
  loadPayload: () => Promise<CheckpointHydrationPayload>,
  options: {
    verifyDisplayedReads?: boolean;
    settleTimeoutMs?: number;
  } = {},
): Promise<HydrationOutcome> {
  return runCoordinatedWork<CheckpointVerificationReport, CheckpointHydrationPayload>(
    targetGeneration,
    loadPayload,
    payload => hydrateCheckpointPayload(payload, options),
    { verified: false, timedOut: false, panels: {} },
  );
}
