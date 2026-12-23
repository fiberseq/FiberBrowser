/**
 * Round 17 frontend regressions:
 * - R17-H05: serializeClusterRefills emits canonical key-sorted clusterFeatureRulesJson, and
 *            restoreSavedClusterRefills accepts alphabetically reordered clusterFeatureRules
 *            (simulating Python canonical sort_keys=True checkpoint persistence) with empty refill cohort.
 * - R17-H09: hydrateCheckpointPayload refuses undeclared/orphan scope keys impersonating a declared panel.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import parityFixture from '../../../../../tests/fixtures/refill_policy_parity.json';
import { useBrowserStore } from '../../stores/browserStore';
import { migrateColormap } from '../../stores/utils';
import { useConfirmedQualityFilters, shownQualityKey } from '../../hooks/useQualityFilterSync';
import { readPolicyKeyOf } from '../../utils/readPolicyKey';
import { scopeDigestOf, type HiddenReads } from '../../utils/panelDisplayScope';
import { resetWorkspaceGenerationForTests } from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './hydrationCoordinator';
import { hydrateCheckpointPayload } from './restore';
import { computeClusterModelDigest, restoreSavedClusterRefills, serializeClusterRefills } from './refillPersistence';
import { refillRequestKey, refillScope } from '../clusterRefill/useClusterRefill';

function resetStores() {
  resetWorkspaceGenerationForTests();
  resetHydrationCoordinatorForTests();
  useConfirmedQualityFilters.setState({ revision: 0, key: null, pending: 0, failed: null });
  useBrowserStore.setState({
    datasets: [{ id: 'demo', label: 'Demo', color: '#3b82f6' }],
    panels: [
      { id: 'panel-1', contentType: 'dataset', datasetId: 'demo', stateKey: 'demo' },
    ],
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

describe('Checkpoints Phase 2 Round 17 frontend regressions', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    resetStores();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('R17-H05: canonical clusterFeatureRulesJson survives sort_keys=True persistence with empty refill cohort', () => {
    const jsOrderRule = {
      id: 'rule-1',
      name: 'Wide footprint',
      autoName: false,
      enabled: true,
      layer: 'nuc',
      minWidth: 120,
      maxWidth: 220,
      color: '#3b82f6',
    };
    const baseFit = { r_fit_1: 0, r_fit_2: 1 };
    const writtenEmpty: Record<string, number> = {};

    useBrowserStore.setState({
      clusterRefill: true,
      clusterRefillMaxDistance: 0.5,
      clusterAssignments: { demo: baseFit },
      clusterFocus: { demo: new Set([0]) },
      clusterPatterns: { 0: [1, 0], 1: [0, 1] },
      clusterPeakRegions: [{ chrom: 'chr19', start: 1100, end: 1300 }],
      clusterModelSignature: 'sig-r17',
      clusterModelLabelSpace: 'default',
      clusterLabelSpace: { demo: 'default' },
      clusterFeatureRules: [jsOrderRule],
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

    const serialized = serializeClusterRefills(useBrowserStore.getState(), {});
    expect(serialized).toBeDefined();
    expect(serialized!.demo.workingReadIds).toEqual([]);
    // Serialized clusterFeatureRulesJson MUST use canonical sorted key order (autoName before id)
    expect(serialized!.demo.clusterFeatureRulesJson.startsWith('[{"autoName":')).toBe(true);

    // Simulate backend canonical persistence reordering rule keys alphabetically AND also test
    // restoring a legacy non-canonical JSON string against alphabetically ordered rules!
    const sortedRule = Object.fromEntries(
      Object.keys(jsOrderRule).sort().map(k => [k, (jsOrderRule as Record<string, unknown>)[k]]),
    );
    useBrowserStore.setState({
      clusterAssignments: { demo: { ...baseFit } },
      clusterRefillInfo: {},
      clusterFeatureRules: [sortedRule],
    } as never);

    const restoredCanon = restoreSavedClusterRefills(
      serialized,
      useBrowserStore.getState(),
      {},
      { revision: 1, ready: true },
    );
    expect(restoredCanon.rejectedKeys).toEqual({});
    expect(restoredCanon.restoredKeys).toEqual(['demo']);

    // Legacy insertion-order rules JSON string MUST also restore cleanly against sorted rules!
    const legacySerialized = {
      demo: {
        ...serialized!.demo,
        clusterFeatureRulesJson: JSON.stringify([jsOrderRule]),
      },
    };
    const restoredLegacy = restoreSavedClusterRefills(
      legacySerialized,
      useBrowserStore.getState(),
      {},
      { revision: 1, ready: true },
    );
    expect(restoredLegacy.rejectedKeys).toEqual({});
    expect(restoredLegacy.restoredKeys).toEqual(['demo']);
  });

  it('R17-H09: hydrateCheckpointPayload refuses undeclared/orphan scope key impersonating a declared panel', async () => {
    const payload = {
      checkpoint: { id: 'cp-r17-h09', name: 'Ghost' },
      workspace_generation: 2,
      checkpoint_revision: 2,
      read_settings: { revision: 1, quality_filters: { filters: [] }, legacy_layer_inference: {}, read_end_footprints: {} },
      frontend_state: {
        chrom: 'chr19',
        start: 1000,
        end: 5000,
        panels: [
          { id: 'p1', contentType: 'dataset', datasetId: 'd1', stateKey: 'd1', collapsed: true },
          { id: 'p2', contentType: 'dataset', datasetId: 'd2', stateKey: 'd2', collapsed: false },
        ],
      },
      session: {
        version: '2.0',
        viewport: { chrom: 'chr19', start: 1000, end: 5000 },
        datasets: [
          { id: 'd1', label: 'D1', paths: ['/tmp/d1.bam'] },
          { id: 'd2', label: 'D2', paths: ['/tmp/d2.bam'] },
        ],
        frontend: {
          panels: [
            { id: 'p1', contentType: 'dataset', datasetId: 'd1', stateKey: 'd1', collapsed: true },
            { id: 'p2', contentType: 'dataset', datasetId: 'd2', stateKey: 'd2', collapsed: false },
          ],
        },
      },
      panel_read_scopes: {
        d2: { dataset_id: 'd2', panel_id: 'p2', displayed_ids: ['r1'] },
        ghost: { dataset_id: 'd2', panel_id: 'p1', displayed_ids: ['r1'] },
      },
    };

    const res = await hydrateCheckpointPayload(payload as never, { verifyDisplayedReads: true });
    expect(res.verification.verified).toBe(false);
    expect(res.verification.malformedFields).toContain('undeclared_scope_key:ghost');
  });

  it('R17-H05/H06: shared Python/TypeScript refill parity fixture matches byte-for-byte', () => {
    for (const tc of parityFixture.cases) {
      const fe = tc.frontend as Record<string, unknown>;
      const filteredReadIds: Record<string, Set<string>> = {};
      if (fe.filteredReadIds && typeof fe.filteredReadIds === 'object') {
        for (const [k, arr] of Object.entries(fe.filteredReadIds as Record<string, string[]>)) {
          filteredReadIds[k] = new Set(arr);
        }
      }
      const hidden: HiddenReads = {};
      if (fe.excludedReadIds && typeof fe.excludedReadIds === 'object') {
        for (const [k, arr] of Object.entries(fe.excludedReadIds as Record<string, string[]>)) {
          hidden[k] = new Set(arr);
        }
      }
      const clusterFocus: Record<string, Set<number>> = {};
      if (fe.clusterFocus && typeof fe.clusterFocus === 'object') {
        for (const [k, arr] of Object.entries(fe.clusterFocus as Record<string, number[]>)) {
          clusterFocus[k] = new Set(arr);
        }
      }
      const baseFit = ((fe.clusterAssignments as Record<string, Record<string, number>>)[tc.stateKey]) ?? {};
      const writtenEmpty: Record<string, number> = {};
      useBrowserStore.setState({
        datasets: [{ id: tc.datasetId, label: tc.datasetId, color: '#3b82f6', signal_tags: tc.datasetsHaveSignalTags }],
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
        filteredReadIds,
        jupyterReadFilter: (fe.jupyterReadFilter as Record<string, string[]>) ?? {},
        clusterRefill: true,
        clusterRefillMaxDistance: 0.5,
        clusterAssignments: { [tc.stateKey]: baseFit },
        clusterFocus,
        clusterPatterns: fe.clusterPatterns,
        clusterCentroids: {},
        clusterPeakRegions: fe.clusterPeakRegions,
        clusterModelSignature: fe.clusterModelSignature,
        clusterModelLabelSpace: fe.clusterModelLabelSpace,
        clusterLabelSpace: fe.clusterLabelSpace,
        clusterMetricCohort: fe.clusterMetricCohort ?? {},
        clusterFeatureRules: fe.clusterFeatureRules,
        clusterRefillInfo: {},
      } as never);

      const s0 = useBrowserStore.getState();
      expect(computeClusterModelDigest(s0), `${tc.name}:modelDigest`).toBe(tc.expected.modelDigest);
      expect(scopeDigestOf(refillScope(s0, tc.stateKey, hidden)), `${tc.name}:scopeDigest`).toBe(tc.expected.scopeDigest);
      expect(readPolicyKeyOf(s0 as never), `${tc.name}:readPolicyKey`).toBe(tc.expected.readPolicyKey);
      expect(shownQualityKey(s0), `${tc.name}:qualityFiltersKey`).toBe(tc.expected.qualityFiltersKey);

      const qk = shownQualityKey(s0);
      useConfirmedQualityFilters.setState({ revision: 1, key: qk, pending: 0, failed: null });
      const reqKey = refillRequestKey(s0, tc.stateKey, hidden, { revision: 1, ready: true });
      expect(reqKey, `${tc.name}:reqKey`).toBeTruthy();

      useBrowserStore.setState({
        clusterAssignments: { [tc.stateKey]: writtenEmpty },
        clusterRefillInfo: {
          [tc.stateKey]: {
            base: baseFit,
            written: writtenEmpty,
            requestKey: reqKey!,
            qualityKey: qk,
            counts: {},
            total: 0,
            added: 0,
            labelSpace: String(fe.clusterModelLabelSpace ?? 'default'),
          },
        },
      } as never);

      const serialized = serializeClusterRefills(useBrowserStore.getState(), hidden);
      expect(serialized?.[tc.stateKey]?.clusterFeatureRulesJson, `${tc.name}:clusterFeatureRulesJson`).toBe(
        tc.expected.clusterFeatureRulesJson,
      );
      expect(serialized?.[tc.stateKey]?.scopeDigest, `${tc.name}:serialized.scopeDigest`).toBe(tc.expected.scopeDigest);
      expect(serialized?.[tc.stateKey]?.readPolicyKey, `${tc.name}:serialized.readPolicyKey`).toBe(tc.expected.readPolicyKey);
      expect(serialized?.[tc.stateKey]?.qualityFiltersKey, `${tc.name}:serialized.qualityFiltersKey`).toBe(tc.expected.qualityFiltersKey);
      expect(serialized?.[tc.stateKey]?.modelDigest, `${tc.name}:serialized.modelDigest`).toBe(tc.expected.modelDigest);
    }
  });
});
