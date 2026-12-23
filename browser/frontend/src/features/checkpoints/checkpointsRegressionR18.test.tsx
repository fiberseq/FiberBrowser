/**
 * Round 18 frontend regressions:
 * - R18-H04: Shared parity fixture negative cases (panel labelSpace mismatch & fractional viewport) rejected consistently.
 * - R18-H06: hydrateCheckpointPayload validates `payload.frontend` (ordinary backend hydration response shape),
 *            rejects orphan scopes on plot-only panel lists, and fails verification even when verifyDisplayedReads=false.
 * - R18-M03: normalizeAnalysisRuleScope & normalizeClusterFeatureRules are strictly idempotent so named layer rules
 *            without explicit scope produce identical clusterFeatureRules and savedClusterRefills.clusterFeatureRulesJson.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import parityFixture from '../../../../../tests/fixtures/refill_policy_parity.json';
import { useBrowserStore } from '../../stores/browserStore';
import { migrateColormap, normalizeClusterFeatureRules } from '../../stores/utils';
import { serializeState } from '../../stores/historySlice';
import { normalizeAnalysisRuleScope } from '../../utils/analysisRules';
import { useConfirmedQualityFilters, shownQualityKey } from '../../hooks/useQualityFilterSync';
import { resetWorkspaceGenerationForTests } from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './hydrationCoordinator';
import { hydrateCheckpointPayload } from './restore';
import { restoreSavedClusterRefills, serializeClusterRefills } from './refillPersistence';
import { refillRequestKey } from '../clusterRefill/useClusterRefill';

function resetStores() {
  resetWorkspaceGenerationForTests();
  resetHydrationCoordinatorForTests();
  useConfirmedQualityFilters.setState({ revision: 0, key: null, pending: 0, failed: null });
  useBrowserStore.setState({
    datasets: [{ id: 'demo', label: 'Demo', color: '#3b82f6' }],
    panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'demo', stateKey: 'demo' }],
    chrom: 'chr19',
    start: 1000,
    end: 5000,
    clusterAssignments: {},
    clusterFocus: {},
    clusterRefill: false,
    clusterRefillInfo: {},
    clusterPatterns: {},
    clusterCentroids: {},
    clusterPeakRegions: [],
    clusterModelSignature: null,
    clusterModelFitKeys: null,
    clusterModelLabelSpace: null,
    clusterLabelSpace: {},
    clusterFeatureRules: [],
    clusterRefillMaxDistance: 0.5,
    readTrackStatus: {},
    activeReadIds: {},
    modificationOverlays: {},
    error: null,
  } as never);
}

describe('Checkpoints Phase 2 Round 18 frontend regressions', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    resetStores();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('R18-H04: shared parity fixture negative cases are rejected in TypeScript with exact expected reasons', () => {
    const byName = Object.fromEntries(parityFixture.cases.map(c => [c.name, c]));
    for (const neg of parityFixture.negative_cases) {
      const base = byName[neg.baseCase];
      const fe: Record<string, unknown> = {
        ...(base.frontend as Record<string, unknown>),
        ...(neg.frontendPatch as Record<string, unknown>),
      };
      for (const dk of ((neg as { frontendDeleteKeys?: string[] }).frontendDeleteKeys ?? [])) {
        delete fe[dk];
      }
      const clusterFocus: Record<string, Set<number>> = {};
      for (const [k, arr] of Object.entries(fe.clusterFocus as Record<string, number[]>)) {
        clusterFocus[k] = new Set(arr);
      }
      const baseFit = (fe.clusterAssignments as Record<string, Record<string, number>>)[base.stateKey];
      useBrowserStore.setState({
        datasets: [{ id: base.datasetId, label: base.datasetId, color: '#3b82f6', signal_tags: base.datasetsHaveSignalTags }],
        panels: fe.panels,
        chrom: fe.chrom,
        start: fe.start,
        end: fe.end,
        activeColormap: migrateColormap(fe.activeColormap as never),
        minFootprints: fe.minFootprints,
        minFpQuality: fe.minFpQuality,
        spanningOnly: fe.spanningOnly,
        showDuplicateReads: fe.showDuplicateReads,
        showQcFailReads: fe.showQcFailReads,
        hideTerminalGaps: fe.hideTerminalGaps,
        terminalGapThreshold: fe.terminalGapThreshold,
        signalFilters: fe.signalFilters,
        clusterRefill: true,
        clusterRefillMaxDistance: 0.5,
        clusterAssignments: { [base.stateKey]: baseFit },
        clusterFocus,
        clusterPatterns: fe.clusterPatterns,
        clusterCentroids: {},
        clusterPeakRegions: fe.clusterPeakRegions,
        clusterModelSignature: fe.clusterModelSignature ?? null,
        clusterModelLabelSpace: fe.clusterModelLabelSpace,
        clusterLabelSpace: fe.clusterLabelSpace,
        clusterFeatureRules: fe.clusterFeatureRules,
        clusterRefillInfo: {},
      } as never);

      const savedRefill: Record<string, unknown> = {
        stateKey: base.stateKey,
        datasetId: base.datasetId,
        chrom: fe.chrom,
        start: fe.start,
        end: fe.end,
        modelDigest: base.expected.modelDigest,
        scopeDigest: base.expected.scopeDigest,
        readPolicyKey: base.expected.readPolicyKey,
        qualityFiltersKey: base.expected.qualityFiltersKey,
        clusterFeatureRulesJson: base.expected.clusterFeatureRulesJson,
        maxDistance: 0.5,
        workingReadIds: [],
        addedAssignments: {},
        counts: {},
        total: 0,
        added: 0,
        ...(neg.refillPatch as Record<string, unknown>),
      };
      for (const dk of ((neg as { refillDeleteKeys?: string[] }).refillDeleteKeys ?? [])) {
        delete savedRefill[dk];
      }
      const res = restoreSavedClusterRefills(
        { [base.stateKey]: savedRefill },
        useBrowserStore.getState(),
        {},
        { revision: 1, ready: true },
      );
      expect(res.restoredKeys, neg.name).toEqual([]);
      expect(res.rejectedKeys[base.stateKey], neg.name).toBe(neg.expectedFrontendReason);
    }
  });

  it('R18-H06: hydrateCheckpointPayload rejects orphan scopes in ordinary payload.frontend even when verifyDisplayedReads=false', async () => {
    // Ordinary backend hydration response puts frontend snapshot at `payload.frontend` (not `payload.session.frontend`)
    const ordinaryPayload = {
      checkpoint: { id: 'cp-r18-h06', name: 'OrdinaryHydrate' },
      workspace_generation: 2,
      checkpoint_revision: 2,
      read_settings: { revision: 1, quality_filters: { filters: [] }, legacy_layer_inference: {}, read_end_footprints: {} },
      frontend: {
        chrom: 'chr19',
        start: 1000,
        end: 5000,
        panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'demo', stateKey: 'demo' }],
      },
      panel_read_scopes: {
        demo: { dataset_id: 'demo', panel_id: 'p1', displayed_ids: ['r1'] },
        ghost: { dataset_id: 'demo', panel_id: 'p1', displayed_ids: ['r1'] },
      },
    };
    const res1 = await hydrateCheckpointPayload(ordinaryPayload as never, { verifyDisplayedReads: false });
    expect(res1.verification.verified).toBe(false);
    expect(res1.verification.malformedFields).toContain('undeclared_scope_key:ghost');

    // Plot-only declared panels with an orphan ghost scope claiming plot-1
    const plotOnlyPayload = {
      checkpoint: { id: 'cp-r18-h06-plot', name: 'PlotOnly' },
      workspace_generation: 3,
      checkpoint_revision: 3,
      read_settings: { revision: 1, quality_filters: { filters: [] }, legacy_layer_inference: {}, read_end_footprints: {} },
      frontend: {
        chrom: 'chr19',
        start: 1000,
        end: 5000,
        panels: [{ id: 'plot-1', contentType: 'plot' }],
      },
      panel_read_scopes: {
        ghost: { dataset_id: 'demo', panel_id: 'plot-1', displayed_ids: ['r1'] },
      },
    };
    const res2 = await hydrateCheckpointPayload(plotOnlyPayload as never, { verifyDisplayedReads: false });
    expect(res2.verification.verified).toBe(false);
    expect(res2.verification.malformedFields).toContain('undeclared_scope_key:ghost');
    expect(res2.verification.malformedFields).toContain('non_dataset_scope_panel_id:plot-1');
  });

  it('R18-M03: feature-rule normalization is idempotent and matches serialized refill rules JSON', () => {
    const once = normalizeAnalysisRuleScope(undefined);
    const twice = normalizeAnalysisRuleScope(once);
    expect(twice).toEqual(once);

    const rawRuleNoScope = {
      id: 'rule-noscope',
      name: 'Named layer rule',
      enabled: true,
      terms: [{ id: 't1', source: 'layer', layer: 'nuc', op: 'exists' }],
    };
    const norm1 = normalizeClusterFeatureRules([rawRuleNoScope]);
    const norm2 = normalizeClusterFeatureRules(norm1);
    expect(norm2).toEqual(norm1);

    const baseFit = { r1: 0, r2: 1 };
    const writtenEmpty: Record<string, number> = {};
    useBrowserStore.setState({
      clusterRefill: true,
      clusterRefillMaxDistance: 0.5,
      clusterAssignments: { demo: baseFit },
      clusterFocus: { demo: new Set([0]) },
      clusterPatterns: { 0: [1, 0], 1: [0, 1] },
      clusterPeakRegions: [{ chrom: 'chr19', start: 1100, end: 1300 }],
      clusterModelSignature: 'sig-m03',
      clusterModelLabelSpace: 'default',
      clusterLabelSpace: { demo: 'default' },
      // Deliberately put the pass-1 normalized rule in store (simulating editor creation!)
      clusterFeatureRules: norm1,
    } as never);

    const s0 = useBrowserStore.getState();
    const qk = shownQualityKey(s0);
    useConfirmedQualityFilters.setState({ revision: 1, key: qk, pending: 0, failed: null });
    const reqKey = refillRequestKey(s0, 'demo', {}, { revision: 1, ready: true });
    expect(reqKey).toBeTruthy();

    useBrowserStore.setState({
      clusterAssignments: { demo: writtenEmpty },
      clusterRefillInfo: {
        demo: {
          base: baseFit,
          written: writtenEmpty,
          requestKey: reqKey!,
          qualityKey: qk,
          counts: {},
          total: 0,
          added: 0,
          labelSpace: 'default',
        },
      },
    } as never);

    const sLive = useBrowserStore.getState();
    const serializedFrontend = serializeState(sLive);
    const serializedRefills = serializeClusterRefills(sLive, {});
    expect(serializedRefills?.demo).toBeDefined();

    // Parsed saved refill rules JSON MUST deeply equal serializedFrontend.clusterFeatureRules!
    expect(JSON.parse(serializedRefills!.demo.clusterFeatureRulesJson)).toEqual(serializedFrontend.clusterFeatureRules);
  });
});
