import fs from 'node:fs';
import path from 'node:path';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { migrateColormap } from '../../stores/utils';
import { applyImportedState } from '../../api/session';
import {
  computeClusterModelDigest,
  restoreSavedClusterRefills,
  serializeClusterRefills,
} from './refillPersistence';
import { hydrateCheckpointPayload } from './restore';
import { resetWorkspaceGenerationForTests } from './workspaceGeneration';
import { resetHydrationCoordinatorForTests } from './hydrationCoordinator';
import { readPolicyKeyOf } from '../../utils/readPolicyKey';
import { shownQualityKey, useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { scopeDigestOf, type HiddenReads } from '../../utils/panelDisplayScope';
import { refillRequestKey, refillScope } from '../clusterRefill/useClusterRefill';

const FIXTURE_PATH = path.resolve(
  __dirname,
  '../../../../../tests/fixtures/refill_policy_parity.json',
);

describe('Round 20 Checkpoints Regressions (R20-M04, R20-M05)', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    resetWorkspaceGenerationForTests();
    resetHydrationCoordinatorForTests();
  });

  it('R20-M04: TypeScript refill digests match Python fixture on small-exponent floats (1e-6, 1e-7) and non-BMP chars', () => {
    const fixture = JSON.parse(fs.readFileSync(FIXTURE_PATH, 'utf-8'));
    const special = fixture.cases.find(
      (c: { name: string }) => c.name === 'small_exponent_and_non_bmp_parity',
    );
    expect(special).toBeDefined();

    const fe = special.frontend;
    const filteredReadIds: Record<string, Set<string>> = {};
    for (const [k, arr] of Object.entries((fe.filteredReadIds ?? {}) as Record<string, string[]>)) {
      filteredReadIds[k] = new Set(arr);
    }
    const hidden: HiddenReads = {};
    for (const [k, arr] of Object.entries((fe.excludedReadIds ?? {}) as Record<string, string[]>)) {
      hidden[k] = new Set(arr);
    }
    const clusterFocus: Record<string, Set<number>> = {};
    for (const [k, arr] of Object.entries((fe.clusterFocus ?? {}) as Record<string, number[]>)) {
      clusterFocus[k] = new Set(arr);
    }
    const baseFit = ((fe.clusterAssignments as Record<string, Record<string, number>>)[special.stateKey]) ?? {};
    const writtenMap: Record<string, number> = { ...baseFit, r_added_1: 1 };

    useBrowserStore.setState({
      datasets: [{ id: special.datasetId, label: 'Demo', color: '#3b82f6', signal_tags: Boolean(special.datasetsHaveSignalTags) }],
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
      jupyterReadFilter: {},
      clusterRefill: true,
      clusterRefillMaxDistance: 0.5,
      clusterAssignments: { [special.stateKey]: writtenMap },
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
    expect(computeClusterModelDigest(s0)).toBe(special.expected.modelDigest);
    expect(scopeDigestOf(refillScope(s0, special.stateKey, hidden))).toBe(special.expected.scopeDigest);
    expect(readPolicyKeyOf(s0 as never)).toBe(special.expected.readPolicyKey);
    expect(shownQualityKey(s0)).toBe(special.expected.qualityFiltersKey);

    const qk = shownQualityKey(s0);
    useConfirmedQualityFilters.setState({ revision: 1, key: qk, pending: 0, failed: null });
    const reqKey = refillRequestKey(s0, special.stateKey, hidden, { revision: 1, ready: true });
    expect(reqKey).toBeTruthy();

    useBrowserStore.setState({
      clusterRefillInfo: {
        [special.stateKey]: {
          base: baseFit,
          written: writtenMap,
          requestKey: reqKey!,
          qualityKey: qk,
          maxDistance: 0.5,
          counts: { 0: 1, 1: 2 },
          total: 3,
          added: 1,
        },
      },
    } as never);

    const s1 = useBrowserStore.getState();
    const serialized = serializeClusterRefills(s1, hidden);
    expect(serialized?.[special.stateKey]?.modelDigest).toBe(special.expected.modelDigest);
    expect(serialized?.[special.stateKey]?.scopeDigest).toBe(special.expected.scopeDigest);
    expect(serialized?.[special.stateKey]?.readPolicyKey).toBe(special.expected.readPolicyKey);
    expect(serialized?.[special.stateKey]?.qualityFiltersKey).toBe(special.expected.qualityFiltersKey);

    useBrowserStore.setState({ clusterAssignments: { [special.stateKey]: baseFit }, clusterRefillInfo: {} } as never);
    const restored = restoreSavedClusterRefills(serialized, useBrowserStore.getState(), hidden);
    expect(restored.rejectedKeys).toEqual({});
    expect(Object.keys(restored.clusterRefillInfo)).toContain(special.stateKey);
  });

  it.each([null, false, '', '   '])(
    'R20-M05: explicit malformed contentType=%p is NOT silently promoted to dataset and fails verification',
    async (badContentType) => {
      const payload = {
        success: true,
        workspace_generation: 2,
        datasets: [{ id: 'demo', label: 'Demo', color: '#3b82f6', data_type: 'bam' }],
        overlays: [],
        annotations: [],
        chroms: [{ name: 'chr19', size: 60_000_000 }],
        viewport: { chrom: 'chr19', start: 1000, end: 5000 },
        frontend: {
          panels: [
            {
              id: 'p-bad',
              contentType: badContentType,
              datasetId: 'demo',
              stateKey: 'demo',
            },
          ],
        },
        panel_read_scopes: {
          demo: { dataset_id: 'demo', displayed_ids: ['r1'] },
        },
      };

      const applied = applyImportedState(payload as never);
      expect(applied.malformedFields).toContain('panels[0].contentType');
      const panelAfter = (useBrowserStore.getState().panels as Array<Record<string, unknown>>).find(
        p => p.id === 'p-bad',
      );
      // MUST NOT have silently promoted explicit null/false/"" into 'dataset'!
      expect(panelAfter?.contentType).toBe(badContentType);

      const { verification } = await hydrateCheckpointPayload(payload as never, {
        verifyDisplayedReads: true,
        settleTimeoutMs: 50,
      });
      expect(verification.verified).toBe(false);
      expect(
        verification.malformedFields?.some(f => f.includes('contentType') || f.includes('malformed_panel_content_type')),
      ).toBe(true);
    },
  );

  it('R20-M05 control: omitted legacy contentType still migrates cleanly to dataset', () => {
    const payload = {
      success: true,
      workspace_generation: 3,
      datasets: [{ id: 'demo', label: 'Demo', color: '#3b82f6', data_type: 'bam' }],
      overlays: [],
      annotations: [],
      chroms: [{ name: 'chr19', size: 60_000_000 }],
      viewport: { chrom: 'chr19', start: 1000, end: 5000 },
      frontend: {
        panels: [
          {
            id: 'p-legacy',
            datasetId: 'demo',
            stateKey: 'demo',
          },
        ],
      },
    };
    const applied = applyImportedState(payload as never);
    expect((applied.malformedFields ?? []).filter(f => f.includes('contentType'))).toEqual([]);
    const panelAfter = (useBrowserStore.getState().panels as Array<Record<string, unknown>>).find(
      p => p.id === 'p-legacy',
    );
    expect(panelAfter?.contentType).toBe('dataset');
  });
});
