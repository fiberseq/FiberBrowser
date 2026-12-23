/**
 * Round 19 frontend regressions:
 * - R19-H07: Shared parity fixture negative cases including empty-string panel labelSpace
 *            and missing clusterModelSignature (even with optional identity fields removed).
 * - R19-M02: Legacy dataset panels (omitted contentType with valid datasetId) pass
 *            hydrateCheckpointPayload structural verification while explicit plot panels
 *            are still rejected with non_dataset_scope_panel_id.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import parityFixture from '../../../../../tests/fixtures/refill_policy_parity.json';
import { useBrowserStore } from '../../stores/browserStore';
import { migrateColormap } from '../../stores/utils';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { resetWorkspaceGenerationForTests } from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './hydrationCoordinator';
import { hydrateCheckpointPayload } from './restore';
import { restoreSavedClusterRefills } from './refillPersistence';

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

describe('Checkpoints Phase 2 Round 19 frontend regressions', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    resetStores();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('R19-H07: empty panel labelSpace and missing model signature without optional fields fail parity consistently', () => {
    const byName = Object.fromEntries(parityFixture.cases.map(c => [c.name, c]));
    const targetNames = [
      'empty_panel_label_space_mismatch',
      'missing_model_signature_without_optional_refill_fields',
    ];
    for (const name of targetNames) {
      const neg = parityFixture.negative_cases.find(n => n.name === name);
      expect(neg, `missing fixture case ${name}`).toBeDefined();
      const base = byName[neg!.baseCase];
      const fe: Record<string, unknown> = {
        ...(base.frontend as Record<string, unknown>),
        ...(neg!.frontendPatch as Record<string, unknown>),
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
        ...(neg!.refillPatch as Record<string, unknown>),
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
      expect(res.restoredKeys, name).toEqual([]);
      expect(res.rejectedKeys[base.stateKey], name).toBe('panel_not_refill_eligible');
    }
  });

  it('R19-M02: legacy dataset panel with omitted contentType passes verification while explicit plot panel is refused', async () => {
    const legacyPayload = {
      checkpoint: { id: 'cp-r19-legacy', name: 'LegacyPanel' },
      workspace_generation: 2,
      checkpoint_revision: 2,
      datasets: [{ id: 'demo', label: 'Demo', paths: ['/tmp/demo.bam'], color: '#3b82f6', data_type: 'bam' }],
      read_settings: { revision: 1, quality_filters: { filters: [] }, legacy_layer_inference: {}, read_end_footprints: {} },
      frontend: {
        chrom: 'chr19',
        start: 1000,
        end: 5000,
        // Legacy panel omits contentType while specifying id, datasetId, and stateKey!
        panels: [{ id: 'p-legacy', datasetId: 'demo', stateKey: 'demo' }],
      },
      panel_read_scopes: {
        demo: { dataset_id: 'demo', panel_id: 'p-legacy', displayed_ids: ['r1'] },
      },
    };
    const resLegacy = await hydrateCheckpointPayload(legacyPayload as never, { verifyDisplayedReads: false });
    expect(resLegacy.verification.verified).toBe(true);
    expect(resLegacy.verification.malformedFields).toBeUndefined();

    // Explicit non-dataset panel MUST still fail structural verification!
    const plotPayload = {
      ...legacyPayload,
      checkpoint: { id: 'cp-r19-plot', name: 'ExplicitPlot' },
      workspace_generation: 3,
      checkpoint_revision: 3,
      frontend: {
        chrom: 'chr19',
        start: 1000,
        end: 5000,
        panels: [{ id: 'p-plot', contentType: 'plot', datasetId: 'demo', stateKey: 'demo' }],
      },
      panel_read_scopes: {
        demo: { dataset_id: 'demo', panel_id: 'p-plot', displayed_ids: ['r1'] },
      },
    };
    const resPlot = await hydrateCheckpointPayload(plotPayload as never, { verifyDisplayedReads: false });
    expect(resPlot.verification.verified).toBe(false);
    expect(resPlot.verification.malformedFields).toContain('non_dataset_scope_panel_id:p-plot');
    expect(resPlot.verification.malformedFields).toContain('undeclared_scope_key:demo');
  });
});
